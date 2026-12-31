"""Cached, rate-limited async HTTP.

Every response is cached to data/cache/ keyed by sha256(url), so re-runs and
scoring iterations cost zero network traffic. Per-host locks enforce a
politeness delay; concurrency is capped globally.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import tempfile
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator, Optional

import httpx

from .config import RUNTIME_ROOT, ensure_runtime_dir
from .urls import safe_urlparse

logger = logging.getLogger(__name__)
CACHE_DIR = RUNTIME_ROOT / "cache"

# (url -> when its response really came off the network, oldest cache age accepted)
_OBSERVED: ContextVar[Optional[tuple[dict[str, float], float]]] = ContextVar("csg_observed", default=None)


def safe_host(url: str) -> str:
    """The netloc for host bucketing, tolerant of a malformed URL. A URL we
    cannot parse gets an empty host bucket; the fetch then fails inside the
    request try/except and returns the ordinary unreachable result."""
    return safe_urlparse(url).netloc


@contextmanager
def observed_fetches(max_cache_age_seconds: float) -> Iterator[dict[str, float]]:
    """For readings that must be recent, such as whether a job is still listed:
    cached responses older than the limit are refetched, and the time each
    response was actually fetched is collected."""
    seen: dict[str, float] = {}
    token = _OBSERVED.set((seen, max_cache_age_seconds))
    try:
        yield seen
    finally:
        _OBSERVED.reset(token)


# A reading that must leave no trace for later ones writes here instead of the shared cache.
_SCRATCH: ContextVar[Optional[Path]] = ContextVar("csg_scratch_cache", default=None)


@contextmanager
def scratch_cache() -> Iterator[Path]:
    """Responses fetched inside the block are kept in a temporary folder, deleted afterwards.

    What the shared cache already holds is still read. Nothing is added to it: a page that failed
    here is not remembered as failed, nor one that answered as read, by whoever asks for it next."""
    with tempfile.TemporaryDirectory(prefix="csg-scratch-", ignore_cleanup_errors=True) as folder:
        token = _SCRATCH.set(Path(folder))
        try:
            yield Path(folder)
        finally:
            _SCRATCH.reset(token)


def _observe(url: str, fetched_at: float) -> None:
    current = _OBSERVED.get()
    if current is not None:
        current[0].setdefault(url, fetched_at)


# A network failure or a refusal says the request failed, not that the page does
# not exist. It is reused briefly so one run does not hammer the host, never for
# the whole cache lifetime: one blocked fetch used to hide a careers page for a week.
_TRANSIENT_STATUSES = frozenset({0, 403})
_TRANSIENT_TTL_SECONDS = 3600

# A host that throttles (429) or is briefly unavailable (503) and says when to come back is asked once more
# after that wait, if the wait is short. One retry per request, never a loop; a longer wait, no stated wait,
# or a second refusal is the answer, and the caller records it as a throttled source to revisit later.
MAX_RETRY_AFTER_SECONDS = 15.0
_RETRY_STATUSES = (429, 503)


def retry_after_seconds(value: Optional[str], now: Optional[float] = None) -> Optional[float]:
    """The wait a ``Retry-After`` header asks for (seconds, or an HTTP date), or None when it names none."""
    if not value:
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime
            seconds = parsedate_to_datetime(text).timestamp() - (time.time() if now is None else now)
        except (TypeError, ValueError, IndexError):
            return None
    return max(seconds, 0.0)


async def _refuse_impossible_port(request: httpx.Request) -> None:
    """Refuse a port outside 1-65535 before connecting, on every redirect hop too.

    httpx accepts ``https://a.com:99999``; on Linux the socket then raises ``OverflowError`` inside an
    ``ExceptionGroup``, which is no httpx error, so one scraped address ended a company's research.
    """
    port = request.url.port
    if port is not None and not 0 < port < 65536:
        raise httpx.InvalidURL(f"port out of range: {port}")


class Fetcher:
    def __init__(
        self,
        user_agent: str,
        per_host_delay: float = 1.0,
        timeout: float = 20.0,
        cache_ttl_hours: float = 168.0,
        max_concurrency: int = 8,
        use_cache: bool = True,
    ) -> None:
        self.cache_ttl = cache_ttl_hours * 3600
        self.per_host_delay = per_host_delay
        self.use_cache = use_cache
        self._sem = asyncio.Semaphore(max_concurrency)
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_last: dict[str, float] = {}
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": user_agent, "Accept": "*/*"},
            event_hooks={"request": [_refuse_impossible_port]},
        )
        self.cache_dir = ensure_runtime_dir(CACHE_DIR)
        self.stats = {"hits": 0, "misses": 0, "errors": 0}

    async def __aenter__(self) -> "Fetcher":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._client.aclose()

    # -- cache ------------------------------------------------------------
    def _cache_key(self, url: str, body: Optional[str] = None) -> str:
        raw = url if body is None else f"{url}\n{body}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def _cache_path(self, key: str) -> Path:
        """Where the entry is read from: the scratch copy inside ``scratch_cache``, when it has one."""
        scratch = _SCRATCH.get()
        if scratch is not None and (scratch / (key + ".json")).exists():
            return scratch / (key + ".json")
        return self.cache_dir / (key + ".json")

    def _read_cache(self, key: str) -> Optional[dict[str, Any]]:
        if not self.use_cache:
            return None
        p = self._cache_path(key)
        observing = _OBSERVED.get()
        limit = min(self.cache_ttl, observing[1]) if observing else self.cache_ttl
        if not p.exists() or (time.time() - p.stat().st_mtime) > limit:
            return None
        try:
            entry = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if (isinstance(entry, dict) and entry.get("status") in _TRANSIENT_STATUSES
                and (time.time() - p.stat().st_mtime) > _TRANSIENT_TTL_SECONDS):
            return None
        return entry

    def _write_cache(self, key: str, url: str, status: int, body: str,
                     final_url: Optional[str] = None) -> None:
        path = (_SCRATCH.get() or self.cache_dir) / (key + ".json")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"url": url, "status": status, "body": body,
                            "final_url": final_url or url}),
                encoding="utf-8",
            )
        except OSError:
            self.stats["errors"] += 1
            logger.exception("Failed to write HTTP cache entry for %s", url)
            raise

    # -- fetch ------------------------------------------------------------
    async def get(self, url: str) -> tuple[int, str]:
        """Return (status, body). Network failures surface as status 0."""
        status, body, _ = await self.get_page(url)
        return status, body

    async def get_page(self, url: str) -> tuple[int, str, str]:
        """Like ``get``, plus the URL the response came from after redirects."""
        key = self._cache_key(url)
        cached = self._read_cache(key)
        if cached is not None and "final_url" in cached:
            self.stats["hits"] += 1
            _observe(url, self._cache_path(key).stat().st_mtime)
            return cached["status"], cached["body"], cached["final_url"]
        final_url = url

        host = safe_host(url)
        lock = self._host_locks.setdefault(host, asyncio.Lock())

        async with self._sem:
            async with lock:
                gap = time.monotonic() - self._host_last.get(host, 0.0)
                if gap < self.per_host_delay:
                    await asyncio.sleep(self.per_host_delay - gap)
                try:
                    r = await self._client.get(url)
                    wait = retry_after_seconds(r.headers.get("retry-after")) if r.status_code in _RETRY_STATUSES else None
                    if wait is not None and wait <= MAX_RETRY_AFTER_SECONDS:
                        self.stats["retried"] = self.stats.get("retried", 0) + 1
                        await asyncio.sleep(wait)             # the host's own stated wait, inside its politeness lock
                        r = await self._client.get(url)
                    status, body, final_url = r.status_code, r.text, str(r.url)
                except (httpx.HTTPError, httpx.InvalidURL, UnicodeDecodeError):
                    self.stats["errors"] += 1
                    status, body = 0, ""
                finally:
                    self._host_last[host] = time.monotonic()

        self.stats["misses"] += 1
        _observe(url, time.time())
        # Cache negatives too -- a 404 board token should not be re-probed.
        if status in (0, 200, 404, 403, 410):
            self._write_cache(key, url, status, body, final_url)
        return status, body, final_url

    async def get_json(self, url: str) -> tuple[int, Any]:
        status, body = await self.get(url)
        if status != 200 or not body:
            return status, None
        try:
            return status, json.loads(body)
        except json.JSONDecodeError:
            return status, None

    async def post_json(self, url: str, json_body: dict[str, Any]) -> tuple[int, Any]:
        """POST with a JSON body, cached by (url, body) -- for APIs like Workday's
        CXS job list that require POST instead of GET. Same caching/politeness
        contract as `get`, just keyed on the request body too since a POST's
        response depends on it."""
        body_str = json.dumps(json_body, sort_keys=True)
        key = self._cache_key(url, body_str)
        cached = self._read_cache(key)
        if cached is not None:
            self.stats["hits"] += 1
            _observe(url, self._cache_path(key).stat().st_mtime)
            status, text = cached["status"], cached["body"]
        else:
            host = safe_host(url)
            lock = self._host_locks.setdefault(host, asyncio.Lock())

            async with self._sem:
                async with lock:
                    gap = time.monotonic() - self._host_last.get(host, 0.0)
                    if gap < self.per_host_delay:
                        await asyncio.sleep(self.per_host_delay - gap)
                    try:
                        r = await self._client.post(url, json=json_body)
                        wait = retry_after_seconds(r.headers.get("retry-after")) if r.status_code in _RETRY_STATUSES else None
                        if wait is not None and wait <= MAX_RETRY_AFTER_SECONDS:
                            self.stats["retried"] = self.stats.get("retried", 0) + 1
                            await asyncio.sleep(wait)
                            r = await self._client.post(url, json=json_body)
                        status, text = r.status_code, r.text
                    except (httpx.HTTPError, httpx.InvalidURL, UnicodeDecodeError):
                        self.stats["errors"] += 1
                        status, text = 0, ""
                    finally:
                        self._host_last[host] = time.monotonic()

            self.stats["misses"] += 1
            _observe(url, time.time())
            if status in (0, 200, 404, 403, 410):
                self._write_cache(key, url, status, text)

        if status != 200 or not text:
            return status, None
        try:
            return status, json.loads(text)
        except json.JSONDecodeError:
            return status, None
