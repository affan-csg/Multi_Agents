"""CLI.

`discover` is the entrypoint: give it a region and it finds, researches,
scores, and ranks companies against the ICP in config/icp.yaml. It needs
GEMINI_API_KEY (discovery and firmographic research are LLM-backed); the
scoring that follows is deterministic and free.

`report`/`show`/`export`/`suppress` read what a run produced -- no API calls.
`qualify` needs GEMINI_API_KEY (see qualify.py), and
`contacts` spends Hunter.io quota. Both are explicit, never automatic.
"""

from __future__ import annotations

import asyncio
from collections import Counter
import json
import uuid
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import (contacts as contacts_mod, db, discover as discover_mod, export, handoff, js_render as js_render_mod,
               page_confirmation, pipeline, qualify as qualify_mod, re_research as re_research_mod,
               redetect as redetect_mod, rescore as rescore_mod, snapshots, source_access as source_access_mod)
from . import advance as advance_mod
from .http import Fetcher
from .config import load_config
from .discovery import DiscoveryError, research as research_mod
from .job_outcomes import readable_notes
from .models import provenance_value

app = typer.Typer(add_completion=False, help="CSG Research/ICP Agent")
console = Console()


def _cfg(path: Optional[Path]):
    try:
        return load_config(path)
    except Exception as exc:
        console.print(f"[red]config error:[/red] {exc}")
        raise typer.Exit(1)


def _funnel(s: pipeline.Stats) -> None:
    t = Table(title="Funnel", show_header=False, box=None, pad_edge=False)
    t.add_column(style="dim", width=26)
    t.add_column(justify="right")
    t.add_row("companies", str(s.companies))
    t.add_row("suppressed", str(s.suppressed))
    t.add_row("no ATS board found", "unavailable" if s.no_ats_reported is None else str(s.no_ats))
    t.add_row("ATS resolved", str(s.ats_found))
    t.add_row("  board empty (0 reqs)", str(s.no_reqs))
    t.add_row("reqs stored", str(s.reqs_fetched))
    t.add_row("  verified (counted)", str(s.reqs_verified))
    t.add_row("  unverified (not counted)", str(s.reqs_unverified))
    t.add_row("disqualified", str(s.disqualified))
    t.add_row("[bold]scored[/bold]", f"[bold]{s.scored}[/bold]")
    console.print(t)

    if s.ats_found:
        console.print(f"\n[dim]detection:[/dim] " + "  ".join(f"{k}={v}" for k, v in s.detected_by.items())
                      + "   [dim]providers:[/dim] " + "  ".join(f"{k}={v}" for k, v in s.providers.items()))

    tt = Table(title="\nTiers", show_header=True, box=None)
    for tier in ("A", "B", "C", "D"):
        tt.add_column(tier, justify="center")
    tt.add_row(*(f"[bold]{s.tiers[x]}[/bold]" for x in ("A", "B", "C", "D")))
    console.print(tt)

    if s.dq_reasons:
        console.print("\n[dim]disqualification reasons:[/dim]")
        for reason, n in sorted(s.dq_reasons.items(), key=lambda kv: -kv[1]):
            console.print(f"  {n:>4}  {reason}")


@app.command()
def discover(
    region: Optional[str] = typer.Argument(
        None, help="Region to search (e.g. 'GA', 'East Coast'). "
                   "Defaults to the active region in icp.yaml."),
    limit: int = typer.Option(100, "--limit", "-n", help="Max companies to discover"),
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass the HTTP cache"),
    label: Optional[str] = typer.Option(None, "--label", help="Human name for this run"),
    auto_qualify_top: Optional[int] = typer.Option(
        None, "--auto-qualify-top", help="After discovery, take the top N scored companies "
        "(by score) and qualify + find contacts for whichever of those land in Tier A or B "
        "-- a lower-tier company in the top N is found and shown, but not qualified/contacted. "
        "Costs real Gemini tokens and Hunter.io quota -- shows one combined confirmation before "
        "spending (skip with --yes)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the --auto-qualify-top cost confirmation"),
) -> None:
    """Autonomous pipeline: discover -> enrich -> ATS -> score -> tier -> export.

    The region is the only input; every other criterion (size, financials,
    practice areas, priority) comes from the embedded ICP in icp.yaml.

    Contact discovery and qualification are separate steps by default -- run
    `csg qualify`/`csg contacts` afterwards, or pass --auto-qualify-top N to
    find the top N and chain qualify+contacts for whichever of those are
    Tier A/B, with one confirmation.
    """
    cfg = _cfg(config)
    target = cfg.resolve_region(region)

    console.print(f"\n[bold cyan]{'='*60}[/bold cyan]")
    console.print(f"[bold]CSG Autonomous Discovery[/bold] -- "
                  f"Region: [green]{target}[/green]  Limit: {limit}")
    console.print(f"[dim]profile={cfg.raw['profile']}  "
                  f"ICP: {int(cfg.size['sweet_min'])}-{int(cfg.size['sweet_max'])} emp, "
                  f"{len(cfg.enabled_areas)} practice areas[/dim]")
    console.print(f"[bold cyan]{'='*60}[/bold cyan]\n")

    conn = db.connect()
    try:
        # The qualify+contacts add-on spends real quota, so ask before
        # discover_mod.run_discovery does any of that work -- confirming
        # after the fact would mean the spend already happened. Preview the
        # same top-N/tier-A/B selection run_discovery will use.
        confirmed_top = auto_qualify_top
        if auto_qualify_top and not yes:
            confirmed_top = _confirm_auto_qualify(auto_qualify_top)
            if confirmed_top is None:
                return

        with console.status("[cyan]starting...") as status:
            def progress(stage: str, done: int, total: int, detail: str) -> None:
                status.update(f"[cyan]{stage}[/cyan] {done}/{total}  {detail}")

            try:
                stats = asyncio.run(discover_mod.run_discovery(
                    cfg, region=region, limit=limit, conn=conn,
                    label=label, use_cache=not no_cache, on_progress=progress,
                    auto_qualify_top=confirmed_top,
                    # The CLI keeps its explicit --auto-qualify-top opt-in +
                    # cost confirmation above rather than the API route's
                    # automatic-by-default behavior -- a person running raw
                    # commands should consciously choose to spend quota.
                    auto_pipeline=False,
                ))
            except DiscoveryError as exc:
                console.print(f"[red]discovery failed:[/red] {exc}")
                raise typer.Exit(1)

        for line in _discovery_target_lines(stats):
            console.print(line)

        if not stats.discovered:
            console.print("[yellow]No companies discovered.[/yellow] "
                          "Try a different region or raise --limit.")
            return

        console.print(f"[green]discovered[/green] {stats.discovered}   "
                      f"[green]enriched[/green] {stats.enriched}   "
                      f"[dim]reused {stats.enrich_skipped} already researched[/dim]\n")

        if stats.pipeline:
            _funnel(stats.pipeline)

        for kind, path in stats.exports.items():
            console.print(f"[green]exported[/green] {path}")

        _top_prospects(conn, stats.run_id, target)

        if confirmed_top:
            _print_auto_qualify_result(stats)
    finally:
        conn.close()


@app.command("resume-run")
def resume_run(
    run_id: str = typer.Argument(..., help="The run that stopped before scoring what it saved."),
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Only list the companies the run saved but never scored."),
) -> None:
    """Finish a run that saved researched companies and stopped before scoring them.

    The companies are found from the run's own record on each saved company, so no job or
    checkpoint is needed (a command-line run has none). Discovery is not repeated and nothing
    already researched is researched again: stored research that is complete is reused as it is.
    Companies this run already scored are left alone, and the run keeps its id."""
    cfg = _cfg(config)
    conn = db.connect()
    try:
        domains = db.unscored_run_companies(conn, run_id)
        if not domains:
            console.print(f"[green]nothing to resume:[/green] run {run_id} has no saved company left unscored "
                          "(a run saved by an older version leaves no such record; resume it from the "
                          "Dashboard, which has its job's checkpoints).")
            return
        console.print(f"run {run_id} saved {len(domains)} compan{'y' if len(domains) == 1 else 'ies'} "
                      f"it never scored: {', '.join(domains)}")
        if dry_run:
            return
        try:
            stats = asyncio.run(discover_mod.resume_stalled(cfg, run_id, domains, conn=conn))
        except DiscoveryError as exc:
            console.print(f"[red]resume failed:[/red] {exc}")
            raise typer.Exit(1)
        console.print(f"[green]reused[/green] {stats.enrich_skipped} already researched   "
                      f"[green]enriched[/green] {stats.enriched}\n")
        if stats.pipeline:
            _funnel(stats.pipeline)
    finally:
        conn.close()


@app.command("redetect-ats")
def redetect_ats(
    run_id: Optional[str] = typer.Option(None, "--run", help="Only companies scored in this run."),
    domain: list[str] = typer.Option([], "--domain", "-d", help="Only these companies (repeatable)."),
    scope: str = typer.Option(redetect_mod.MISSING_EVIDENCE, "--scope",
                              help="missing_evidence: no record of what detection saw (default); "
                                   "unconfirmed: every company with no confirmed job signal; "
                                   "adapter_available: those whose careers page links a board Research reads now "
                                   "(ADP, Gem, JazzHR, TriNet Hire) but was recorded before it could."),
    limit: int = typer.Option(25, "--limit", help="At most this many companies in one invocation."),
    apply: bool = typer.Option(False, "--apply", help="Append the results to the companies. Without it nothing is written."),
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
) -> None:
    """Read the job sources of companies with no ATS and no record of why, again, and append what is seen.

    Plain HTTP detection and job discovery (and a browser for a script-drawn page, if one is installed). No model,
    no Hunter, no grounded search, no email. Without --apply it only prints what it found. With --apply the result
    is ADDED to each company as a new entry in research_outcomes._ats_redetections: nothing stored is changed
    (not the ATS, the hiring signal, the scores, the postings or the contacts). A company whose source refused or
    throttled us recently is skipped until a cool-down passes; there is no way around that."""
    if scope not in redetect_mod.SCOPES:
        console.print(f"[red]--scope must be one of {', '.join(redetect_mod.SCOPES)}[/red]")
        raise typer.Exit(2)
    cfg = _cfg(config)
    conn = db.connect()
    try:
        rows = db.select_all(conn, "companies", key="domain",
                             select="domain,name,ats_provider,hiring_signal,last_checked,research_outcomes")
        if run_id:
            scored = {r["domain"] for r in conn.select("scores", run_id=f"eq.{run_id}", select="domain")}
            rows = [r for r in rows if r["domain"] in scored]
        if domain:
            wanted = {d.lower().removeprefix("www.") for d in domain}
            rows = [r for r in rows if r["domain"] in wanted]
        chosen = redetect_mod.select(rows, scope)
        if not chosen:
            console.print("[green]nothing to re-detect[/green] for this scope.")
            return
        shown = chosen[:limit]
        console.print(f"{len(chosen)} compan{'y' if len(chosen) == 1 else 'ies'} to re-detect"
                      + (f"; reading the first {limit}" if len(chosen) > limit else "")
                      + ("" if apply else "  [dim](dry run: nothing is written; add --apply to append the results)[/dim]"))

        def line(item: dict) -> None:
            state = item["state"]
            if state == "cooling_down":
                console.print(f"  {item['domain']:28} [yellow]cooling down[/yellow] until {item['retry_after']} (a source refused us)")
            elif state == "failed":
                console.print(f"  {item['domain']:28} [red]failed[/red] {item['error']}")
            else:
                result = (item["record"].get("result") or {})
                access = source_access_mod.access_status({redetect_mod.KEY: {"entries": [item["record"]]}})
                found = (f"{result.get('ats_provider')} board, {item['verified']} verified opening(s)" if result.get("ats_provider")
                         else access["label"] if access else (result.get("outcome") or "nothing found"))
                console.print(f"  {item['domain']:28} [green]{state}[/green] {found}")

        async def go() -> list[dict]:
            h = cfg.http
            async with js_render_mod.session(), Fetcher(
                user_agent=h["user_agent"], per_host_delay=float(h["per_host_delay_seconds"]),
                timeout=float(h["timeout_seconds"]), cache_ttl_hours=float(h["cache_ttl_hours"]),
                max_concurrency=int(h["max_concurrency"]),
            ) as fetcher:
                return await redetect_mod.run(fetcher, conn, shown, apply=apply, limit=limit, report=line)

        summary = asyncio.run(go())
        counts: dict[str, int] = {}
        for item in summary:
            counts[item["state"]] = counts.get(item["state"], 0) + 1
        console.print("  ".join(f"{state}: {n}" for state, n in sorted(counts.items())))
    finally:
        conn.close()


_STOP_REASON_TEXT = {
    "target_reached": "target reached",
    "exhausted": "discovery exhausted: further searches found no new eligible companies",
    "round_limit": "stopped at the search-round limit",
    "provider_error": "stopped early: the search provider failed",
    "no_results": "the search returned no companies",
}


def _discovery_target_lines(stats) -> list[str]:
    """Found-versus-requested, and why the search stopped. Nothing is printed for
    the single-pass fallback, which has no stop reason to report."""
    reason = stats.discovery_stop_reason
    if not stats.discovery_target or reason in (None, "single_pass"):
        return []
    if reason == "target_reached" and stats.discovery_shortfall:
        text = f"{stats.discovery_shortfall} left the count during research: outside the region, or already known"   # older runs
    else:
        text = _STOP_REASON_TEXT.get(reason, reason)
    lines = [f"[bold]found[/bold] {stats.eligible_found} of {stats.discovery_target} requested new companies "
             f"[dim]({text}; {stats.discovery_rounds} search round(s))[/dim]"]
    skipped = dict(stats.excluded_before_discovery or {})
    outside = skipped.pop("out_of_region", 0) + skipped.pop("headquarters_unconfirmed", 0)
    unsuitable = skipped.pop("unsuitable", 0)
    if any(skipped.values()):
        lines.append("[dim]skipped as already researched: "
                     + ", ".join(f"{count} {name.replace('_', ' ')}" for name, count in skipped.items() if count)
                     + "[/dim]")
    if outside:
        named = ", ".join(f"{c['domain']} ({c['reason']})" for c in stats.left_out_by_location[:10])
        more = outside - min(len(stats.left_out_by_location), 10)
        lines.append(f"[dim]left out before research because of location: {outside}"
                     + (f": {named}" if named else "") + (f", and {more} more" if named and more > 0 else "")
                     + "[/dim]")
    if unsuitable:
        named = ", ".join(f"{c['domain']} ({c['reason']})" for c in stats.left_out_by_fit[:10])
        lines.append(f"[dim]left out before research because they do not fit: {unsuitable}"
                     + (f": {named}" if named else "") + "[/dim]")
    if stats.outside_after_research:
        named = ", ".join(f"{c['domain']} ({c['reason']})" for c in stats.outside_after_research[:10])
        lines.append(f"[dim]placed outside the region by research, not counted, kept for their own region: "
                     f"{len(stats.outside_after_research)}: {named}[/dim]")
    return lines


def _confirm_auto_qualify(top_n: int) -> Optional[int]:
    """Cost confirmation for --auto-qualify-top, asked before any run starts
    since discover_mod.run_discovery spends the quota itself now. Returns
    top_n to proceed, or None if the user declined."""
    try:
        provider = qualify_mod.backend_name()
    except qualify_mod.QualificationError as exc:
        console.print(f"\n[red]--auto-qualify-top skipped:[/red] {exc}")
        return None
    console.print(f"\n[bold]--auto-qualify-top {top_n}[/bold]  "
                  f"qualify provider={provider}  contacts=hunter.io")
    proceed = typer.confirm(
        f"After discovery, this will qualify + look up Hunter.io contacts for up to {top_n} "
        f"top-scored Tier A/B companies (LLM calls against {provider}; free tier: 25 Hunter.io "
        "searches/MONTH total). Continue?", default=False,
    )
    if not proceed:
        console.print("[yellow]--auto-qualify-top aborted[/yellow] (discovery/scoring will still run)")
        return None
    return top_n


def _print_auto_qualify_result(stats: discover_mod.DiscoveryStats) -> None:
    if stats.auto_qualify_skipped_tier:
        console.print(f"\n[dim]--auto-qualify-top: {stats.auto_qualify_skipped_tier}/"
                      f"{stats.auto_qualify_top_n} of the top {stats.auto_qualify_top_n} are "
                      f"below Tier A/B -- skipped qualify/contacts for those.[/dim]")
    if stats.qualify is None and stats.contacts is None:
        console.print(f"\n[yellow]--auto-qualify-top: no Tier A/B companies in the top "
                      f"{stats.auto_qualify_top_n} to qualify.[/yellow]")
        return
    if stats.qualify and "error" in stats.qualify:
        console.print(f"\n[red]qualify failed:[/red] {stats.qualify['error']}")
    elif stats.qualify:
        console.print(f"\n[green]qualified[/green] {stats.qualify['qualified']}   "
                      f"[yellow]errors[/yellow] {stats.qualify['errors']}")
    if stats.contacts and "error" in stats.contacts:
        console.print(f"[red]contacts failed:[/red] {stats.contacts['error']}")
    elif stats.contacts:
        console.print(f"[green]found[/green] {stats.contacts['found']} companies   "
                      f"[green]{stats.contacts['contacts_saved']}[/green] contacts saved   "
                      f"[yellow]errors[/yellow] {stats.contacts['errors']}")
    console.print(f"\nRe-export to include LLM + contact fields: [bold]csg export --run {stats.run_id}[/bold]")

    if stats.outreach and "error" in stats.outreach:
        console.print(f"[red]Outreach hand-off failed:[/red] {stats.outreach['error']}")
    elif stats.outreach:
        incomplete = stats.outreach.get("status") == "incomplete"
        label = "[yellow]Outreach (incomplete):[/yellow]" if incomplete else "[green]Outreach:[/green]"
        console.print(f"{label} {stats.outreach['imported']} prospect(s) imported, "
                      f"{stats.outreach['item_count']} campaign item(s) drafted "
                      f"(campaign {stats.outreach.get('campaign_id') or '-'})")
        missing = stats.outreach.get("missing") or []
        failed = stats.outreach.get("fetch_failed") or []
        if missing:
            names = ", ".join(missing)
            console.print(f"  [yellow]still missing from the campaign:[/yellow] {names} "
                          f"(the research run is finished; re-run the hand-off to bring them in — "
                          f"it is idempotent and adds only what is missing)")
        if failed:
            fnames = ", ".join(f.get("domain", f) if isinstance(f, dict) else f for f in failed)
            console.print(f"  [yellow]could not fetch from Research this pass:[/yellow] {fnames}")


def _reqs_cell(r: dict) -> str:
    """Render a score row's open-req count for a CLI table, distinguishing a
    confirmed-empty board (plain "0") from a company whose job signal is
    unknown (job discovery exhausted -- "0?", never a bare "0" that reads as
    confirmed). See models.py's HiringSignal / scoring.py's module docstring
    -- this is the CLI's equivalent of the Dashboard's hiring-signal badge."""
    n = r.get("metrics", {}).get("req_count", "")
    if n in ("", None):
        return ""
    if n == 0 and r.get("hiring_signal") == "unknown":
        return "0?"
    return str(n)


def _top_prospects(conn, run_id: str, region: str, limit: int = 100) -> list[dict]:
    """Ranked prospect table -- the run's actual deliverable, printed for the
    operator. discover_mod.run_discovery does its own, identical ranking
    internally for --auto-qualify-top, so this is display-only."""
    rows = [r for r in db.get_scores(conn, run_id) if not r.get("disqualified")]
    ranked = sorted(rows, key=lambda r: -r["score"])[:limit]
    if not ranked:
        console.print("\n[yellow]No qualified prospects in this run.[/yellow]")
        return []

    console.print(f"\n[bold]TOP {len(ranked)} PROSPECTS -- {region}[/bold]")
    t = Table(title=f"run {run_id}")
    t.add_column("#", justify="right", style="dim")
    t.add_column("T", justify="center")
    t.add_column("Score", justify="right")
    t.add_column("Domain")
    t.add_column("Name")
    t.add_column("Emp", justify="right")
    t.add_column("Revenue", justify="right")
    t.add_column("Reqs", justify="right")

    colors = {"A": "bold green", "B": "cyan", "C": "yellow", "D": "dim"}
    for idx, r in enumerate(ranked, 1):
        t.add_row(
            str(idx),
            f"[{colors.get(r['tier'], 'dim')}]{r['tier']}[/]",
            f"{r['score']:.0f}",
            r["domain"],
            (r.get("name") or "")[:28],
            str(provenance_value(r.get("employee_count")) or "-"),
            str(provenance_value(r.get("revenue")) or "-"),
            _reqs_cell(r),
        )
    console.print(t)
    console.print(f"\n[bold green]Discovery complete.[/bold green]  "
                  f"Contacts: [bold]csg contacts --run {run_id}[/bold]   "
                  f"Inspect: [bold]csg show <domain>[/bold]\n"
                  f"[dim]Reqs \"0?\" = job signal unknown (no board/careers page found), "
                  f"not a confirmed zero.[/dim]\n")
    return ranked


@app.command()
def report(
    run_id: Optional[str] = typer.Option(None, "--run", "-r", help="Defaults to latest run"),
    tier: Optional[str] = typer.Option(None, "--tier", "-t", help="Filter, e.g. A or AB"),
    limit: int = typer.Option(30, "--limit", "-n"),
) -> None:
    """Ranked prospect table for a run."""
    conn = db.connect()
    rid = run_id or db.latest_run_id(conn)
    if not rid:
        console.print("[yellow]no runs yet[/yellow]")
        raise typer.Exit(1)

    rows = db.get_scores(conn, rid)
    if tier:
        want = set(tier.upper())
        rows = [r for r in rows if r["tier"] in want]
    rows = [r for r in rows if r["tier"] != "D"][:limit] if not tier else rows[:limit]

    t = Table(title=f"Prospects -- run {rid}")
    t.add_column("T", justify="center")
    t.add_column("Score", justify="right")
    t.add_column("Domain")
    t.add_column("Reqs", justify="right")
    t.add_column("Rel", justify="right")
    t.add_column("MedAge", justify="right")
    t.add_column("Areas")
    t.add_column("HN/FP/FF/BS", justify="right")

    colors = {"A": "bold green", "B": "cyan", "C": "yellow", "D": "dim"}
    for r in rows:
        m, d = r["metrics"], r["dimensions"]
        med = m.get("median_age_days")
        t.add_row(
            f"[{colors[r['tier']]}]{r['tier']}[/]",
            f"{r['score']:.0f}",
            r["domain"],
            _reqs_cell(r),
            str(m.get("relevant_reqs", "")),
            f"{med:.0f}d" if isinstance(med, (int, float)) else "-",
            ", ".join(m.get("top_practice_areas") or [])[:34],
            "/".join(f"{d.get(k, 0):.0f}" for k in
                     ("Hiring Need", "Fill Pain", "Firmographic Fit", "Buying Signals")),
        )
    console.print(t)
    console.print(f"[dim]{len(rows)} shown. HN/FP/FF/BS = the four dimension scores. "
                  f"Reqs \"0?\" = job signal unknown, not a confirmed zero.[/dim]")
    conn.close()


@app.command()
def show(domain: str, run_id: Optional[str] = typer.Option(None, "--run", "-r")) -> None:
    """Full scoring breakdown for one company -- every point, explained."""
    conn = db.connect()
    rid = run_id or db.latest_run_id(conn)
    rows = [r for r in db.get_scores(conn, rid or "") if r["domain"] == domain]

    company = db.get_company(conn, domain)
    if not company:
        console.print(f"[yellow]{domain} not in database[/yellow]")
        raise typer.Exit(1)

    console.print(f"\n[bold]{company.name or domain}[/bold]  ({domain})")
    console.print(f"status={company.status}  ats={company.ats_provider}:{company.ats_token} "
                  f"via {company.ats_detected_by}")
    console.print(f"job discovery: method={company.job_discovery_method} "
                  f"source={company.job_source} hiring_signal={company.hiring_signal}")
    if company.hiring_signal == "unknown" and company.job_discovery_notes:
        console.print(f"[yellow]  {readable_notes(company.job_discovery_notes)}[/yellow]")
    if company.dq_reason:
        console.print(f"[red]disqualified:[/red] {company.dq_reason}")

    if rows:
        r = rows[0]
        console.print(f"\n[bold]score {r['score']:.1f}  tier {r['tier']}[/bold]")
        for k, v in r["dimensions"].items():
            console.print(f"  {k:<20} {v:>6.1f}")
        console.print("\n[bold]why:[/bold]")
        for line in r["explanation"]:
            console.print(f"  {line}")
        console.print(f"\n[dim]completeness: {json.dumps(r['metrics'].get('data_completeness', {}))}[/dim]")

        qual = db.get_qualification(conn, domain, rid) if rid else None
        if qual:
            console.print(f"\n[bold]pain summary[/bold] [dim]({qual['model']})[/dim]")
            console.print(f"  {qual['pain_summary']}")
            console.print(f"\n[bold]recommended angle[/bold]")
            console.print(f"  {qual['recommended_angle']}")

    people = db.get_contacts(conn, domain)
    if people:
        ct = Table(title=f"\nContacts ({len(people)}) [dim]via Hunter.io[/dim]")
        ct.add_column("Name")
        ct.add_column("Position")
        ct.add_column("Email")
        ct.add_column("Conf.", justify="right")
        ct.add_column("Verified")
        for p in people:
            name = " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x) or "-"
            ct.add_row(name, p.get("position") or "-", p["email"],
                       str(p.get("confidence") or "-"), p.get("verification") or "-")
        console.print(ct)

    postings = db.get_validated_postings(conn, domain, run_id=effective_run_id)
    if postings:
        cfg = load_config()
        now = db.utcnow()
        t = Table(title=f"\nOpen reqs ({len(postings)})")
        t.add_column("Title")
        t.add_column("Location")
        t.add_column("Age", justify="right")
        t.add_column("Practice area")
        for p in postings[:25]:
            age = p.age_days(now)
            t.add_row(p.title[:52], (p.location or "-")[:26],
                      f"{age:.0f}d" if age is not None else "-",
                      ", ".join(cfg.classify(p.title)) or "[dim]-[/dim]")
        console.print(t)
    conn.close()


@app.command()
def suppress(domain: str, reason: str = typer.Option("client", "--reason")) -> None:
    """Add a domain to the suppression list (existing clients, DNC, open deals)."""
    conn = db.connect()
    db.add_suppression(conn, domain.lower().strip(), reason)
    console.print(f"[green]suppressed[/green] {domain} ({reason})")
    conn.close()


@app.command("select-top")
def select_top(
    run_id: str = typer.Argument(..., help="Research run_id"),
    top_n: Optional[int] = typer.Argument(
        None, help="How many Tier A/B companies advance (default: icp.yaml outreach.auto_qualify_top_n)"),
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
) -> None:
    """Record a run's Top-N selection: the only companies allowed to advance to Outreach.

    Uses the same ranking and cap as a dashboard run (handoff.select_run). A run
    started with --auto-qualify-top records it itself; use this for a run that did
    not, so it can be handed to Outreach. A selection is recorded once and kept: if
    the run already has one, it is shown and left unchanged. Reads stored scores and
    writes one run record; no provider (Gemini, Hunter) is called.
    """
    cfg = _cfg(config)
    conn = db.connect()
    try:
        n = cfg.auto_qualify_top_n if top_n is None else top_n
        try:
            recorded = handoff.recorded_checkpoint(conn, run_id, strict=True)
        except handoff.SelectionReadError as exc:
            # Whether the run already has a selection is unknown: record nothing.
            console.print(f"[red]{exc}[/red]\nNothing was recorded; try again once the database is reachable.")
            raise typer.Exit(1)
        selection = handoff.select_run(conn, run_id, n, recorded=recorded)
        if not selection.selected and not selection.reused and not db.get_scores(conn, run_id):
            console.print(f"[red]run {run_id} has no scored companies[/red]")
            raise typer.Exit(1)
        if not selection.reused:
            # The first recorded selection wins, even against a concurrent writer.
            try:
                selection, _ = handoff.record_or_adopt(conn, run_id, n, selection)
            except Exception as exc:
                console.print(f"[red]could not record the selection for {run_id}: {type(exc).__name__}: {exc}[/red]\n"
                              "Nothing was recorded.")
                raise typer.Exit(1)
        if selection.reused:
            console.print(f"[yellow]already recorded[/yellow] for {run_id} (kept as is, N={selection.top_n}):")
        else:
            console.print(f"[green]recorded[/green] the Top {n} for {run_id}:")
        rows = {r["domain"]: r for r in selection.selected}
        for i, domain in enumerate(selection.domains, 1):          # the recorded list, exactly
            row = rows.get(domain)
            console.print(f"  {i:>2}. {row['tier']} {row['score']:>5.1f}  {domain}" if row
                          else f"  {i:>2}. [yellow]score record missing[/yellow]  {domain}")
        for domain, reasons in selection.missing.items():
            if domain not in rows and domain not in selection.domains:
                console.print(f"[dim]not selected: {domain}, {reasons[0]['detail']}[/dim]")
        if selection.beyond:
            console.print(f"[dim]beyond the cap, not advanced: "
                          f"{', '.join(r['domain'] for r in selection.beyond)}[/dim]")
    finally:
        conn.close()


@app.command("advance")
def advance_cmd(
    run_id: str = typer.Argument(..., help="A finished research run_id"),
    tiers: Optional[str] = typer.Option(None, "--tiers", help="A, AB or ABC (default: the run's original choice)"),
    limit: Optional[int] = typer.Option(None, "--limit", help="At most this many companies, best score first"),
    apply: bool = typer.Option(False, "--apply", help="Do it; without this, only the plan is shown"),
) -> None:
    """Continue a run that stopped after scoring: select, qualify, find contacts, hand off. No research is repeated.

    A dry run unless --apply. With --apply it spends Gemini and Hunter credits, and Outreach drafts one email per
    new card (nothing is approved or sent). A run records its selection once."""
    conn = db.connect()
    try:
        try:
            current = advance_mod.plan(conn, run_id, tiers.upper() if tiers else None, limit)
        except (advance_mod.AdvanceError, handoff.SelectionReadError) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        console.print(f"run {run_id}: original tiers {current['original_tiers'] or 'not recorded'}; "
                      f"scored per tier {current['available']}")
        if current["unresearched"]:
            console.print(f"[yellow]{current['unresearched']} companies are not researched yet[/yellow] and cannot be "
                          "selected")
        if current["needs_tiers"]:
            console.print("choose them with [bold]--tiers A|AB|ABC[/bold]")
            raise typer.Exit(1)
        for i, c in enumerate(current["companies"], 1):
            console.print(f"  {i:>2}. {c['tier']} {c['score']}  {c['domain']}")
        console.print(f"tiers {current['tiers']}: {len(current['companies'])} companies, {current['to_qualify']} to "
                      f"qualify, up to {current['max_hunter_searches']} Hunter searches"
                      + (" (selection already recorded)" if current["recorded"] else ""))
        if not apply:
            console.print("[dim]dry run: nothing was written or spent. Add --apply to continue the run.[/dim]")
            return
        try:
            stats = asyncio.run(advance_mod.run(
                conn, run_id, tiers.upper() if tiers else None, limit, attempt_id=uuid.uuid4().hex))
        except advance_mod.AdvanceError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        console.print(f"qualification: {stats.qualify}\ncontacts: {stats.contacts}\nOutreach: {stats.outreach}")
        if (stats.outreach or {}).get("status") == "incomplete":
            console.print(f"[yellow]The hand-off is not finished.[/yellow] [bold]csg complete-handoff {run_id}[/bold] "
                          "finishes it: nothing already done is repeated.")
    finally:
        conn.close()


def _handoff_name(conn, run_id: str, selected: list[str], tiers: list[str]) -> str:
    """The same "region, tiers, date" name the automatic hand-off gives (used only if the run has no campaign yet)."""
    stats = discover_mod.DiscoveryStats(run_id=run_id, auto_qualify_tiers="ABC" if "C" in tiers else None)
    discover_mod.describe_run(conn, run_id, stats)
    try:
        chosen = set(selected)
        stats.selected_tier_counts = dict(Counter(r.get("tier") for r in db.get_scores(conn, run_id)
                                                  if r["domain"] in chosen))
    except Exception:
        pass                       # the name then counts the companies instead of their tiers
    return discover_mod._campaign_name(run_id, stats, len(selected))


@app.command("complete-handoff")
def complete_handoff(
    run_id: str = typer.Argument(..., help="Research run_id that has a recorded selection"),
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
) -> None:
    """Make sure every company a run selected is in its Outreach hand-off campaign.

    The idempotent recovery for a hand-off that reached Outreach only partly (a slow or
    briefly-unreachable Research let some companies' detail fetches fail, so the campaign
    ended up with fewer cards than the run selected). It imports every selected company
    (selection + any refill + any Tier C additions) and adds a Manual Review card for any
    that has none in the campaign the run is already using (a manual "New campaign"
    included, resolved like the automatic hand-off -- the deterministic hand-off campaign
    only when the run has none), with bounded retries, then reports what is carded and what
    -- if anything -- is still missing. It never
    re-researches, re-scores, re-qualifies or searches contacts, never approves and never
    sends; a company already carded is left exactly as it is. Safe to run as many times as
    needed. Needs OUTREACH_API_BASE set and the run's selection on record."""
    cfg = _cfg(config)
    base = getattr(cfg, "outreach_api_base", None)
    if not base:
        console.print("[yellow]OUTREACH_API_BASE is not set[/yellow], so there is no Outreach to hand off to.")
        raise typer.Exit(1)
    conn = db.connect()
    try:
        try:
            advanced = handoff.advancement(conn, run_id, strict=True)
        except handoff.SelectionReadError as exc:
            console.print(f"[red]{exc}[/red]\nNothing was changed; try again once the database is reachable.")
            raise typer.Exit(1)
        if advanced is None:
            console.print(f"[red]run {run_id} has no recorded selection[/red], so nothing advances to Outreach. "
                          "Record one first with [bold]csg select-top[/bold].")
            raise typer.Exit(1)
        selected = sorted(advanced)
        if not selected:
            console.print(f"run {run_id} selected no companies; there is nothing to hand off.")
            return
        tiers = list(handoff.TIER_MODES["ABC"] if handoff.selected_tiers(advanced) == "ABC"
                     else handoff.ADVANCING_TIERS)
        if any(advanced.tiers_for(d) == "ABC" for d in selected):
            tiers = list(handoff.SELECTABLE_TIERS)
        campaign_name = _handoff_name(conn, run_id, selected, tiers)
    finally:
        conn.close()

    from .outreach_client import OutreachClient, OutreachClientError
    client = OutreachClient(base)
    try:
        result = discover_mod.run_handoff_import(
            client, run_id=run_id, selected=selected, tiers=tiers,
            campaign_name=campaign_name, attempt_id=uuid.uuid4().hex,
        )
    except OutreachClientError as exc:
        console.print(f"[red]Outreach could not be reached:[/red] {exc} "
                      f"({'try again' if exc.retryable else 'not retryable'})")
        raise typer.Exit(1)
    finally:
        client.close()

    status = result.get("status")
    carded, missing = result.get("carded") or [], result.get("missing") or []
    failed = result.get("fetch_failed") or []
    color = "green" if status == "complete" else "yellow"
    console.print(f"[{color}]{status}[/{color}]: {len(carded)}/{len(selected)} selected companies are in campaign "
                  f"{result.get('campaign_id')} ({result.get('imported')} imported this run).")
    if missing:
        console.print(f"  [yellow]still missing:[/yellow] {', '.join(missing)} — run this again to bring them in.")
    if failed:
        fnames = ", ".join(f.get("domain", f) if isinstance(f, dict) else f for f in failed)
        console.print(f"  [yellow]could not fetch from Research this pass:[/yellow] {fnames}")
    if result.get("awaiting_contact"):
        console.print(f"  [dim]awaiting a contact (held in Manual Review as 'Contact needed'): "
                      f"{', '.join(result['awaiting_contact'])}[/dim]")
    if status != "complete":
        raise typer.Exit(2)


@app.command("extend-tier-c")
def extend_tier_c(
    run_id: str = typer.Argument(..., help="Research run_id that already has a recorded selection"),
    apply: bool = typer.Option(False, "--apply", help="Record the addition. Without it nothing is written."),
    domains: Optional[str] = typer.Option(None, "--domains", help="Comma-separated subset (default: every eligible)"),
    no_process: bool = typer.Option(False, "--no-process", help="Only record the addition: do not qualify, look up "
                                    "contacts or refresh Outreach afterwards (`csg process-tier-c` does that later)."),
    max_searches: Optional[int] = typer.Option(None, "--max-searches", help="Hunter searches this command may spend "
                                               "(default: only what the account has left)"),
) -> None:
    """Add a run's Tier C companies to its recorded selection, so the run can hand them to Outreach.

    A dry run by default: it lists who would be added and who may not be, and writes nothing. With --apply it
    appends one run record (the original selection is never edited). Reads stored scores only: nothing is
    researched, rescored, qualified or searched, and no provider (Gemini, Hunter) is called. Tier D is never added.
    --domains narrows the addition, in the dry run and with --apply alike, so the dry run shows exactly what
    --apply would record; a company named there that is not eligible is an error, and nothing is recorded.
    Repeating a command is safe: it never records the same companies twice, and a failed attempt can simply be run again.

    With --apply the companies it just recorded then go through the same steps as Tier A/B (`csg process-tier-c`):
    the existing qualification, the existing Hunter contact search (never past the account's remaining credits) and a
    refresh of their Outreach cards. --no-process records only. The dry run says what that would spend.
    """
    from . import tier_c

    wanted: Optional[list[str]] = None
    if domains is not None:
        wanted = list(dict.fromkeys(d.strip().lower() for d in domains.split(",") if d.strip()))
        if not wanted:
            console.print("[red]--domains names no company. Name the ones to add, or leave --domains out to add "
                          "every eligible one.[/red]")
            raise typer.Exit(1)
    conn = db.connect()
    try:
        try:
            current = tier_c.plan(conn, run_id)
        except handoff.SelectionReadError as exc:
            console.print(f"[red]{exc}[/red]\nNothing was recorded; try again once the database is reachable.")
            raise typer.Exit(1)
        if not current["eligible"]:
            console.print(f"[red]{current['reason']}[/red]")
            raise typer.Exit(1)
        offered = {c["domain"] for c in current["candidates"]} | {c["domain"] for c in current["already_added"]}
        unknown = [d for d in (wanted or []) if d not in offered]
        if unknown:
            console.print(f"[red]Not eligible to be added right now: {', '.join(unknown)}. Nothing was recorded.[/red]")
            raise typer.Exit(1)
        chosen = [c for c in current["candidates"] if wanted is None or c["domain"] in wanted]
        for c in chosen:
            console.print(f"  [green]can add[/green]  C {c['score']:>5.1f}  {c['domain']}")
        for c in current["candidates"]:
            if c not in chosen:
                console.print(f"  [yellow]left out[/yellow]  C {c['score']:>5.1f}  {c['domain']}  (not in --domains)")
        for c in current["skipped"]:
            note = f": {c['note']}" if c.get("note") else ""
            console.print(f"  [yellow]not added[/yellow] C {c['score']:>5.1f}  {c['domain']}  ({c['reason']}{note})")
        for c in current["already_added"]:
            console.print(f"  [dim]already added[/dim] C {c['score']:>5.1f}  {c['domain']}")
        if not apply:
            console.print(f"[dim]dry run: {len(chosen)} would be added; nothing was written "
                          "(re-run with --apply to record it)[/dim]")
            if chosen and not no_process:
                console.print(f"[dim]--apply would then qualify them (up to {len(chosen)} Gemini calls) and search Hunter "
                              f"({len(chosen)} to {len(chosen) * 3} credits, none for a company that already holds a "
                              "suitable contact or was searched in full in the last 30 days), then refresh Outreach; "
                              "--no-process records only[/dim]")
            return
        try:
            result = tier_c.apply(conn, run_id, wanted)
        except (tier_c.TierCError, handoff.SelectionReadError) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        if result["added"]:
            console.print(f"[green]recorded[/green] {len(result['added'])} Tier C compan"
                          f"{'y' if len(result['added']) == 1 else 'ies'} for {run_id}: {', '.join(result['added'])}")
        elif result.get("already_recorded"):
            console.print(f"[green]already recorded[/green] for {run_id}: {', '.join(result['already_recorded'])} "
                          "(an identical addition exists; nothing was written)")
        else:
            console.print(f"nothing to add for {run_id}; nothing was written")
        if result["added"] and not no_process:
            _process_tier_c(conn, run_id, result["added"], max_searches=max_searches, sync=True)
    finally:
        conn.close()


def _print_tier_c_plan(run_id: str, current: dict) -> None:
    console.print(f"[bold]{run_id}[/bold]")
    for c in current["companies"]:
        parts = [f"qualify: {c['qualify']}", f"contacts: {c['contacts']}", f"now: {c['discovery']}"]
        note = c.get("note") or c.get("contacts_note") or c.get("qualify_note")
        console.print(f"  C {c['score']:>5.1f}  {c['domain']}  ({'; '.join(parts)}){f'  [{note}]' if note else ''}")
    hunter = current["hunter"]
    console.print(f"  [dim]would spend: {current['gemini_qualifications']} Gemini qualification(s); "
                  f"{hunter['searches_min']}-{hunter['searches_max']} Hunter search(es) for {hunter['companies']} "
                  f"compan{'y' if hunter['companies'] == 1 else 'ies'} "
                  f"(recorded this calendar month: {hunter['recorded_this_calendar_month']})[/dim]")


def _process_tier_c(conn, run_id: str, domains: Optional[list[str]], *, max_searches: Optional[int], sync: bool) -> None:
    """Qualify and look up contacts for a run's advanced Tier C companies, then refresh Outreach (see tier_c_process)."""
    from . import tier_c_process
    from .config import load_config as _load

    try:
        result = asyncio.run(tier_c_process.process(conn, run_id, domains=domains, max_searches=max_searches))
    except (tier_c_process.ProcessError, handoff.SelectionReadError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    q, c = result["qualify"], result["contacts"]
    console.print("  qualification: " + (
        f"[red]{q['error']}[/red]" if q.get("error") else q.get("skipped") or
        f"{q.get('qualified', 0)} qualified, {q.get('errors', 0)} failed"))
    console.print("  contacts: " + (
        f"[red]{c['error']}[/red]" if c.get("error") else c.get("skipped") or
        f"{c.get('found', 0)} looked up, {c.get('contacts_saved', 0)} contacts saved, "
        f"{c.get('hunter_searches', 0)} Hunter search(es) used (ceiling {c.get('hunter_ceiling')}, account had "
        f"{c.get('hunter_account_remaining_before')})"))
    for d, info in result["companies"].items():
        why = f"  - {info['reason']}" if info.get("reason") else ""
        console.print(f"    {d}: {info['discovery_status']}{' (qualified)' if info['qualified'] else ' (NOT qualified)'}{why}")
    if sync:
        out = tier_c_process.sync_outreach(conn, _load(), run_id, list(result["companies"]))
        if out.get("error"):
            console.print(f"  outreach: [red]{out['error']}[/red] ({out['stage']}; "
                          f"{'run it again' if out['retryable'] else 'not retryable'})")
        elif out.get("skipped"):
            console.print(f"  outreach: {out['skipped']}")
        else:
            console.print(f"  outreach: refreshed {out['imported']} prospect(s); new cards: "
                          f"{', '.join(out['added']) or 'none'}; already had a card: "
                          f"{', '.join(out['already_in_campaign']) or 'none'}; contact needed: "
                          f"{', '.join(out['awaiting_contact']) or 'none'}")


@app.command("process-tier-c")
def process_tier_c(
    run_id: Optional[str] = typer.Argument(None, help="Research run_id (or use --all-runs)"),
    all_runs: bool = typer.Option(False, "--all-runs", help="Every run that has a recorded selection"),
    apply: bool = typer.Option(False, "--apply", help="Spend: qualify, look up contacts, refresh Outreach. "
                                                     "Without it nothing is called or written."),
    domains: Optional[str] = typer.Option(None, "--domains", help="Comma-separated subset of the advanced Tier C companies"),
    max_searches: Optional[int] = typer.Option(None, "--max-searches", help="Hunter searches this command may spend "
                                               "(default: only what the account has left)"),
    no_outreach: bool = typer.Option(False, "--no-outreach", help="Do not ask Outreach to refresh its cards afterwards"),
) -> None:
    """Qualify and find contacts for a run's ADVANCED Tier C companies, as Tier A/B get, and update their Outreach cards.

    A dry run by default: it lists each advanced Tier C company, what it still needs, and what that would spend.
    With --apply it runs the existing qualification and the existing Hunter search for those that need them (a
    company already qualified, already holding a suitable contact, or searched in full in the last 30 days costs
    nothing), then asks Outreach to refresh them: a Manual Review card with no recipient is given the company's
    default contact, a card that exists keeps its stage, draft, approvals and recipients, a company with no card gets
    one. Nothing is approved or sent. Never rediscovers, re-researches or rescores; a Tier C company the run did not
    advance (or a person excluded) is never touched. Hunter is spent best score first and never past the account's
    remaining credits (or --max-searches); if Hunter's balance cannot be read nothing is spent. Safe to repeat.
    """
    from . import tier_c_process

    if bool(run_id) == all_runs:
        console.print("[red]Name one run, or use --all-runs.[/red]")
        raise typer.Exit(1)
    wanted: Optional[list[str]] = None
    if domains is not None:
        wanted = [d.strip().lower() for d in domains.split(",") if d.strip()]
        if not wanted or all_runs:
            console.print("[red]--domains needs at least one company and a single run.[/red]")
            raise typer.Exit(1)
    conn = db.connect()
    try:
        run_ids = [run_id] if run_id else [r["run_id"] for r in conn.select("runs", order="started_at.desc", limit=500)]
        any_work = False
        for rid in run_ids:
            try:
                current = tier_c_process.plan(conn, rid, wanted)
            except (tier_c_process.ProcessError, handoff.SelectionReadError) as exc:
                console.print(f"[red]{exc}[/red]")
                raise typer.Exit(1)
            if not current["eligible"] or not current["companies"]:
                if run_id:
                    console.print(f"[yellow]{rid}: {current['reason'] or 'no advanced Tier C company'}[/yellow]")
                continue
            _print_tier_c_plan(rid, current)
            todo = [c for c in current["companies"] if "todo" in (c["qualify"], c["contacts"])]
            any_work = any_work or bool(todo)
            if apply:
                _process_tier_c(conn, rid, [c["domain"] for c in current["companies"]] if wanted else None,
                                max_searches=max_searches, sync=not no_outreach)
        if not apply:
            console.print("[dim]dry run: nothing was called or written (re-run with --apply to spend)[/dim]"
                          if any_work else "[dim]nothing needs processing (--apply would only refresh Outreach)[/dim]")
    finally:
        conn.close()


@app.command("exclude-tier-c")
def exclude_tier_c(
    run_id: str = typer.Argument(..., help="Research run_id that already has a recorded selection"),
    domains: str = typer.Option(..., "--domains", help="Comma-separated Tier C companies to keep out"),
    reason: str = typer.Option(..., "--reason", help="Why (kept with the exclusion)"),
    apply: bool = typer.Option(False, "--apply", help="Record the exclusion. Without it nothing is written."),
) -> None:
    """Keep Tier C companies out of every later `extend-tier-c` for a run, for good.

    A dry run by default. With --apply it appends one run record naming the companies and the reason. After it,
    `extend-tier-c` never proposes them again: not with --apply alone, and not when they are named in --domains, so
    they cannot be added by accident. A company already added to the selection cannot be excluded. Nothing is
    researched, rescored or searched, and no provider is called. Repeating the command is safe.
    """
    from . import tier_c

    wanted = list(dict.fromkeys(d.strip().lower() for d in domains.split(",") if d.strip()))
    if not wanted:
        console.print("[red]--domains names no company.[/red]")
        raise typer.Exit(1)
    if not reason.strip():
        console.print("[red]--reason is empty: say why the company is excluded.[/red]")
        raise typer.Exit(1)
    conn = db.connect()
    try:
        try:
            current = tier_c.plan(conn, run_id)
        except handoff.SelectionReadError as exc:
            console.print(f"[red]{exc}[/red]\nNothing was recorded; try again once the database is reachable.")
            raise typer.Exit(1)
        if not current["eligible"]:
            console.print(f"[red]{current['reason']}[/red]")
            raise typer.Exit(1)
        candidates = {c["domain"]: c for c in current["candidates"]}
        already = {c["domain"] for c in current["skipped"] if c["reason"] == "excluded_by_person"}
        for d in wanted:
            if d in candidates:
                console.print(f"  [yellow]would exclude[/yellow]  C {candidates[d]['score']:>5.1f}  {d}  ({reason.strip()})")
            elif d in already:
                console.print(f"  [dim]already excluded[/dim] {d}")
        if not apply:
            console.print(f"[dim]dry run: {sum(d in candidates for d in wanted)} would be excluded; nothing was written "
                          "(re-run with --apply to record it)[/dim]")
            return
        try:
            result = tier_c.exclude(conn, run_id, wanted, reason)
        except (tier_c.TierCError, handoff.SelectionReadError) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        if result["excluded"]:
            console.print(f"[green]excluded[/green] {', '.join(result['excluded'])} from {run_id}: {reason.strip()}")
        else:
            console.print(f"[green]already excluded[/green] for {run_id}: {', '.join(result['already_excluded'])} "
                          "(nothing was written)")
    finally:
        conn.close()


@app.command("jobs-first-report")
def jobs_first_report(
    run_ids: list[str] = typer.Argument(..., help="One or more run ids made with RESEARCH_JOBS_FIRST_MONITOR on"),
    as_json: bool = typer.Option(False, "--json", help="Print the whole report, with one entry per company."),
) -> None:
    """Read-only: what checking for openings before the paid searches would have saved, and missed.

    Every company in these runs was researched in full. Costs are estimates at list price; the free
    monthly searches are not deducted. Changes nothing and calls no provider."""
    from . import jobs_first_monitor as monitor
    conn = db.connect()
    try:
        found = monitor.report(conn, run_ids, companies=as_json)
    finally:
        conn.close()
    if as_json:
        print(json.dumps(found, indent=2, default=str))
        return
    console.print(f"{found['checked']} of {found['scored']} scored companies checked before their searches; "
                  f"{found['qualified']} of them qualified (Tier A, B or C)")
    if found["not_checked"]:
        console.print("  not checked: " + ", ".join(f"{k} {n}" for k, n in found["not_checked"].items()))
    if not found["checked"]:
        console.print("[yellow]nothing to compare[/yellow]: were these runs made with RESEARCH_JOBS_FIRST_MONITOR on?")
        return
    paid = found["paid_after_check"]
    console.print(f"  paid after the check: ${paid['usd']:.2f}, {paid['queries']} searches"
                  + (f", {paid['unpriced']} request(s) with unknown cost" if paid["unpriced"] else ""))
    table = Table("Rule", "Held", "Would save", "Qualified kept", "Qualified missed", "Tier changes", "Pass mark")
    for rule, r in found["rules"].items():
        share = f" ({r['saving_percent']}%)" if r["saving_percent"] is not None else ""
        table.add_row(rule, str(r["would_hold"]), f"${r['saving']['usd']:.2f}{share}", str(r["qualified_kept"]),
                      str(len(r["missed_qualified"])),
                      ", ".join(f"{k}: {n}" for k, n in r["tier_changes"].items()) or "none",
                      "[green]met[/green]" if r["within_pass_mark"] else "[red]not met[/red]")
    console.print(table)
    for rule, r in found["rules"].items():
        for item in r["missed_qualified"]:
            console.print(f"  [red]{rule}[/red] would have held {item['domain']} (Tier {item['tier']}, {item['score']}): {item['why']}")
    unreadable = found["unreadable"]
    console.print(f"Unreadable sources: {unreadable['count']}  "
                  + ", ".join(f"{k} {n}" for k, n in unreadable["by_reason"].items()))
    later = found["openings_found_only_later"]
    console.print(f"Openings confirmed only after the searches: {len(later)}"
                  + (f"  ({', '.join(i['domain'] for i in later)})" if later else ""))


@app.command("dedupe-report")
def dedupe_report() -> None:
    """Read-only: list stored companies that look like the same company
    (same normalized domain or name). Changes nothing."""
    from .dedupe import find_duplicate_groups
    conn = db.connect()
    try:
        groups = find_duplicate_groups(conn.select("companies", select="domain,name"))
    finally:
        conn.close()
    if not groups:
        console.print("[green]no duplicate companies found[/green]")
        return
    for g in groups:
        console.print(f"[yellow]{g['kind']}[/yellow] {g['key']}: {', '.join(g['domains'])}")
    console.print(f"{len(groups)} possible duplicate group(s). Nothing was modified.")


@app.command("export")
def export_cmd(
    run_id: Optional[str] = typer.Option(None, "--run", "-r"),
    tier: Optional[str] = typer.Option(None, "--tier", "-t"),
) -> None:
    """Re-export a run to CSV + JSONL."""
    conn = db.connect()
    rid = run_id or db.latest_run_id(conn)
    tiers = list(tier.upper()) if tier else None
    console.print(f"[green]{export.to_csv(conn, rid, tiers=tiers)}[/green]")
    console.print(f"[green]{export.to_jsonl(conn, rid, tiers=tiers)}[/green]")
    conn.close()


@app.command()
def qualify(
    run_id: Optional[str] = typer.Option(None, "--run", "-r", help="Defaults to latest run"),
    tier: Optional[str] = typer.Option(None, "--tier", "-t", help="Tiers to qualify, e.g. A or ABC (default: the run's own)"),
    limit_reqs: int = typer.Option(8, "--limit-reqs", help="Open reqs sent to the model per company"),
    force: bool = typer.Option(False, "--force", help="Re-qualify domains already qualified for this run"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the cost confirmation prompt"),
) -> None:
    """Step 4: LLM pass over scored prospects -- adds pain_summary + recommended_angle.

    Uses Gemini 3.8 Flash (GEMINI_API_KEY). Costs real tokens/quota, so this
    asks for confirmation first (skip with --yes).
    Already-qualified domains are skipped unless --force is passed. Re-export
    afterward with `csg export` to include qualification fields in the JSONL
    handoff.
    """
    conn = db.connect()
    rid = run_id or db.latest_run_id(conn)
    if not rid:
        console.print("[yellow]no runs yet[/yellow]")
        raise typer.Exit(1)

    tiers = list(tier.upper()) if tier else handoff.manual_tiers(conn, rid)
    pending = qualify_mod.pending_rows(conn, rid, tiers, force=force)
    if not pending:
        console.print(f"[yellow]nothing to qualify[/yellow] for run {rid} tiers={''.join(tiers)} "
                       "(already qualified -- use --force to re-qualify)")
        conn.close()
        raise typer.Exit(0)

    try:
        provider = qualify_mod.backend_name()
    except qualify_mod.QualificationError as exc:
        console.print(f"[red]{exc}[/red]")
        conn.close()
        raise typer.Exit(1)

    console.print(f"[bold]qualifying run {rid}[/bold]  tiers={''.join(tiers)}  "
                  f"provider={provider}  companies={len(pending)}")
    if not yes:
        proceed = typer.confirm(
            f"This will make {len(pending)} LLM call(s) against {provider} "
            f"(costs real tokens/quota). Continue?", default=False,
        )
        if not proceed:
            console.print("[yellow]aborted[/yellow]")
            conn.close()
            raise typer.Exit(0)

    with console.status("[cyan]working...") as status:
        def progress(done: int, total: int, domain: str) -> None:
            status.update(f"[cyan]{done}/{total}[/cyan]  {domain}")

        try:
            stats = asyncio.run(qualify_mod.qualify_run(
                conn, rid, tiers=tiers, limit_reqs=limit_reqs, force=force, on_progress=progress,
            ))
        except qualify_mod.QualificationError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)

    console.print(f"[green]qualified[/green] {stats['qualified']}   "
                  f"[yellow]errors[/yellow] {stats['errors']}")
    if stats["errors"]:
        console.print("\n[dim]failures:[/dim]")
        for domain, detail in stats["error_details"].items():
            console.print(f"  [red]{domain}[/red]: {detail}")
        console.print("[dim]re-running `csg qualify` will retry these -- it overwrites "
                      "existing qualification rows, so it's safe to run again.[/dim]")
    if stats["qualified"]:
        console.print(f"\nRe-export to include LLM fields: [bold]csg export --run {rid}[/bold]")
    conn.close()


@app.command()
def contacts(
    run_id: Optional[str] = typer.Option(None, "--run", "-r", help="Defaults to latest run"),
    tier: Optional[str] = typer.Option(None, "--tier", "-t", help="Tiers to look up, e.g. A or ABC (default: the run's own)"),
    limit_per_domain: int = typer.Option(5, "--limit", help="Contacts requested per company"),
    force: bool = typer.Option(False, "--force", help="Re-look-up domains already searched"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the quota confirmation prompt"),
) -> None:
    """Contact discovery via Hunter.io -- HR/recruiting contacts for scored prospects.

    Hunter's free tier is a hard 25 domain searches PER MONTH (one call per
    company, regardless of how many contacts it returns), so this asks for
    confirmation before spending any (skip with --yes) and stops immediately
    on the first quota error rather than burning the rest of the batch.
    Domains already looked up are skipped unless --force is passed.
    """
    conn = db.connect()
    rid = run_id or db.latest_run_id(conn)
    if not rid:
        console.print("[yellow]no runs yet[/yellow]")
        raise typer.Exit(1)

    tiers = list(tier.upper()) if tier else handoff.manual_tiers(conn, rid)
    rows = [r for r in db.get_scores(conn, rid) if r["tier"] in tiers]
    outside = db.outside_marks(conn, rid, [r["domain"] for r in rows])
    for d, why in outside.items():
        console.print(f"[dim]not searched: {d} is {why}[/dim]")
    domains = [r["domain"] for r in rows if r["domain"] not in outside]
    pending = domains if force else [d for d in domains if not db.has_acceptable_contact(conn, d)]

    if not pending:
        console.print(f"[yellow]nothing to look up[/yellow] for run {rid} tiers={''.join(tiers)} "
                       "(already searched -- use --force to re-search)")
        conn.close()
        raise typer.Exit(0)

    console.print(f"[bold]contact discovery for run {rid}[/bold]  tiers={''.join(tiers)}  "
                  f"provider=hunter.io  companies={len(pending)}")
    if not yes:
        proceed = typer.confirm(
            f"This will use {len(pending)} of your Hunter.io searches "
            f"(free tier: 25/MONTH total). Continue?", default=False,
        )
        if not proceed:
            console.print("[yellow]aborted[/yellow]")
            conn.close()
            raise typer.Exit(0)

    with console.status("[cyan]working...") as status:
        def progress(done: int, total: int, domain: str) -> None:
            status.update(f"[cyan]{done}/{total}[/cyan]  {domain}")

        try:
            stats = asyncio.run(contacts_mod.discover_run(
                conn, pending, limit_per_domain=limit_per_domain, force=force, on_progress=progress,
            ))
        except contacts_mod.ContactDiscoveryError as exc:
            console.print(f"[red]{exc}[/red]")
            conn.close()
            raise typer.Exit(1)

    console.print(f"[green]found[/green] {stats['found']} companies   "
                  f"[green]{stats['contacts_saved']}[/green] contacts saved   "
                  f"[yellow]errors[/yellow] {stats['errors']}")
    if stats["errors"]:
        console.print("\n[dim]failures (stopped after first quota/rate error):[/dim]")
        for domain, detail in stats["error_details"].items():
            console.print(f"  [red]{domain}[/red]: {detail}")
    conn.close()


@app.command("re-research")
def re_research_cmd(
    limit: Optional[int] = typer.Option(None, "--limit", "-n", help="Maximum companies to plan."),
    max_calls: int = typer.Option(re_research_mod.DEFAULT_MAX_CALLS, "--max-calls",
                                  help="Total Gemini call budget for the plan."),
    min_age_hours: float = typer.Option(re_research_mod.DEFAULT_MIN_AGE_HOURS, "--min-age-hours",
                                        help="Skip companies researched more recently than this."),
    force: bool = typer.Option(False, "--force", help="Plan companies even if recently researched."),
    execute: bool = typer.Option(False, "--execute",
                                 help="Actually run the plan (default is a read-only dry run)."),
    rescore: bool = typer.Option(False, "--rescore",
                                 help="After each successful re-research, rescore the company under "
                                      "a new synthetic run_id (never overwrites the original score). "
                                      "Never qualifies -- run `csg qualify --run <id>` separately."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt when executing."),
    as_json: bool = typer.Option(False, "--json", help="Print the plan/result as JSON."),
    config: Optional[Path] = typer.Option(None, "--config", help="ICP config path (for --rescore)."),
) -> None:
    """Plan (and optionally run) targeted re-research for stale or incomplete companies.

    Dry run by default: it reads stored research state only and prints what it
    would do. No provider call is made unless --execute is passed and the plan
    is confirmed.
    """
    conn = db.connect()
    cfg = _cfg(config) if rescore else None
    try:
        companies = db.all_companies(conn)
        built = re_research_mod.plan(
            companies, limit=limit, max_calls=max_calls,
            min_age_hours=min_age_hours, force=force,
        )
        if as_json:
            # Exactly one JSON document on stdout, so scripts can pipe it
            # straight into a JSON parser; the human banner is text-mode only.
            typer.echo(json.dumps(built.as_dict()))
        else:
            console.print(
                f"[bold]re-research plan[/bold]  eligible={len(built.candidates)}  "
                f"estimated_calls={built.estimated_calls}  budget={built.max_calls}"
            )
            for candidate in built.candidates:
                reasons = "; ".join(
                    re_research_mod.REASON_LABELS.get(reason, reason)
                    for reason in candidate.reasons
                )
                console.print(
                    f"  [cyan]{candidate.domain}[/cyan]  {candidate.estimated_calls} call(s)  {reasons}"
                )
            if built.skipped:
                console.print(f"  [dim]{len(built.skipped)} skipped (use --json for details)[/dim]")

        if not execute:
            if not as_json:
                console.print(
                    "[dim]dry run: no provider calls made. Pass --execute to run the plan.[/dim]"
                )
            return

        def confirm(text: str) -> bool:
            if yes:
                return True
            return typer.confirm(text + chr(10) + "Proceed?", default=False)

        def enrich(company):
            failure = asyncio.run(research_mod.enrich_company_firmographics(company))
            asyncio.run(page_confirmation.confirm_once(
                company, postings=db.get_validated_postings(conn, company.domain)))
            return failure

        def run_rescore(company):
            return asyncio.run(rescore_mod.rescore_domain(conn, cfg, company.domain))

        report = re_research_mod.execute(
            built, execute=True, confirm=confirm,
            load=lambda domain: db.get_company(conn, domain),
            save=lambda company: db.upsert_company(conn, company),
            enrich=enrich,
            rescore=run_rescore if rescore else None,
            snapshot=lambda company, reason: snapshots.capture_stored(conn, company, reason=reason),
        )
        if as_json:
            typer.echo(json.dumps(report))
        elif not report.get("executed"):
            console.print(f"[yellow]not executed[/yellow]: {report.get('stopped')}")
        else:
            totals = report.get("totals", {})
            console.print(
                f"[green]enriched[/green] {totals.get('enriched', 0)}  "
                f"[yellow]failed[/yellow] {totals.get('failed', 0)}  "
                f"calls {totals.get('calls', 0)}"
            )
            if rescore:
                console.print(f"[green]rescored[/green] {totals.get('rescored', 0)}  "
                              f"[dim]skipped[/dim] {totals.get('rescore_skipped', 0)}")
            for result in report["results"]:
                detail = f" ({result['failure_reason']})" if result.get("failure_reason") else ""
                console.print(f"  {result['domain']}: {result['outcome']}{detail}")
                rr = result.get("rescore")
                if rr:
                    rid_part = f" run_id={rr['run_id']}" if rr.get("run_id") else ""
                    console.print(f"    rescore: {rr['outcome']}{rid_part}")
    finally:
        conn.close()


@app.command()
def rescore(
    domain: str,
    run_id: Optional[str] = typer.Option(
        None, "--run", "-r",
        help="Reuse this rescore run_id (e.g. to retry qualification) instead of minting a new one.",
    ),
    qualify: bool = typer.Option(
        False, "--qualify",
        help="Also qualify this company under the rescore run_id (tier A/B, Gemini call, costs quota).",
    ),
    config: Optional[Path] = typer.Option(None, "--config"),
    research_run: Optional[str] = typer.Option(
        None, "--research-run", help="Research run to take postings from (default: the newest)."),
    as_json: bool = typer.Option(False, "--json", help="Print the result as JSON."),
) -> None:
    """Rescore one already-researched company under a new synthetic run_id.

    Writes a NEW `scores` row -- the company's original score (from its
    discovery run) is left untouched, so history is preserved. No `runs` row
    is created, so this never appears in `csg report`/the Dashboard run list,
    and it can't be resumed. Pass --run to reuse an existing rescore id, e.g.
    retrying --qualify after it failed the first time without re-scoring.
    Skips (does not error) if the domain was never scored before.
    """
    conn = db.connect()
    cfg = _cfg(config)
    try:
        result = asyncio.run(rescore_mod.rescore_domain(
            conn, cfg, domain, run_id=run_id, qualify=qualify, research_run_id=research_run,
        ))
    finally:
        conn.close()

    if as_json:
        typer.echo(json.dumps(result))
        return

    outcome = result["outcome"]
    if outcome == "never_scored":
        console.print(f"[yellow]{domain} has never been scored -- nothing to rescore[/yellow]")
        raise typer.Exit(0)
    if outcome == "missing_company":
        console.print(f"[red]{domain} not found[/red]")
        raise typer.Exit(1)
    if outcome in ("score_failed", "lineage_unavailable", "invalid_run_id", "unknown_research_run",
                   "postings_need_rescan", "postings_unassociated"):
        console.print(f"[red]rescoring failed[/red]: {result.get('error')}")
        raise typer.Exit(1)

    console.print(
        f"[green]{'kept' if result.get('reused') else 'rescored'}[/green] {domain}  run_id={result['run_id']}  "
        f"score={result['score']}  tier={result['tier']}"
        + ("  [yellow]research_incomplete[/yellow]" if result.get("research_incomplete") else "")
    )
    if qualify:
        qr = result.get("qualification", {})
        console.print(f"  qualification: {qr.get('outcome')}"
                      + (f" ({qr['reason']})" if qr.get("reason") else ""))


if __name__ == "__main__":
    app()
