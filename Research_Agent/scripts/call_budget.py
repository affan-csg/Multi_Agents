"""A hard ceiling on provider requests that survives crashes and restarts.

Every HTTP request to a Google model host is written to a ledger on disk, and
the write is committed, **before** the request leaves. A slot is never given
back: a request that fails, times out or dies with the process still counts.
So retries by any layer (SDK, connection retry, queue retry), resumed runs and
a second process all draw from the same total, which can only be too high,
never too low.

The count is taken at the HTTP transport, below every code path that could
call a model. Other providers and any Supabase host are refused outright.
"""

from __future__ import annotations

import contextvars
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

import httpx

HARD_CEILING = 35
PER_COMPANY_CEILING = 9

_COUNTED = ("googleapis.com",)
_REFUSED = ("hunter.io", "supabase.co", "supabase.in", "supabase.com", "tavily.com", "groq.com",
            "anthropic.com", "openai.com")
_company: contextvars.ContextVar[str] = contextvars.ContextVar("budget_company", default="")


class BudgetExhausted(RuntimeError):
    """The ceiling is reached; the request was not sent."""


class ForbiddenHost(RuntimeError):
    """A host this test must never contact."""


class LedgerError(RuntimeError):
    """The ledger cannot be trusted, so nothing may be sent."""


class Ledger:
    """The durable count. ``create`` starts a new approval; opening without it
    resumes one and fails if its record is gone."""

    def __init__(self, path: Path, *, create: bool = False, cap: int = HARD_CEILING,
                 per_company: int = PER_COMPANY_CEILING, lower_per_company: Optional[int] = None) -> None:
        self.path = Path(path)
        marker = self.path.with_suffix(".started")
        if create:
            if self.path.exists() or marker.exists():
                raise LedgerError(f"a run was already started at {self.path}; resume it instead")
            if not 0 < cap <= HARD_CEILING:
                raise LedgerError(f"the cap must be between 1 and {HARD_CEILING}")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("a call ledger was created beside this file\n", encoding="utf-8")
            with self._open() as db:
                db.execute("CREATE TABLE meta (cap INTEGER NOT NULL, per_company INTEGER NOT NULL)")
                db.execute("CREATE TABLE calls (seq INTEGER PRIMARY KEY AUTOINCREMENT, company TEXT, "
                           "host TEXT, pid INTEGER, reserved_at REAL, outcome TEXT)")
                db.execute("CREATE TABLE refused (company TEXT, why TEXT, at REAL)")
                db.execute("CREATE TABLE checkpoints (key TEXT PRIMARY KEY, status TEXT, payload TEXT)")
                db.execute("INSERT INTO meta VALUES (?, ?)", (cap, per_company))
        elif not self.path.exists():
            raise LedgerError(f"no ledger at {self.path}: refusing to resume without the count")
        try:
            with self._open() as db:
                stored = db.execute("SELECT cap, per_company FROM meta").fetchone()
                db.execute("SELECT COUNT(*) FROM calls").fetchone()
        except sqlite3.Error as exc:
            raise LedgerError(f"unreadable ledger {self.path}: {exc}") from exc
        if not stored:
            raise LedgerError(f"ledger {self.path} records no cap")
        # A restart cannot raise the cap, and nothing raises it past the ceiling.
        self.cap = min(int(stored[0]), HARD_CEILING)
        self.per_company = min(int(stored[1]), self.cap)
        # A later phase may tighten the per-run cap for its own processes; the stored value, and the
        # total cap, are never touched and nothing here can raise either.
        if lower_per_company is not None:
            self.per_company = max(1, min(self.per_company, int(lower_per_company)))

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    def reserve(self, company: str, host: str) -> int:
        """Take one slot, durably, or refuse. Safe across processes."""
        try:
            with self._open() as db:
                db.execute("BEGIN IMMEDIATE")
                used = db.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
                mine = db.execute("SELECT COUNT(*) FROM calls WHERE company = ?", (company,)).fetchone()[0]
                why = ("run ceiling" if used >= self.cap
                       else "company ceiling" if company and mine >= self.per_company else "")
                if why:
                    db.execute("INSERT INTO refused VALUES (?, ?, ?)", (company, why, time.time()))
                    db.execute("COMMIT")
                    raise BudgetExhausted(f"{why} reached ({used}/{self.cap} requests made); "
                                          "this request was not sent")
                seq = db.execute(
                    "INSERT INTO calls (company, host, pid, reserved_at, outcome) VALUES (?, ?, ?, ?, ?)",
                    (company, host, os.getpid(), time.time(), "sent, no result recorded")).lastrowid
                db.execute("COMMIT")
                return int(seq)
        except sqlite3.Error as exc:
            raise LedgerError(f"could not record the request, so it was not sent: {exc}") from exc

    def settle(self, seq: int, outcome: str) -> None:
        with self._open() as db:
            db.execute("UPDATE calls SET outcome = ? WHERE seq = ?", (outcome, seq))

    def used(self, company: Optional[str] = None) -> int:
        with self._open() as db:
            if company is None:
                return db.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
            return db.execute("SELECT COUNT(*) FROM calls WHERE company = ?", (company,)).fetchone()[0]

    def refused(self, company: str) -> int:
        with self._open() as db:
            return db.execute("SELECT COUNT(*) FROM refused WHERE company = ?", (company,)).fetchone()[0]

    def summary(self) -> dict[str, Any]:
        with self._open() as db:
            return {
                "cap": self.cap, "per_company_cap": self.per_company,
                "requests": db.execute("SELECT COUNT(*) FROM calls").fetchone()[0],
                "by_company": dict(db.execute("SELECT company, COUNT(*) FROM calls GROUP BY company")),
                "outcomes": dict(db.execute("SELECT outcome, COUNT(*) FROM calls GROUP BY outcome")),
                "refused": db.execute("SELECT COUNT(*) FROM refused").fetchone()[0],
            }

    # -- resumable pipeline checkpoints, kept with the count --------------------
    def load_checkpoint(self, key: str) -> Optional[dict[str, Any]]:
        import json
        with self._open() as db:
            row = db.execute("SELECT status, payload FROM checkpoints WHERE key = ?", (key,)).fetchone()
        return {"status": row[0], "payload": json.loads(row[1])} if row else None

    def save_checkpoint(self, key: str, status: str, payload: dict[str, Any]) -> bool:
        import json
        with self._open() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS checkpoint_history "
                       "(seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, status TEXT, payload TEXT, at REAL)")
            # Reply journals already keep every entry; anything else that is
            # replaced is copied first.
            if not key.startswith("reply:"):
                db.execute("INSERT INTO checkpoint_history (key, status, payload, at) "
                           "SELECT key, status, payload, ? FROM checkpoints WHERE key = ?", (time.time(), key))
            db.execute("INSERT OR REPLACE INTO checkpoints VALUES (?, ?, ?)",
                       (key, status, json.dumps(payload, default=str)))
            db.execute("COMMIT")
        return True


@contextmanager
def for_company(domain: str) -> Iterator[None]:
    token = _company.set(domain)
    try:
        yield
    finally:
        _company.reset(token)


def _matches(host: str, suffixes: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == s or host.endswith(f".{s}") or (s == "googleapis.com" and host.endswith(s))
               for s in suffixes)


def _admit(ledger: Ledger, host: str) -> Optional[int]:
    if _matches(host, _REFUSED):
        raise ForbiddenHost(f"{host} must not be contacted by this test")
    return ledger.reserve(_company.get(), host) if _matches(host, _COUNTED) else None


@contextmanager
def enforced(ledger: Ledger) -> Iterator[Ledger]:
    """Count and cap every provider request made by this process."""
    sync_send = httpx.HTTPTransport.handle_request
    async_send = httpx.AsyncHTTPTransport.handle_async_request

    def handle_request(transport, request):
        seq = _admit(ledger, request.url.host)
        try:
            response = sync_send(transport, request)
        except BaseException as exc:
            if seq:
                ledger.settle(seq, f"error {type(exc).__name__}")
            raise
        if seq:
            ledger.settle(seq, f"http {response.status_code}")
        return response

    async def handle_async_request(transport, request):
        seq = _admit(ledger, request.url.host)
        try:
            response = await async_send(transport, request)
        except BaseException as exc:
            if seq:
                ledger.settle(seq, f"error {type(exc).__name__}")
            raise
        if seq:
            ledger.settle(seq, f"http {response.status_code}")
        return response

    undo = [(httpx.HTTPTransport, "handle_request", sync_send),
            (httpx.AsyncHTTPTransport, "handle_async_request", async_send)]
    httpx.HTTPTransport.handle_request = handle_request
    httpx.AsyncHTTPTransport.handle_async_request = handle_async_request
    # Other HTTP libraries cannot be counted here, so they may not reach a
    # counted or refused host at all.
    for module, owner, name in (("requests.adapters", "HTTPAdapter", "send"),
                                ("aiohttp", "ClientSession", "_request")):
        try:
            target = getattr(__import__(module, fromlist=[owner]), owner)
        except ImportError:
            continue
        original = getattr(target, name)

        def guard(self, *args, _original=original, _name=name, **kwargs):
            url = args[0].url if _name == "send" else str(args[1] if len(args) > 1 else kwargs.get("url"))
            host = httpx.URL(str(url)).host
            if _matches(host, _COUNTED + _REFUSED):
                raise ForbiddenHost(f"{host} reached through an uncounted HTTP library")
            return _original(self, *args, **kwargs)

        setattr(target, name, guard)
        undo.append((target, name, original))
    try:
        yield ledger
    finally:
        for target, name, original in undo:
            setattr(target, name, original)
