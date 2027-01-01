"""Real autonomous company discovery using Gemini AI with grounded search.

Uses Google's Gemini API with the google_search tool to discover real
companies in a target geographic region that match CSG's ICP.  Results
are parsed into CompanyCandidate objects for deduplication and downstream
enrichment.
"""

from __future__ import annotations

import json
import re
import asyncio
import time
from datetime import datetime, timezone
from typing import List, Optional, Sequence
from ..urls import safe_urlparse as urlparse

from .base import DiscoveryProvider, CompanyCandidate
from .gemini_keys import GeminiKeyPool, is_connection_error
from ..gemini_queue import GeminiQuotaBlocked, GeminiRetryLater, generate_content
from ..http import Fetcher
from ..usage_tracker import gemini_token_details, is_deadline_exceeded, operation, repeating, track
from .. import cost_controls, flex, model_guard
from . import grounding_trace, pipeline_v2

# Domains we never want to discover (job boards, social media, etc.)
_BLACKLIST_DOMAINS = {
    "google.com", "linkedin.com", "indeed.com", "glassdoor.com", "facebook.com",
    "twitter.com", "x.com", "instagram.com", "youtube.com", "wikipedia.org",
    "reddit.com", "medium.com", "github.com", "crunchbase.com", "zoominfo.com",
    "bloomberg.com", "forbes.com", "techcrunch.com", "builtin.com", "wellfound.com",
    "angel.co", "lever.co", "greenhouse.io", "workday.com", "ziprecruiter.com",
    "monster.com", "simplyhired.com", "dice.com", "yelp.com", "bbb.org",
    "yahoo.com", "bing.com", "pinterest.com", "tiktok.com", "snap.com",
    "apple.com", "microsoft.com", "amazon.com", "amazonaws.com",
    "bizjournals.com", "inc.com", "entrepreneur.com", "wired.com",
    "news.ycombinator.com", "producthunt.com", "g2.com", "capterra.com",
    "trustpilot.com", "comparably.com", "theorg.com", "pitchbook.com",
    "cbinsights.com", "statista.com", "similarweb.com", "careersourcegroup.com",
    # Staffing competitors
    "roberthalf.com", "adeccousa.com", "randstadusa.com", "kellyservices.com",
    "manpowergroup.com", "teksystems.com", "actalentservices.com", "toptal.com",
    "turing.com", "andela.com", "crossover.com", "upwork.com", "fiverr.com",
    "deel.com", "remote.com", "revature.com",
}

_GEMINI_MODEL = model_guard.GEMINI_MODEL  # central guard; never drifts

# Plain-English labels for the practice areas, used when describing the ICP to
# the search model. Keyed by the practice_areas keys in icp.yaml.
_AREA_PHRASES = {
    "ai_ml": "AI/ML",
    "mlops": "MLOps",
    "data_engineering": "data engineering",
    "devops": "DevOps",
    "devsecops_platform": "platform and security engineering",
    "cloud": "cloud infrastructure",
    "software_dev": "software engineering",
    "product_pm_ba_qa": "product and delivery",
    "cybersecurity_grc": "cybersecurity and GRC",
    "non_tech_ops": "revenue and back-office operations",
}


def build_discovery_prompts(cfg, region: str, target: int, *, round_index: int = 0,
                            exclude: Sequence[tuple[str, str]] = ()) -> list[str]:
    """Generate search queries from the embedded ICP.

    The size band, priority practice areas, and geography all come from
    icp.yaml -- so changing the ICP changes what gets searched, with no edit
    here. Two complementary queries are issued: one anchored on the region's
    named hubs, one on hiring activity, because they surface different
    companies.

    Round 0 with nothing to exclude is exactly the original pair of queries.
    Later rounds (the top-up loop in discover.run_discovery) keep that shape but
    add one focus line, because the same question returns the same companies, and
    `exclude` -- (name, domain) pairs already researched -- is named in the prompt
    so Gemini spends its answer on others. The prompt hint only improves yield:
    every returned company is checked against the stored research in code.
    """
    region_key = cfg.resolve_region(region)
    spec = cfg.regions.get(region_key) or {}
    label = spec.get("label") or region_key
    hubs = cfg.region_hubs(region_key)
    where = f"{label} ({', '.join(hubs[:6])})" if hubs else f"{label}, USA"

    size = cfg.size
    band = f"{int(size.get('sweet_min', 30))}-{int(size.get('sweet_max', 3000))} employees"

    # Highest-weighted practice areas describe what "relevant hiring" means.
    top_areas = sorted(cfg.enabled_areas, key=lambda a: -a.weight)[:6]
    areas = ", ".join(_AREA_PHRASES.get(a.key, a.key.replace("_", " ")) for a in top_areas)

    fin = cfg.raw.get("financials") or {}
    revenue_min = float(fin.get("revenue_sweet_min", 0) or 0)
    money = (f" Prefer companies with roughly ${revenue_min / 1e6:,.0f}M+ in revenue "
             f"or meaningful venture funding." if revenue_min else "")

    per_query = cost_controls.discovery_query_size(target, max(target // 2 + 5, 10))
    shape = ('\n\nReturn ONLY a valid JSON array, no prose: '
             '[{"name": "CompanyName", "domain": "company.com", "headquarters": "City, State", "industry": "..."}]')

    only_here = (f" The company's own headquarters must be in {label}: a branch office, remote staff or a job there"
                 f" does not count. Give the headquarters as your sources state it, and an empty string when they do not.")
    extra = _round_focus(round_index, label, top_areas, size)
    if exclude:
        extra += ("\n\nThese companies have already been researched; do not include any of them: "
                  + ", ".join(f"{name} ({domain})" for name, domain in exclude) + ".")

    return [
        (f"List {per_query} technology companies headquartered in {where}. "
         f"Target roughly {band}. Prioritise companies that build software and "
         f"employ an engineering team working in {areas}.{money} "
         f"Exclude staffing agencies, recruiting firms, and consultancies."
         + only_here + extra + shape),
        (f"List {per_query} companies headquartered in {where} with open ENGINEERING and "
         f"technical roles right now -- software engineers, {areas} -- on their "
         f"careers page or job board. Roughly {band}. The company must be hiring "
         f"for technical/engineering positions, not only sales, marketing, "
         f"support or other non-technical roles. "
         f"Exclude staffing agencies, recruiting firms, and job boards."
         + only_here + extra + shape),
    ]


def _round_focus(round_index: int, label: str, top_areas, size: dict) -> str:
    """The sentence that makes round `round_index` ask a different question.

    Order: beyond the named hubs, then each top practice area on its own, then
    the two ends of the size band. Round 0 adds nothing."""
    if round_index <= 0:
        return ""
    areas = [_AREA_PHRASES.get(a.key, a.key.replace("_", " ")) for a in top_areas]
    lo, hi = int(size.get("sweet_min", 30)), int(size.get("sweet_max", 3000))
    steps = [f"Look beyond the main hubs: include companies in the other cities and towns across {label}."]
    steps += [f"Focus specifically on companies working in {area}." for area in areas]
    steps += [f"Focus on smaller companies, roughly {lo}-{min(hi, lo * 7)} employees.",
              f"Focus on larger companies, roughly {max(lo, hi // 6)}-{hi} employees."]
    return " " + steps[(round_index - 1) % len(steps)]




def _stated_headquarters(entry: dict) -> str | None:
    """The headquarters one answer names, as "City, State[, Country]"; None when it names none."""
    raw = entry.get("headquarters") or entry.get("hq")
    if isinstance(raw, dict):
        raw = ", ".join(str(raw[k]).strip() for k in ("city", "state", "country") if raw.get(k))
    text = " ".join(raw.split()) if isinstance(raw, str) else ""
    return text[:120] if text and text.lower() not in ("unknown", "n/a", "none", "null", "city, state") else None


def _clean_domain(domain: str) -> str | None:
    """Normalize and validate a domain string."""
    if not domain:
        return None
    domain = domain.lower().strip().rstrip("/")
    # Remove protocol
    if "://" in domain:
        domain = urlparse(domain).netloc or domain.split("://")[1].split("/")[0]
    if domain.startswith("www."):
        domain = domain[4:]
    domain = domain.split("/")[0].split(":")[0]  # Remove paths and ports
    if not domain or "." not in domain:
        return None
    if domain in _BLACKLIST_DOMAINS:
        return None
    for bl in _BLACKLIST_DOMAINS:
        if domain.endswith(f".{bl}"):
            return None
    return domain


class DiscoveryError(RuntimeError):
    """Discovery could not run at all (missing key, every query failed).

    Distinct from "ran and found nothing": an empty result is a legitimate
    answer, a failed run is not, and the caller must be able to tell them
    apart instead of silently exporting zero prospects.
    """


class WebSearchProvider(DiscoveryProvider):
    """Real discovery provider using Gemini AI with grounded search."""

    def __init__(self, fetcher: Fetcher, api_key: str = None, cfg=None,
                 run_id: str | None = None):
        self.fetcher = fetcher
        self.cfg = cfg
        self.run_id = run_id
        # A single explicit api_key (tests) bypasses env lookup.
        self._explicit_key = api_key
        self._pool = None if api_key else GeminiKeyPool.from_env()

    @property
    def name(self) -> str:
        return "gemini_grounded_search"

    # Transient connection failures (TLS handshake drops, connection resets)
    # resolve on a same-key retry.
    _NETWORK_RETRIES = 2
    _NETWORK_RETRY_DELAY = 3.0

    def _generate(self, prompt: str, *, kind: str = "discovery_search", config: Optional[dict] = None):
        """One generate_content call, rotating through the key pool on daily
        quota exhaustion and retrying the same key on transient network
        errors. Raises the last error if every key is exhausted, every
        network retry is spent, or no pool is configured. `config` replaces the
        request's settings, search tool included (serper_search reads with none)."""
        from .gemini_keys import make_gemini_client

        contents = prompt
        if kind == "discovery_search":      # the headquarters question carries its own shape and search budget
            contents += ('\n\nReturn ONLY a valid JSON array like: '
                         '[{"name": "CompanyName", "domain": "company.com", "headquarters": "City, State"}, ...]')
            if pipeline_v2.enabled():
                contents += "\n\n" + pipeline_v2.discovery_rule()
            elif budget := cost_controls.search_budget_rule("discovery"):
                contents += "\n\n" + budget
        config = dict(config) if config is not None else {"temperature": 0.3, "tools": [{"google_search": {}}]}
        if "max_output_tokens" not in config and (cap := cost_controls.max_output_tokens()):
            config["max_output_tokens"] = cap

        def call(key: str):
            client = make_gemini_client(key)
            with track("gemini", kind, run_id=self.run_id, model=_GEMINI_MODEL,
                       stage="discovery" if kind.startswith("discovery_") else kind, prompt=contents) as u:
                model_guard.enforce(_GEMINI_MODEL, where="web_search.discovery")
                def send():
                    options = flex.next_attempt("discovery")
                    return client.models.generate_content(
                        model=_GEMINI_MODEL, contents=contents,
                        config={**config, "http_options": options} if options else config,
                    )

                response = generate_content(send, call_kind=kind, run_id=self.run_id)
                u.record_response_meta(response)
                return response

        def call_with_network_retry(key: str):
            with operation(), flex.request():
                return _with_network_retry(key)

        def _with_network_retry(key: str):
            deadline_retried = False
            retries = self._NETWORK_RETRIES + flex.covers("discovery")     # a Flex try uses up none of them
            for i in range(retries + 1):
                try:
                    return call(key)
                except Exception as exc:
                    if flex.failed_attempt() and not isinstance(exc, (GeminiQuotaBlocked, GeminiRetryLater)):
                        print("  [WebSearchProvider] the Flex request did not finish; asking the standard service")
                        repeating("flex_not_served")
                        continue
                    if is_deadline_exceeded(exc) and not deadline_retried and i < retries:
                        deadline_retried = True
                        print("  [WebSearchProvider] Google ended the search at its deadline; asking once more")
                        repeating("deadline_exceeded")
                        continue
                    if is_connection_error(exc) and i < retries:
                        print(f"  [WebSearchProvider] transient network error "
                              f"({type(exc).__name__}), retrying ({i + 1}/{retries})")
                        time.sleep(self._NETWORK_RETRY_DELAY)
                        repeating("connection_error")
                        continue
                    raise

        if self._explicit_key is not None:
            return call_with_network_retry(self._explicit_key)

        for attempt in self._pool.attempts():
            return call_with_network_retry(attempt.key)
        raise DiscoveryError(self._pool.exhausted_message())

    async def locate(self, candidates: Sequence[CompanyCandidate]) -> dict[str, tuple[str, Optional[str]]]:
        """Where a few companies are headquartered, in one grounded question (``hq_lookup``, only when no cheaper
        search can answer). domain -> (headquarters as stated, its source). An answer made without searching is
        the model's memory and is not used."""
        listed = "\n".join(f"- {c.name or c.domain} ({c.domain})" for c in candidates)
        response = self._generate(
            "For each company below, search for where its own headquarters is today. Match the company by its web"
            " address, not only its name. A branch office, a former headquarters, a remote team or a registered agent"
            " is not a headquarters. Leave a company out when no source states it. Run at most one search query for"
            f" each company.\n\n{listed}\n\nReturn ONLY a valid JSON array, no prose: "
            '[{"domain": "company.com", "headquarters": "City, State, Country", "source_url": "https://..."}]',
            kind="hq_check")
        if not grounding_trace.build(response, "").get("sources"):
            return {}
        found = re.search(r"\[.*\]", response.text or "", re.DOTALL)
        try:
            rows = json.loads(found.group(0)) if found else []
        except ValueError:      # one unreadable answer must not cost the next ten companies theirs
            rows = []
        asked = {c.domain: c.domain for c in candidates} | {_clean_domain(c.domain): c.domain for c in candidates}
        answers: dict[str, tuple[str, Optional[str]]] = {}
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            domain, stated = asked.get(_clean_domain(str(row.get("domain") or ""))), _stated_headquarters(row)
            if domain and stated:
                url = str(row.get("source_url") or "")
                answers[domain] = (stated, url if url.startswith(("http://", "https://")) else None)
        return answers

    async def discover(self, region: str, limit: int = 100, *, round_index: int = 0,
                       exclude: Optional[Sequence[tuple[str, str]]] = None) -> List[CompanyCandidate]:
        """Discover real companies via Gemini AI grounded search.

        `round_index` and `exclude` belong to the top-up loop (see
        build_discovery_prompts); the defaults are the original single pass. The
        grounded-search request itself is unchanged."""
        if self._explicit_key is None and not self._pool:
            raise DiscoveryError(self._pool.exhausted_message())

        cfg = self.cfg
        if cfg is None:
            from ..config import load_config
            cfg = load_config()

        prompts = build_discovery_prompts(cfg, region, limit, round_index=round_index,
                                          exclude=tuple(exclude or ()))
        failures: list[str] = []

        print(f"[WebSearchProvider] Running {len(prompts)} Gemini discovery queries for region: {region}")

        seen_domains: set[str] = set()
        candidates: list[CompanyCandidate] = []

        for i, prompt in enumerate(prompts):
            if len(candidates) >= limit:
                break

            print(f"  [{i+1}/{len(prompts)}] Querying Gemini for companies...")

            try:
                response = self._generate(prompt)
                raw_text = response.text.strip()

                # Extract JSON array from response
                json_match = re.search(r'```(?:json)?\s*\n?(.*?)\n?```', raw_text, re.DOTALL)
                if json_match:
                    raw_text = json_match.group(1).strip()

                # Try to find JSON array in text
                array_match = re.search(r'\[.*\]', raw_text, re.DOTALL)
                if array_match:
                    raw_text = array_match.group(0)

                companies = json.loads(raw_text)

                if not isinstance(companies, list):
                    print(f"  [WARN] Response was not a list, skipping.")
                    continue

                batch_count = 0
                for entry in companies:
                    if not isinstance(entry, dict):
                        continue

                    domain_raw = entry.get("domain") or entry.get("website") or entry.get("url") or ""
                    name = entry.get("name") or entry.get("company") or ""

                    domain = _clean_domain(domain_raw)
                    if not domain or domain in seen_domains:
                        continue

                    seen_domains.add(domain)
                    batch_count += 1

                    candidates.append(CompanyCandidate(
                        domain=domain,
                        name=name.strip() if name else domain.split(".")[0].capitalize(),
                        source=self.name,
                        source_url=f"https://{domain}",
                        location=region,
                        headquarters=_stated_headquarters(entry),
                        industry=entry.get("industry"),
                        discovered_at=datetime.now(timezone.utc),
                    ))

                print(f"  [{i+1}/{len(prompts)}] Found {batch_count} new companies (total: {len(candidates)})")

            except json.JSONDecodeError as e:
                print(f"  [WARN] Could not parse Gemini response as JSON: {e}")
                # Try line-by-line fallback parsing
                try:
                    _fallback_parse(raw_text, seen_domains, candidates, region, self.name)
                except Exception:
                    failures.append(f"unparseable response: {e}")
            except Exception as e:
                detail = f"{type(e).__name__}: {e}"
                print(f"  [WARN] Discovery query failed: {detail}")
                failures.append(detail)

            # Brief delay between queries
            if i < len(prompts) - 1:
                await asyncio.sleep(2)

        # Every query erroring is an infrastructure failure, not "no matches" --
        # surface it so a run cannot silently export zero prospects.
        if failures and not candidates:
            raise DiscoveryError(
                f"all {len(prompts)} discovery queries failed for region "
                f"{region!r}: " + "; ".join(failures[:3]))

        print(f"[WebSearchProvider] Discovered {len(candidates)} unique domains total.")
        # V2 keeps what was found beyond the request, for a later run (discovery_surplus).
        return candidates if pipeline_v2.enabled() else candidates[:limit]


def _fallback_parse(text: str, seen: set, candidates: list, region: str, source: str) -> None:
    """Try to extract company names and domains from unstructured text."""
    # Look for domain-like patterns
    domain_pattern = re.compile(r'([a-zA-Z0-9][-a-zA-Z0-9]*\.(?:com|io|co|ai|dev|tech|net|org))')
    for match in domain_pattern.finditer(text):
        domain = _clean_domain(match.group(1))
        if domain and domain not in seen:
            seen.add(domain)
            candidates.append(CompanyCandidate(
                domain=domain,
                name=domain.split(".")[0].capitalize(),
                source=source,
                source_url=f"https://{domain}",
                location=region,
                discovered_at=datetime.now(timezone.utc),
            ))
