"""Exa and Serper against Google grounding, on companies a finished run already researched.

    python scripts/search_provider_trial.py control                  # free: Google's saved replies again
    python scripts/search_provider_trial.py rehearse                 # free: made-up search results, no key
    python scripts/search_provider_trial.py run exa --only one.com,two.com
    python scripts/search_provider_trial.py run exa                  # PAID (Gemini), needs EXA_API_KEY
    python scripts/search_provider_trial.py run serper               # PAID (Gemini), needs SERPER_API_KEY
    python scripts/search_provider_trial.py people hybrid            # free credit: real searches, NO Gemini
    python scripts/search_provider_trial.py report

Only the search stages differ between the arms. ``control`` runs first: it reads the companies' own
sites and the pages Google cited (free, kept in ``web/``) and puts the replies Google gave in the
original run through today's code. The provider arms then read the same copies of the sites, use the
same saved page-reading answer (not bought again), and are scored with the original run's job
postings, at the original run's time, by the ordinary scoring code. They are compared with the control,
so a site or a rule that changed since the run counts the same for every arm.

``people`` answers one question without Gemini: of the leaders the control holds, how many do the
searches return and do our rules then keep? A stand-in reader names a leader only where the text the
model would have been given names them, so it is the most a model could reach, not what it will.

Limits, whatever the arguments say:

* Gemini: ``--max-usd`` (no limit unless given; the owner lifted the earlier $12 on 2026-12-31) for ALL arms and all attempts together, kept in
  ``spend.jsonl``. The dearest possible outcome of a request is set aside before it is sent, and a
  request that fails is counted at that full amount, because Google may bill it.
* No request may carry the Google Search tool, use another model, or go out without Flex.
* The provider's searches stop at ``--max-searches`` (default 900).
* The database is blocked, nothing is written to it, and the usage log goes to memory.
* What a provider returned is never saved: the output holds counts, scores and yes/no comparisons.

The input (``data/search_trial/inputs.json`` and ``replies.json``, not in Git) is made by hand from a
finished run. In a provider arm no web page is kept either: which pages it opened comes from the provider.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import functools
import gzip
import hashlib
import html
import io
import json
import os
import re
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "search_trial"
CONTROL = "google"
MAX_OUTPUT_TOKENS = 24_000
# List price per token without the Flex discount: what is set aside before a request.
_IN, _OUT = 1.50 / 1e6, 7.50 / 1e6
FIXED_USD = {"discovery": 0.0328, "reading the site": 0.0156, "qualification": 0.0025, "email drafting": 0.0094}
SCORED = ("employee_count", "revenue", "funding", "industry", "description")


def isolate(rehearsal: bool, searches: bool = False) -> None:
    """Before csg is imported: no database, no other provider, V2 with Flex."""
    for name in ("RESEARCH_SUPABASE_URL", "RESEARCH_SUPABASE_SERVICE_KEY", "RESEARCH_SUPABASE_SERVICE_ROLE_KEY",
                 "RESEARCH_SUPABASE_KEY", "TAVILY_API_KEY", "HUNTER_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY",
                 "OUTREACH_API_BASE", "RESEARCH_JOBS_FIRST", "RESEARCH_JOBS_FIRST_MONITOR",
                 "RESEARCH_SEARCH_PROVIDER"):
        os.environ[name] = ""
    os.environ.update(RESEARCH_PIPELINE="v2", RESEARCH_GEMINI_FLEX="true", RESEARCH_JOB_SEARCH="false",
                      RESEARCH_JS_RENDER="false")
    if rehearsal:
        os.environ.update(GEMINI_API_KEY="rehearsal", GEMINI_API_KEY_2="", GEMINI_API_KEY_3="",
                          **({} if searches else {"EXA_API_KEY": "rehearsal", "SERPER_API_KEY": "rehearsal"}))
    sys.path.insert(0, str(ROOT / "src"))


class Stopped(RuntimeError):
    """The spending limit would be passed. No request was sent."""


class Ledger:
    """Every Gemini dollar of every arm, kept on disk before the request is sent. The file is read again
    for each request, so arms running side by side share one limit."""

    def __init__(self, path: Path, limit: float) -> None:
        self.path, self.limit = path, limit
        self.next = 0

    @property
    def spent(self) -> float:
        """What was billed, with every request that was sent and never settled counted in full."""
        rows = [json.loads(line) for line in self.path.read_text("utf-8").splitlines()] if self.path.exists() else []
        latest = {str(row["id"]): row["usd"] for row in rows}
        return sum(latest.values())

    def _write(self, row: dict[str, Any]) -> None:
        with self.path.open("a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")

    def reserve(self, usd: float, arm: str) -> str:
        lock = self.path.with_suffix(".lock")
        for _ in range(200):
            try:
                os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
                break
            except OSError:         # Windows answers "denied" while the other one is deleting it
                time.sleep(0.05)
        else:
            raise Stopped("the spending record is locked")
        try:
            if (spent := self.spent) + usd > self.limit:
                raise Stopped(f"${spent:.2f} spent or set aside; ${usd:.2f} more could pass ${self.limit:.2f}")
            self.next += 1
            ident = f"{arm}-{os.getpid()}-{self.next}"
            self._write({"id": ident, "arm": arm, "state": "sent", "usd": round(usd, 9)})
        finally:
            lock.unlink(missing_ok=True)
        return ident

    def settle(self, ident: str, usd: float, arm: str, state: str, **more: Any) -> None:
        self._write({"id": ident, "arm": arm, "state": state, "usd": round(usd, 9), **more})


def saved_reply(answer: Any) -> Any:
    from google.genai import types

    return types.GenerateContentResponse.model_validate({
        "candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(answer)}]},
                        "finish_reason": "STOP"}],
        "usage_metadata": {"prompt_token_count": 0, "candidates_token_count": 0}})


def guarded_client(real: Any, ledger: Ledger, arm: str, tokens: list[dict[str, Any]], answer: Any = None) -> Any:
    """A client that sends nothing but the reading of search results, within the rules above."""
    from csg import cost, model_guard

    class Models:
        async def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
            text = str(contents)
            if arm == CONTROL:
                raise TimeoutError("the original run has no reply for this request")
            if (config or {}).get("tools"):
                raise RuntimeError("a trial request carried a search tool")
            if "\nRESULTS\n" not in text:
                raise RuntimeError("a trial request was not the reading of search results")
            if model != model_guard.GEMINI_MODEL:
                raise RuntimeError("a trial request used another model")
            headers = (config.get("http_options") or {}).get("headers") or {}
            if headers.get("X-Vertex-AI-LLM-Shared-Request-Type") != "flex":
                raise RuntimeError("a trial request was not Flex")
            if not 0 < int(config.get("max_output_tokens") or 0) <= MAX_OUTPUT_TOKENS:
                raise RuntimeError("a trial request had no output limit")
            if answer is not None:
                return saved_reply(answer(text))
            most = len(text) / 2.5 * _IN + config["max_output_tokens"] * _OUT
            ident = ledger.reserve(most, arm)
            began = time.monotonic()
            try:
                reply = await real.aio.models.generate_content(model=model, contents=contents, config=config)
            except BaseException as exc:
                why = f"{type(exc).__name__} {getattr(exc, 'code', '') or getattr(exc, 'status_code', '')}".strip()
                ledger.settle(ident, most, arm, "failed", why=why, seconds=round(time.monotonic() - began))
                raise
            meta = reply.usage_metadata
            counts = cost.extract_tokens(meta, reply)
            usd = cost.estimate_cost(counts, model, getattr(meta, "traffic_type", None))
            ledger.settle(ident, most if usd is None else usd, arm, "done")
            tokens.append({"input": counts.prompt_tokens or 0, "output": counts.completion_tokens or 0,
                           "thinking": counts.thinking_tokens or 0, "usd": usd or most,
                           **({"people": True} if text.startswith("You list who leads") else {})})
            return reply

    class Aio:
        models = Models()

        async def aclose(self) -> None:
            if real is not None:
                await real.aio.aclose()

    class Client:
        aio = Aio()

        def close(self) -> None:
            if real is not None:
                real.close()

    return Client()


# --- the web and the saved replies ----------------------------------------------------------

_NEVER_KEPT = ("googleapis.com", "exa.ai", "serper.dev")


def install_web(folder: Path, mode: str) -> None:
    """``record``: keep each public page once, then reuse it. ``read``: reuse what is kept and fetch the
    rest without keeping it. ``offline``: only what is kept."""
    import httpx

    folder.mkdir(parents=True, exist_ok=True)
    sync_send = httpx.HTTPTransport.handle_request
    async_send = httpx.AsyncHTTPTransport.handle_async_request

    def place(request: Any) -> Path:
        # The guarded reader connects to an address and names the site in a header.
        name = f"{request.method} {request.url} {request.headers.get('host', '')} {request.extensions.get('sni_hostname', '')}"
        return folder / (hashlib.sha256(name.encode()).hexdigest()[:40] + ".gz")

    def direct(request: Any) -> bool:
        host = request.url.host or ""
        return any(host == h or host.endswith("." + h) for h in _NEVER_KEPT)

    def kept(request: Any) -> Any:
        path = place(request)
        if not path.exists():
            if mode == "offline":
                raise httpx.ConnectError("not kept", request=request)
            return None
        saved = json.loads(gzip.decompress(path.read_bytes()))
        if "error" in saved:
            raise httpx.ConnectError(saved["error"], request=request)
        return httpx.Response(saved["status"], headers=saved["headers"], content=base64.b64decode(saved["body"]),
                              request=request)

    def keep(request: Any, row: dict[str, Any]) -> None:
        if mode == "record":
            place(request).write_bytes(gzip.compress(json.dumps(row).encode()))

    def answered(request: Any, response: Any, body: bytes) -> Any:
        headers = [(k, v) for k, v in response.headers.items()
                   if k.lower() not in {"content-encoding", "content-length", "transfer-encoding"}]
        keep(request, {"status": response.status_code, "headers": headers,
                       "body": base64.b64encode(body[:3_000_000]).decode()})
        return httpx.Response(response.status_code, headers=headers, content=body[:3_000_000], request=request)

    def handle(transport: Any, request: Any) -> Any:
        if direct(request):
            return sync_send(transport, request)
        if (held := kept(request)) is not None:
            return held
        try:
            response = sync_send(transport, request)
            return answered(request, response, response.read())
        except httpx.HTTPError as exc:
            keep(request, {"error": type(exc).__name__})
            raise

    async def handle_async(transport: Any, request: Any) -> Any:
        if direct(request):
            return await async_send(transport, request)
        if (held := kept(request)) is not None:
            return held
        try:
            response = await async_send(transport, request)
            return answered(request, response, await response.aread())
        except httpx.HTTPError as exc:
            keep(request, {"error": type(exc).__name__})
            raise

    httpx.HTTPTransport.handle_request = handle
    httpx.AsyncHTTPTransport.handle_async_request = handle_async


class Replies:
    """Stands where the reply journal stands: a stage's saved reply, once each, whatever the prompt."""

    def __init__(self, replies: dict[str, list[dict[str, Any]]]) -> None:
        self.left = {stage: list(entries) for stage, entries in replies.items()}

    def take(self, stage: str, prompt: str) -> Any:
        from csg.discovery import reply_journal

        return reply_journal._rebuild(self.left[stage].pop(0)["response"]) if self.left.get(stage) else None

    def keep(self, stage: str, prompt: str, response: Any, sources: Any = None) -> None:
        pass

    def settle(self, stage: str) -> None:
        pass


# --- what is compared ---------------------------------------------------------------------

def _people(company: Any) -> list[tuple[str, str]]:
    from csg import recency

    out, seen = [], set()
    for item in recency.leaders(company):
        claim = recency._claim_of(item)
        name = " ".join(str(claim.get("name")).split())
        if name.casefold() not in seen:
            seen.add(name.casefold())
            out.append((name, str(claim.get("title") or "")))
    return out


def facts(company: Any) -> dict[str, Any]:
    """What one record holds, by the rules every page and export uses."""
    from csg import evidence_strength
    from csg.discovery import pipeline_v2

    data = company.model_dump(mode="json")
    accepted = [f for f in pipeline_v2.all_fields() if pipeline_v2._status(company, f) in pipeline_v2._ACCEPTED]
    classes = {f: evidence_strength.accepted_field_strength(data, f) for f in accepted}
    # The same without "this page was read" where only the provider's own copy was: Google's arm has no
    # such copy. The returned text still counts as a source's statement, as Google's segments do.
    strict = {**data, "research_evidence": [
        {k: v for k, v in e.items() if k != "page_check" or not (v or {}).get("read_by")}
        if isinstance(e, dict) else e for e in data.get("research_evidence") or []]}
    return {"accepted": accepted,
            "verified_strict": [f for f in accepted if evidence_strength.accepted_field_strength(strict, f)
                                in evidence_strength.SUPPORTED_CLASSES],
            "verified": [f for f, c in classes.items() if c in evidence_strength.SUPPORTED_CLASSES],
            "contradicted": [f for f, c in classes.items() if c == "contradicted"]}


def _value(company: Any, name: str) -> Any:
    held = getattr(company, name, None)
    return getattr(held, "value", held)


def compare(before: Any, after: Any) -> dict[str, Any]:
    """Yes/no answers only: no value a provider returned is written down."""
    from csg import contact_relevance, geo_scope, titles

    old, new = _people(before), _people(after)
    found = [p for p in old if any(titles.same_person(*p, *q) for q in new)]
    recruiting = [p for p in old if contact_relevance.classify({"position": p[1]}).suitable]
    hq_old, hq_new = _value(before, "headquarters"), _value(after, "headquarters")
    state = lambda v: geo_scope.normalize_state(v.get("state")) if isinstance(v, dict) else None
    size_old, size_new = _value(before, "employee_count"), _value(after, "employee_count")
    amount = lambda v: re.findall(r"\d+(?:\.\d+)?", str(v or ""))
    money_old, money_new = _value(before, "funding"), _value(after, "funding")
    return {
        "leaders_before": len(old), "leaders_after": len(new), "leaders_kept": len(found),
        "leaders_new": sum(not any(titles.same_person(*q, *p) for p in old) for q in new),
        "recruiting_before": len(recruiting), "recruiting_kept": sum(p in found for p in recruiting),
        "hq_state_same": None if not state(hq_old) or not state(hq_new) else state(hq_old) == state(hq_new),
        "headcount_within_25pct": None if not size_old or not size_new else
            abs(int(size_new) - int(size_old)) <= 0.25 * int(size_old),
        "funding_amount_same": None if not amount(money_old) or not amount(money_new) else
            amount(money_old)[0] == amount(money_new)[0],
    }


def reference(domain: str, company: Any) -> Optional[dict[str, int]]:
    """How many of the hiring decision-makers of an independent list the record holds, and how many people that
    list knows to have left it still shows. The list (``decision_makers.json``, made by hand from public pages,
    not from a provider) covers part of the companies. Counts only."""
    from csg import titles

    path = DATA / "decision_makers.json"
    known = json.loads(path.read_text(encoding="utf-8"))["companies"].get(domain) if path.exists() else None
    if not known:
        return None
    held = _people(company)
    has = lambda p: any(titles.same_person(p[0], p[1], *q) for q in held)
    sure = [p for p in known["people"] if p[2] == "company"]
    return {"known": len(known["people"]), "held": sum(map(has, known["people"])), "sure": len(sure),
            "sure_held": sum(map(has, sure)), "former_shown": sum(map(has, known.get("not_current") or []))}


def disagreements(before: Any, after: Any) -> list[str]:
    """For a person to judge, on screen only (``--show``): what differs, and where each side has it from."""
    from csg import titles

    out = []
    source = lambda c, f: next((str(e.get("source_url")) for e in reversed(c.research_evidence)
                                if isinstance(e, dict) and e.get("field") == f), "-")
    for name, field in (("employee_count", "employee_range"), ("funding", "funding"), ("headquarters", "headquarters")):
        old, new = _value(before, name), _value(after, name)
        if old != new:
            out.append(f"{name}: {old} [{source(before, field)}] | {new} [{source(after, field)}]")
    old, new = _people(before), _people(after)
    out += [f"leader lost: {p}" for p in old if not any(titles.same_person(*p, *q) for q in new)]
    out += [f"leader new: {q}" for q in new if not any(titles.same_person(*q, *p) for p in old)]
    return out


def score(cfg: Any, base: Any, research: Any, postings: list[Any], at: datetime) -> tuple[str, float]:
    from csg import scoring

    scored = base.model_copy(deep=True)
    if research is not base:
        for name in SCORED:
            setattr(scored, name, getattr(research, name))
        jobs = {k: v for k, v in base.research_outcomes.items() if k.startswith(("_job", "_ats"))}
        scored.research_outcomes = {**research.research_outcomes, **jobs}
    result = scoring.evaluate(cfg, scored, postings, at)
    return result.tier, result.score


# --- one arm ------------------------------------------------------------------------------

def _oracle(domain: str, base: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """For the rehearsal: all the evidence the control holds, given back as search results and as the
    model's answer. It shows what the new route loses when the search finds everything."""
    from csg import recency
    from csg.discovery import pipeline_v2

    answer: dict[str, Any] = {}
    pages: dict[str, list[str]] = {}
    size = str(_value(base, "employee_count") or "")
    # The record behind the stored headcount first: a page with another figure is evidence too.
    evidence = sorted(base.research_evidence, key=lambda i: not (
        i.get("field") == "employee_range" and size and size in re.sub(r"(?<=\d),(?=\d)", "", str(i.get("claim")))))
    for item in evidence:
        url, field, said = item.get("source_url"), item.get("field"), str(item.get("excerpt") or "")
        if not url or not said or field not in pipeline_v2.all_fields():
            continue
        said = re.sub(r"\(https?://\S+\)", "", said).strip()
        pages.setdefault(url, []).append(said)
        claim = item.get("claim")
        if field == "leadership":
            person = recency._claim_of(item)
            if person.get("name"):
                answer.setdefault(field, []).append(
                    {"name": person["name"], "title": person.get("title"), "source_url": url, "excerpt": said})
            continue
        value = claim.get(field) if isinstance(claim, dict) and field in claim else claim
        key = "company_type" if field == "company_classification" else field
        if isinstance(value, dict) and key in value:
            value = value[key]
        if key == "employee_range" and isinstance(value, int):
            key = "employee_count"
        if value and key not in answer and not (key.startswith("employee") and {"employee_count", "employee_range"}
                                                & set(answer)):
            answer.update({key: value, f"{key}_source_url": url, f"{key}_excerpt": said[:200]})
    title = base.name or domain
    return answer, [{"url": u, "title": title, "text": "\n".join(dict.fromkeys(t))} for u, t in pages.items()]


def _name_pattern(name: str) -> re.Pattern[str]:
    plain = re.sub(r"\b(?:dr|mr|ms|mrs|prof)\.?\s+", "", name, flags=re.I).split(",")[0]
    words = [w for w in re.findall(r"[\w'\u2019-]+", plain) if len(w) > 1]
    if len(words) < 2:
        return re.compile(rf"\b{re.escape(plain.strip())}\b", re.I)
    return re.compile(rf"\b{re.escape(words[0])}\W+(?:[\w.'\u2019\"()-]+\W+){{0,2}}?{re.escape(words[-1])}\b", re.I)


def _stated_office(line: str, hit: re.Match[str], title: str) -> str:
    """The office in the source's own words, as the model is told to give it; else the control's."""
    from csg import search_provider as sp

    after = re.match(r"[\s*]*(?:,|:|\(|\||[-\u2013\u2014]|is|as)[\s*]*(?:the |our |an? )?([^.;|()\u2026]{3,80})", line[hit.end():])
    said = re.split(r"\s+(?:at|of|for|with)\s+(?=[A-Z])|\s+[-\u2013\u2014]\s+|:|,? on the | will | has | who |\s+and\s+[A-Z]\w+ [A-Z]\w+,", after[1])[0].strip(" ,*") if after else ""
    return said if sp._OFFICE.search(said) else title


def stand_in_reader(text: str, people: list[tuple[str, str]]) -> dict[str, Any]:
    """What a perfect reader would answer about ``people`` from this request, and nothing else."""
    from csg import search_provider as sp

    blocks = re.split(r"^=== RESULT \d+: (\S+) ===$", text.split("\nRESULTS\n", 1)[1], flags=re.M)[1:]
    found = []
    for name, title in people:
        pattern, best = _name_pattern(name), None
        for url, body in zip(blocks[::2], blocks[1::2]):
            for line in body.splitlines():
                if not (hit := pattern.search(line)):
                    continue
                words = [w.lower() for w in re.findall(r"[A-Za-z]{3,}", title)]
                near = line[max(0, hit.start() - 120):hit.end() + 120]
                rank = (sum(w in near.lower() for w in words), bool(sp._OFFICE.search(near)))
                if best is None or rank > best[0]:
                    after = " ".join(line[hit.start():].split()[:24])
                    before = " ".join(line[:hit.start()].split()[-10:])
                    stated = after if sp._OFFICE.search(after) or not before else " ".join(
                        f"{before} {line[hit.start():]}".split()[:24])
                    best = (rank, {"name": " ".join(hit[0].split()), "title": _stated_office(line, hit, title), "source_url": url,
                                   "excerpt": stated})
        if best:
            found.append(best[1])
    return {"leadership": found} if found else {}


def label(name: str) -> str:
    from csg import search_provider as sp

    return "exa_lite" if name == sp.EXA and sp._exa_type() == "lite" else name


def folder_of(args: argparse.Namespace) -> str:
    return args.command + ("_people" if args.people_only else "") + ("_again" if args.again else "")


async def arm(name: str, rows: list[dict[str, Any]], args: argparse.Namespace) -> None:
    import httpx

    from csg import claim_matching, db, diagnostics, gemini_queue, page_confirmation, usage_tracker
    from csg import search_provider as sp
    from csg.config import load_config
    from csg import discover
    from csg.discovery import gemini_keys, reply_journal, research, site_profile
    from csg.models import Company
    from csg.pipeline import label_postings

    def blocked(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the database is blocked in a trial")

    rehearsal = args.command == "rehearse"
    people_only = args.command == "people"
    db.connect = blocked
    diagnostics._persist_event = lambda _row: None
    gemini_queue._reserve = lambda: {"wait_seconds": 0, "current_rpm": 1}
    gemini_queue._record = lambda *_a, **_k: {"current_rpm": 1}
    usage: list[dict[str, Any]] = []
    usage_tracker._enqueue = usage.append
    research._EMPTY_GROUNDING_RETRY_DELAY = 0

    cfg = load_config()
    held = {r["domain"]: r for r in rows}
    replies = json.loads((DATA / "replies.json").read_text(encoding="utf-8"))
    out = DATA / folder_of(args) / label(name)
    out.mkdir(parents=True, exist_ok=True)
    install_web(DATA / "web", {"control": "record", "rehearse": "offline"}.get(args.command, "read"))
    if args.command == "rehearse" or all((DATA / "records" / f"{d}.json").exists() for d in held) and name == CONTROL:
        # Every page is already kept, so no site needs a pause between requests.
        crawl = site_profile.SafeSiteFetcher.__init__
        site_profile.SafeSiteFetcher.__init__ = functools.partialmethod(crawl, per_host_delay=0.0)
    ledger = Ledger(DATA / ("spend.jsonl" if args.command == "run" else "rehearsal.jsonl"), args.max_usd)
    tokens: dict[str, list[dict[str, Any]]] = {r["domain"]: [] for r in rows}
    bases = {r["domain"]: db._row_to_company(r["company"]) for r in rows}
    record = lambda d: Company.model_validate_json((DATA / "records" / f"{d}.json").read_text(encoding="utf-8"))
    oracle = {d: _oracle(d, record(d)) for d in held} if rehearsal else {}
    known = {d: _people(record(d)) for d in held} if people_only else {}
    real_client = gemini_keys.make_gemini_client
    current: Any = __import__("contextvars").ContextVar("trial_domain")

    def client(key: str) -> Any:
        domain = current.get()
        return guarded_client(real_client(key) if args.command == "run" else None, ledger, name, tokens[domain],
                              (lambda _text: oracle[domain][0]) if rehearsal else
                              (lambda text: stand_in_reader(text, known[domain])) if people_only else None)

    gemini_keys.make_gemini_client = client

    read_own_site = research._read_own_site

    async def own_site(company: Any) -> list[Any]:
        row = held[company.domain]
        if not row["extract"]:          # the original run could not read this site; no arm may
            research._site_status.set("unreadable")
            return []
        return await read_own_site(company) or [claim_matching.read_document(
            p["url"], "<html><body>" + "".join(f"<p>{html.escape(b)}</p>" for b in p["blocks"]) + "</body></html>")
            for p in row["pages"]]

    research._read_own_site = own_site
    if people_only or args.people_only:         # only the searches that look for people: the free credit is needed elsewhere
        every = sp.queries_for

        def people_queries(company: Any, name_: str, provider: str, stage: str, asked: Any, topics: Any = (), **more: Any) -> Any:
            if args.people_only and stage == "recover":
                return []
            made = every(company, name_, provider, stage, set(asked) & sp._PEOPLE, set(topics) & sp._PEOPLE, **more)
            return [q for q in made if q.people] if args.people_only else made

        sp.queries_for = people_queries
    if rehearsal:
        def answer(request: httpx.Request) -> httpx.Response:
            pages = oracle[current.get()][1]
            return httpx.Response(200, json={"results": [
                {**p, "highlights": [p["text"][:1500]]} for p in pages]} if "exa.ai" in request.url.host else {
                "organic": [{"link": p["url"], "title": p["title"], "snippet": p["text"][:1500]} for p in pages]})
        sp.new_client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer))

    results: dict[str, Any] = {}
    slots = asyncio.Semaphore(args.workers)

    async def one(row: dict[str, Any]) -> None:
        domain, base = row["domain"], bases[row["domain"]]
        current.set(domain)
        async with slots:
            started = time.monotonic()
            hint = (base.research_outcomes.get("industry") or {}).get("status") == "discovery_hint_unverified"
            company = Company(domain=domain, name=row["name"], industry=base.industry if hint else None)
            problem = None
            try:
                stages = replies[domain] if name == CONTROL else {
                    k: v for k, v in replies[domain].items() if k == "extract"}
                with reply_journal.use(Replies(stages)):
                    await research.enrich_company_firmographics(company, run_id="search-trial", timeout_seconds=600.0)
                if row["extract"]:
                    await discover._profile_official_site(
                        company, None, None, None, failure_reason=None, checkpoint_load=None)
            except Exception as exc:
                problem = type(exc).__name__
            postings = [p for p in (db._row_to_posting(r) for r in row["postings"])
                        if p and db.is_validated_current_posting(p)]
            for posting in postings:        # the run scored them on the day it first saw them
                posting.first_seen = None
            label_postings(cfg, postings)
            async with page_confirmation.PageReader() as reader:
                await page_confirmation.confirm_safely(company, reader, postings=postings)
            at = datetime.fromisoformat(row["score"]["scored_at"].replace("Z", "+00:00"))
            record_of = lambda c: {**dict(zip(("tier", "score"), score(cfg, base, c, postings, at))), **facts(c)}
            against = base if name == CONTROL else record(domain)
            before = record_of(against)
            if name == CONTROL:
                (DATA / "records").mkdir(exist_ok=True)
                (DATA / "records" / f"{domain}.json").write_text(company.model_dump_json(), encoding="utf-8")
            v2 = company.research_outcomes.get("_v2") or {}
            asked = v2.get("search_provider") or {}
            stages = asked.get("stages") or {}
            results[domain] = {
                "problem": problem, "failed_stages": [s["stage"] for s in v2.get("skipped") or []
                                                      if s["why"] == "search_provider_failed"],
                "original": {"tier": row["score"]["tier"], "score": row["score"]["score"], **facts(base),
                             "replayed": score(cfg, base, base, postings, at)},
                "before": before, "after": record_of(company), "compared": compare(against, company),
                "reference": {"before": reference(domain, against), "after": reference(domain, company)},
                "set_aside": len((company.research_outcomes.get("leadership") or {}).get("superseded_people") or []),
                "targeted": sum(s.get("targeted", 0) for s in stages.values()),
                "former_left_out": sum(s.get("former_holders_left_out", 0) for s in stages.values()), "openings": len(postings), "site_read": bool(row["extract"]),
                "searches": asked.get("queries", 0), "failed_searches": asked.get("failed", 0),
                "search_usd": asked.get("usd", 0.0), "opened": sum(s.get("opened", 0) for s in stages.values()),
                "values_without_a_result": sum(s.get("values_without_a_result", 0) for s in stages.values()),
                "gemini": tokens[domain], "seconds": round(time.monotonic() - started, 1)}
            (out / f"{domain}.json").write_text(json.dumps(results[domain]), encoding="utf-8")
            print(f"{len(results):>3}/{len(rows)} {domain} {row['score']['tier']} -> {results[domain]['after']['tier']}"
                  f"  {problem or ''}", file=sys.stderr, flush=True)
            if args.show:
                print("\n".join(f"    {line}" for line in disagreements(against, company)), file=sys.stderr, flush=True)

    # In the control no provider is chosen, so today's Google flow runs, on saved replies only.
    chosen = contextlib.nullcontext(sp.Trial(name, 0)) if name == CONTROL else sp.trial(name, args.max_searches)
    with chosen as trial, contextlib.redirect_stdout(io.StringIO()):
        await asyncio.gather(*(one(r) for r in rows))
    print(f"searches sent {trial.used}, refused {trial.refused}; Gemini so far, all arms: ${ledger.spent:.2f}")
    if name != CONTROL:
        print(usage_check(usage, results, len(rows)))
        if args.command == "run":       # counts, tokens and prices only: nothing a provider returned
            kept = ("created_at", "provider", "stage", "domain", "run_id", "success", "error_kind", "attempt_no", "request_id",
                    "call_kind", "prompt_tokens", "completion_tokens", "thinking_tokens", "cached_tokens", "tool_tokens",
                    "total_tokens", "grounding_requests", "est_cost_usd", "pricing_version", "latency_ms")
            path = out.parent / f"usage-{out.name}-{os.getpid()}.json"
            path.write_text(json.dumps([{k: r.get(k) for k in kept} for r in usage]), encoding="utf-8")


def usage_check(usage: list[dict[str, Any]], results: dict[str, Any], companies: int) -> str:
    """What the usage page would show for these companies, beside what the research itself counted."""
    from csg import cost, usage_insights

    per_query = (cost.grounding_rates() or {}).get("per_thousand_after", 14.0) / 1000
    services, units = usage_insights.services(usage, per_query), usage_insights.units(usage, per_query)
    lines = [f"  {n:<14} calls {s['requests']:>4}  searches {s['searches']:>4}  retries {s['retry_attempts']:>3}  failed "
             f"{s['failures']:>3}  tokens {s['total_tokens']:>9,}  ${s['cost_usd']:.4f}" for n, s in services.items()]
    counted = (sum(r["searches"] - r["failed_searches"] for r in results.values()),
               sum(r["search_usd"] for r in results.values()), sum(len(r["gemini"]) for r in results.values()))
    shown = (services["exa"]["searches"] + services["serper"]["searches"],
             services["exa"]["cost_usd"] + services["serper"]["cost_usd"],
             services["gemini"]["requests"] - services["gemini"]["failures"])
    same = shown[0] == counted[0] and abs(shown[1] - counted[1]) < 1e-3 and shown[2] in (counted[2], shown[2] if not counted[2] else None)
    return "\n".join([
        "usage page:", *lines,
        f"  per company ${units['measured_usd'] / max(units['researched_companies'], 1):.4f} "
        f"({units['researched_companies']} of {companies})",
        f"  searches, search cost and answered Gemini requests (not counted in a rehearsal) {'agree with' if same else 'DIFFER from'} the research's own "
        f"count: {shown[0]}/{counted[0]}, ${shown[1]:.4f}/${counted[1]:.4f}, {shown[2]}/{counted[2]}"])


# --- the report ---------------------------------------------------------------------------

def google_cost(rows: list[dict[str, Any]]) -> dict[str, float]:
    """The original run's search stages: tokens as recorded, every search at $14 per 1,000."""
    tokens = searches = count = 0.0
    for row in rows:
        for stage, (usd, queries, *_rest) in row["cost"].items():
            if stage in ("enrich_search", "enrich_search_b", "enrich_recover"):
                tokens, searches, count = tokens + usd, searches + queries * 0.014, count + queries
    return {"tokens": tokens / len(rows), "searches": searches / len(rows), "count": count / len(rows)}


def summary(folder: Path, rows: list[dict[str, Any]]) -> dict[str, Any]:
    companies = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))}
    n = len(companies)
    used = [r for r in rows if r["domain"] in companies]
    google = google_cost(used)
    each = list(companies.values())
    total = lambda f: sum(f(c) for c in each)
    mean = lambda f: total(f) / n
    qualified = [c for c in each if c["before"]["tier"] != "D"]
    search_usd, gemini_usd = mean(lambda c: c["search_usd"]), mean(lambda c: sum(t["usd"] for t in c["gemini"]))
    fixed = sum(FIXED_USD.values())
    rate = lambda key: (lambda got: f"{sum(got)}/{len(got)}")(
        [c["compared"][key] for c in each if c["compared"][key] is not None])
    kept = lambda key: (total(lambda c: c["compared"][f"{key}_kept"]), total(lambda c: c["compared"][f"{key}_before"]))
    has = lambda side, kind, field: total(lambda c: field in c[side][kind])
    leaders = kept("leaders")
    strict = lambda c: len(c["after"].get("verified_strict", c["after"]["verified"]))   # the control has one count
    passed = {
        "every Tier B/C company keeps its tier": all(c["after"]["tier"] == c["before"]["tier"] for c in qualified),
        "verified facts do not fall": total(strict)
            >= total(lambda c: len(c["before"]["verified"])),
        "at least 95% of leaders kept": leaders[0] >= 0.95 * leaders[1]}
    return {
        "arm": folder.name, "kind": folder.parent.name, "companies": n,
        "not finished": [d for d, c in companies.items() if c["problem"] or c["failed_stages"]],
        "cost per company": {"searches": round(search_usd, 4), "gemini": round(gemini_usd, 4),
                             "other steps": round(fixed, 4), "total": round(search_usd + gemini_usd + fixed, 4),
                             "google today": round(google["tokens"] + google["searches"] + fixed, 4)},
        "cost per 1,000": {"new": round(1000 * (search_usd + gemini_usd + fixed)),
                           "google today, after 5,000 free searches": round(
                               1000 * (google["tokens"] + google["searches"] + fixed)
                               - min(5000, 1000 * google["count"]) * 0.014)},
        "searches per company": {"new": round(mean(lambda c: c["searches"]), 1), "google": round(google["count"], 1)},
        "verified facts": {side: total(lambda c: len(c[side]["verified"])) for side in ("before", "after")},
        "verified without the provider's page copies": total(strict),
        "fields with a value": {side: total(lambda c: len(c[side]["accepted"])) for side in ("before", "after")},
        "contradicted fields": {side: total(lambda c: len(c[side]["contradicted"])) for side in ("before", "after")},
        "leaders": {"kept": leaders[0], "before": leaders[1], "new": total(lambda c: c["compared"]["leaders_new"])},
        "decision-makers of the independent list": {side: {
            key: total(lambda c: ((c.get("reference") or {}).get(side) or {}).get(key, 0))
            for key in ("held", "known", "sure_held", "sure", "former_shown")} for side in ("before", "after")},
        "targeted searches": total(lambda c: c.get("targeted", 0)),
        "recruiting leaders": dict(zip(("kept", "before"), kept("recruiting"))),
        "hiring fit": {f"{kind} {side}": has(side, kind, "hiring_service_fit")
                       for kind in ("accepted", "verified") for side in ("before", "after")},
        "agreement": {k: rate(k) for k in ("hq_state_same", "headcount_within_25pct", "funding_amount_same")},
        "tiers": {"same": total(lambda c: c["after"]["tier"] == c["before"]["tier"]),
                  "B/C kept": f"{sum(c['after']['tier'] == c['before']['tier'] for c in qualified)}/{len(qualified)}",
                  "changed": {d: f"{c['before']['tier']} -> {c['after']['tier']}" for d, c in companies.items()
                              if c["after"]["tier"] != c["before"]["tier"]},
                  "median score change": round(statistics.median(
                      c["after"]["score"] - c["before"]["score"] for c in each), 1)},
        "passed": passed, "seconds per company": round(statistics.median(c["seconds"] for c in each)),
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("control", "rehearse", "people", "run", "report"))
    parser.add_argument("provider", nargs="?", choices=("exa", "serper", "hybrid"))
    parser.add_argument("--only", default="", help="comma-separated domains")
    parser.add_argument("--part", default="", help="2/4 = the second quarter of the companies")
    parser.add_argument("--show", action="store_true", help="print, never save, the facts that differ")
    parser.add_argument("--again", action="store_true", help="a second run of the same companies, kept apart")
    parser.add_argument("--people-only", action="store_true", help="run: only the searches for people, read by"
                        " Gemini, first round only; kept apart, and good for leaders alone")
    parser.add_argument("--max-usd", type=float, default=float("inf"))
    parser.add_argument("--max-searches", type=int, default=900)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args(argv)
    rows = json.loads((DATA / "inputs.json").read_text(encoding="utf-8"))
    if args.command == "report":
        for folder in sorted(p for kind in ("control", "rehearse", "people", "run", "run_people", "run_again") for p in (DATA / kind).glob("*")
                             if any(p.glob("*.json"))):
            print(json.dumps(summary(folder, rows), indent=1))
        return 0
    if not args.provider and args.command in ("run", "people"):
        parser.error("say which provider")
    if args.people_only and args.command != "run":
        parser.error("--people-only goes with run")
    if args.only:
        rows = [r for r in rows if r["domain"] in set(args.only.split(","))]
    if args.part:
        part, parts = map(int, args.part.split("/"))
        rows = rows[part - 1::parts]
    isolate(args.command != "run", searches=args.command == "people")
    from csg import search_provider as sp

    arms = [CONTROL] if args.command == "control" else [args.provider] if args.provider else ["exa", "serper"]
    for provider in arms:
        if args.command in ("run", "people") and (missing := [p for p in sp._USES[provider] if not sp._key(p)]):
            print(f"{', '.join(sp._KEYS[p] for p in missing)} is not set. Nothing was sent.")
            return 2
        asyncio.run(arm(provider, rows, args))
        print(json.dumps(summary(DATA / folder_of(args) / label(provider), rows), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
