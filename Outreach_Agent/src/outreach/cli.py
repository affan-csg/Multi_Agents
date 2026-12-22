"""CLI for the Outreach Agent.

`import-prospects` pulls qualified companies from the Research Agent's API
into Outreach's local cache. `campaign create` selects the configured top-N
of those into a new campaign. `campaign send` drafts + sends email for every
pending item in a campaign. `pipeline` (Overview table) reads what's already
been sent -- no API calls.

The Outreach Agent's own job stops at Sent. Everything after that belongs to
the Conversation Agent (`conversation` commands below, see
src/outreach/conversation/), which is off by default per campaign -- until it
is switched on, waiting/replied/booked/not_interested are set by hand via
`item set-stage` or the Dashboard board, exactly as before.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import db, ingest, pipeline
from .config import load_config

app = typer.Typer(add_completion=False, help="CSG Outreach Agent")
campaign_app = typer.Typer(add_completion=False, help="Manage outreach campaigns")
item_app = typer.Typer(add_completion=False, help="Manage individual outreach items")
conversation_app = typer.Typer(add_completion=False, help="Conversation Agent (replies, follow-ups)")
calendly_app = typer.Typer(add_completion=False, help="Calendly integration (real API sync + webhook)")
app.add_typer(campaign_app, name="campaign")
app.add_typer(item_app, name="item")
app.add_typer(conversation_app, name="conversation")
app.add_typer(calendly_app, name="calendly")
automation_app = typer.Typer(add_completion=False, help="Automatic inbox/Calendly polling and follow-ups")
app.add_typer(automation_app, name="automation")
learning_app = typer.Typer(add_completion=False, help="Human-feedback learning (email lifecycle, examples)")
app.add_typer(learning_app, name="learning")

console = Console()


def _cfg(path: Optional[Path]):
    try:
        return load_config(path)
    except Exception as exc:
        console.print(f"[red]config error:[/red] {exc}")
        raise typer.Exit(1)


@app.command("import-prospects")
def import_prospects_cmd(
    run_id: str = typer.Argument(..., help="Research Agent run_id (or 'all')"),
    tiers: Optional[str] = typer.Option(None, "--tiers", help="Comma-separated tiers to import (default: A,B,C)"),
    min_score: Optional[float] = typer.Option(None, "--min-score"),
    limit: Optional[int] = typer.Option(None, "--limit", "-n"),
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
) -> None:
    """Pull qualified prospects from the Research Agent's API into the local cache."""
    cfg = _cfg(config)
    conn = db.connect()
    try:
        imported, excluded, blocked, fetch_failed = ingest.import_prospects_detailed(
            conn, cfg, run_id,
            tiers=[t.strip().upper() for t in tiers.split(",")] if tiers else None,
            min_score=min_score, limit=limit,
        )
        console.print(f"[green]imported[/green] {len(imported)} prospect(s) from run {run_id}")
        for p in imported:
            console.print(f"  {p.tier or '?':<2} {p.score or 0:>5.1f}  {p.research_domain:<30} {p.contact_email or '(contact needed)'}")
        if blocked:
            console.print(f"[yellow]{len(blocked)} tier-matching compan{'y' if len(blocked) == 1 else 'ies'} "
                          "outside the run's recorded Top-N selection were not imported[/yellow]")
        for f in fetch_failed:
            console.print(f"[red]fetch failed[/red] {f['name']} ({f['domain']}, Tier {f['tier']}) "
                          f"-- could not read from Research{' (retryable)' if f.get('retryable') else ''}; "
                          "not imported, re-run the import to bring it in")
        for e in excluded:
            console.print(f"[yellow]not ready[/yellow] {e['name']} ({e['domain']}, Tier {e['tier']}) "
                          "-- Research did not hand it over; not added to prospects")
    finally:
        conn.close()


@campaign_app.command("create")
def campaign_create(
    name: Optional[str] = typer.Option(None, "--name"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="Restrict to prospects imported from this run"),
    limit: Optional[int] = typer.Option(None, "--limit", "-n"),
    tiers: Optional[str] = typer.Option(None, "--tiers"),
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
) -> None:
    """Select the configured top-N cached prospects into a new campaign."""
    cfg = _cfg(config)
    conn = db.connect()
    try:
        campaign, excluded = ingest.create_campaign_from_prospects(
            conn, cfg, name=name, research_run_id=run_id, limit=limit,
            tiers=[t.strip().upper() for t in tiers.split(",")] if tiers else None,
        )
        items = db.list_items(conn, campaign_id=campaign.campaign_id)
        console.print(f"[green]created campaign[/green] {campaign.campaign_id}  \"{campaign.name}\"  "
                      f"({len(items)} prospect(s) selected)")
        for e in excluded:
            console.print(f"[yellow]not added[/yellow] {e['name']} ({e['domain']}, Tier {e['tier']}) -- not added to campaign")
    finally:
        conn.close()


@campaign_app.command("add-prospects")
def campaign_add_prospects(
    campaign_id: str = typer.Argument(..., help="The existing campaign the companies should belong to"),
    domain: list[str] = typer.Option(None, "--domain", "-d", help="A cached company (repeat for several)"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="Every cached prospect imported from this run"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Only show what would be added; write and draft nothing"),
    confirm_engaged: bool = typer.Option(False, "--confirm-engaged", help="Also add companies another campaign already contacted"),
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
) -> None:
    """Put cached prospects into an existing campaign as Manual Review cards (nothing is approved or sent).

    A company that already has a card in the campaign is left exactly as it is, so this is safe to repeat."""
    cfg = _cfg(config)
    conn = db.connect()
    try:
        try:
            if dry_run:
                plan = ingest.plan_add_to_campaign(conn, cfg, campaign_id, domains=list(domain) if domain else None,
                                                   run_id=run_id)
                held = [] if confirm_engaged else [p for p in plan.addable if plan.engaged_elsewhere(p.research_domain)]
                report = {"added": [{"domain": p.research_domain, "name": p.name or p.research_domain,
                                     "other_campaigns": plan.elsewhere.get(p.research_domain, [])}
                                    for p in plan.addable if p not in held],
                          "engaged_elsewhere": [{"domain": p.research_domain, "name": p.name or p.research_domain,
                                                 "other_campaigns": plan.elsewhere[p.research_domain]} for p in held],
                          "already_in_campaign": plan.already_in_campaign,
                          "not_eligible": plan.not_eligible, "not_imported": plan.not_imported}
            else:
                report = ingest.add_prospects_to_campaign(conn, cfg, campaign_id, domains=list(domain) if domain else None,
                                                          run_id=run_id, confirm_engaged=confirm_engaged)
        except ingest.AddProspectsError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        verb = "would add" if dry_run else "added"
        console.print(f"[green]{verb}[/green] {len(report['added'])} to campaign {campaign_id}")
        for r in report["added"]:
            also = ", ".join(f"{o['campaign_name']} ({o['stage']})" for o in r.get("other_campaigns") or [])
            console.print(f"  {r['domain']:<32} {r['name']}" + (f"   also in: {also}" if also else ""))
        for key, label in (("already_in_campaign", "already has a card here"),
                           ("engaged_elsewhere", "held back: another campaign already contacted it (--confirm-engaged)"),
                           ("not_eligible", "not eligible"), ("not_imported", "not in the prospect cache")):
            for r in report[key]:
                note = r.get("message") or r.get("stage") or ", ".join(
                    f"{o['campaign_name']} ({o['stage']})" for o in r.get("other_campaigns") or []) or ""
                console.print(f"[yellow]{label}[/yellow] {r['domain']:<32} {note}")
    finally:
        conn.close()


@campaign_app.command("send")
def campaign_send(
    campaign_id: str = typer.Argument(...),
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Draft + send email for every pending item in a campaign."""
    cfg = _cfg(config)
    conn = db.connect()
    try:
        pending = [i for i in db.list_items(conn, campaign_id=campaign_id) if i.stage == "pending"]
        if not pending:
            console.print("[yellow]nothing pending to send[/yellow]")
            return
        if cfg.dry_run:
            console.print("[dim]dry_run is enabled in outreach.yaml -- no real email will be sent[/dim]")
        if not yes and not typer.confirm(f"Send {len(pending)} email(s) for campaign {campaign_id}?"):
            raise typer.Abort()

        with console.status("[cyan]sending...") as status:
            def progress(done: int, total: int, domain: str) -> None:
                status.update(f"[cyan]sending[/cyan] {done}/{total}  {domain}")

            stats = pipeline.send_campaign(conn, cfg, campaign_id, on_progress=progress)

        console.print(f"[green]sent[/green] {stats.sent}   [red]failed[/red] {stats.failed}   "
                      f"[yellow]skipped[/yellow] {stats.skipped}")
        for domain, err in stats.errors.items():
            console.print(f"  [red]{domain}[/red]: {err}")
    finally:
        conn.close()


@campaign_app.command("list")
def campaign_list() -> None:
    conn = db.connect()
    try:
        campaigns = db.list_campaigns(conn)
        t = Table()
        for col in ("campaign_id", "name", "channel", "created_at"):
            t.add_column(col)
        for c in campaigns:
            t.add_row(c.campaign_id, c.name or "", c.channel, str(c.created_at or ""))
        console.print(t)
    finally:
        conn.close()


@campaign_app.command("delete")
def campaign_delete(
    campaign_id: str = typer.Argument(...),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Delete a campaign and its outreach items/events. Cached prospects are untouched."""
    conn = db.connect()
    try:
        campaign = db.get_campaign(conn, campaign_id)
        if not campaign:
            console.print(f"[red]{campaign_id} not found[/red]")
            raise typer.Exit(1)
        if not yes and not typer.confirm(f"Delete campaign \"{campaign.name or campaign_id}\" and all its items?"):
            raise typer.Abort()
        db.delete_campaign(conn, campaign_id)
        console.print(f"[green]deleted[/green] {campaign_id}")
    finally:
        conn.close()


@campaign_app.command("pipeline")
def campaign_pipeline(campaign_id: str = typer.Argument(...)) -> None:
    """The 5-stage pipeline board for one campaign, as a table."""
    conn = db.connect()
    try:
        items = db.list_items(conn, campaign_id=campaign_id)
        t = Table(title=f"Pipeline -- {campaign_id}")
        for col in ("stage", "domain", "to_email", "sent_at"):
            t.add_column(col)
        for i in sorted(items, key=lambda i: i.stage):
            t.add_row(i.stage, i.research_domain, i.to_email or "", str(i.sent_at or ""))
        console.print(t)
    finally:
        conn.close()


@item_app.command("set-stage")
def item_set_stage(
    item_id: str = typer.Argument(...),
    stage: str = typer.Argument(..., help="waiting|replied|booked|not_interested|bounced (pending/sent/failed are agent-owned)"),
) -> None:
    """Manually advance (or re-open) an item past 'sent', as a person.

    Always available, whether or not the Conversation Agent is switched on
    for the campaign -- a person's move always overrides the agent's."""
    if stage not in ("waiting", "replied", "booked", "not_interested", "bounced"):
        console.print("[red]only waiting/replied/booked/not_interested/bounced can be set manually here[/red]")
        raise typer.Exit(1)
    conn = db.connect()
    try:
        db.set_stage(conn, item_id, stage, actor="user")
        console.print(f"[green]{item_id}[/green] -> {stage}")
    finally:
        conn.close()


# ----------------------------------------------------------------------------
# Conversation Agent -- see src/outreach/conversation/
# ----------------------------------------------------------------------------

@conversation_app.command("status")
def conversation_status(campaign_id: str = typer.Argument(...)) -> None:
    """Show whether the Conversation Agent is on for a campaign, and how it
    is configured."""
    from .conversation.settings import get_settings

    conn = db.connect()
    try:
        s = get_settings(conn, campaign_id)
        t = Table(title=f"Conversation Agent -- {campaign_id}")
        t.add_column("setting")
        t.add_column("value")
        t.add_row("enabled", "[green]ON[/green]" if s.enabled else "[dim]OFF[/dim]")
        t.add_row("auto_reply", "[yellow]ON[/yellow]" if s.auto_reply else "[dim]OFF (drafts only)[/dim]")
        t.add_row("followup_after_days", str(s.followup_after_days))
        t.add_row("max_followups", str(s.max_followups))
        console.print(t)
        if s.enabled and not s.auto_reply:
            console.print("[dim]Replies are drafted for approval, never sent automatically.[/dim]")
    finally:
        conn.close()


@conversation_app.command("enable")
def conversation_enable(
    campaign_id: str = typer.Argument(...),
    auto_reply: bool = typer.Option(
        False, "--auto-reply",
        help="Also let the agent SEND replies itself. Off by default: it drafts them for approval.",
    ),
) -> None:
    """Switch the Conversation Agent on for a campaign.

    On its own this never sends anything -- the agent detects replies,
    classifies them, moves cards and writes drafts. Pass --auto-reply to also
    let it send those drafts unattended."""
    from .conversation.settings import set_settings

    conn = db.connect()
    try:
        s = set_settings(conn, campaign_id, enabled=True, auto_reply=auto_reply)
        console.print(f"[green]conversation agent ON[/green] for {campaign_id}")
        if s.auto_reply:
            console.print("[yellow]auto_reply is ON -- replies will be sent without review.[/yellow]")
        else:
            console.print("[dim]auto_reply is OFF -- replies are drafted for your approval.[/dim]")
    finally:
        conn.close()


@conversation_app.command("disable")
def conversation_disable(campaign_id: str = typer.Argument(...)) -> None:
    """Switch the Conversation Agent off for a campaign.

    Stops all automated processing immediately. Nothing is deleted or reset:
    every message, stage and counter stays exactly as it is, and cards can be
    moved by hand from here on. Re-enabling resumes without replaying
    anything."""
    from .conversation.settings import set_settings

    conn = db.connect()
    try:
        set_settings(conn, campaign_id, enabled=False)
        console.print(f"[dim]conversation agent OFF[/dim] for {campaign_id}")
        console.print("[dim]Existing data untouched; move cards manually with `item set-stage`.[/dim]")
    finally:
        conn.close()


@conversation_app.command("tick")
def conversation_tick(
    campaign_id: Optional[str] = typer.Argument(
        None, help="Campaign to check. Omit to tick every enabled campaign.",
    ),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """Run one conversation cycle now: fetch replies, classify them, advance
    cards, and handle follow-ups.

    A no-op for any campaign with the agent switched off."""
    from .conversation import engine

    cfg = _cfg(config)
    conn = db.connect()
    try:
        results = (
            [engine.tick(conn, cfg, campaign_id)] if campaign_id
            else engine.tick_all(conn, cfg)
        )
        if not results:
            console.print("[dim]no campaigns have the conversation agent enabled[/dim]")
            return

        for r in results:
            console.print(f"\n[bold]{r.campaign_id}[/bold]")
            if not r.enabled:
                console.print(f"  [dim]{r.message}[/dim]")
                continue
            if r.message:
                console.print(f"  [yellow]{r.message}[/yellow]")
            console.print(
                f"  fetched={r.fetched} matched={r.matched} new={r.new_inbound} "
                f"duplicates={r.duplicates} unmatched={r.unmatched}"
            )
            console.print(
                f"  advanced={r.advanced} to_waiting={r.moved_to_waiting} "
                f"replies_sent={r.replies_sent} replies_drafted={r.replies_drafted} "
                f"followups_sent={r.followups_sent} followups_drafted={r.followups_drafted}"
            )
            if r.classified:
                console.print(f"  classified: {r.classified}")
            for domain, err in r.errors.items():
                console.print(f"  [red]{domain}[/red]: {err}")
    finally:
        conn.close()


@calendly_app.command("register-webhook")
def calendly_register_webhook(
    callback_url: str = typer.Argument(..., help="Public HTTPS URL Calendly should POST to, e.g. https://your-host/calendly/webhook"),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """One-time setup: create a Calendly webhook subscription for
    invitee.created/invitee.canceled pointed at this app's /calendly/webhook.

    Prints the signing_key Calendly returns -- SAVE IT as
    CALENDLY_WEBHOOK_SIGNING_KEY in .env immediately, Calendly never shows it
    again. Requires CALENDLY_API_TOKEN with the webhooks:write scope."""
    from .calendly.client import CalendlyClient, CalendlyClientError

    cfg = _cfg(config)
    client = CalendlyClient(cfg)
    if not client.configured:
        console.print("[red]CALENDLY_API_TOKEN is not set -- see .env.example[/red]")
        raise typer.Exit(1)
    try:
        sub = client.create_webhook_subscription(
            callback_url, events=["invitee.created", "invitee.canceled"],
        )
        console.print(f"[green]webhook subscription created:[/green] {sub['uri']}")
        console.print(f"[bold yellow]signing_key (save this NOW, shown once):[/bold yellow] {sub['signing_key']}")
        console.print("Set CALENDLY_WEBHOOK_SIGNING_KEY to this value in .env.")
    except CalendlyClientError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    finally:
        client.close()


@calendly_app.command("sync")
def calendly_sync_cmd(
    lookback_days: int = typer.Option(90, "--lookback-days"),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """Backfill-pull scheduled events from Calendly's API and match them to
    pipeline items -- for bookings made before a webhook subscription
    existed, or made while the app was down."""
    from .calendly import sync as calendly_sync

    cfg = _cfg(config)
    conn = db.connect()
    try:
        result = calendly_sync.run_sync(conn, cfg, lookback_days=lookback_days)
        console.print(
            f"fetched={result.fetched} created={result.created} updated={result.updated} "
            f"matched={result.matched} unmatched={result.unmatched}"
        )
        console.print(
            f"advanced_to_booked={result.advanced_to_booked} "
            f"reverted_from_booked={result.reverted_from_booked}"
        )
        for err in result.errors:
            console.print(f"[red]{err}[/red]")
    finally:
        conn.close()


@automation_app.command("run-once")
def automation_run_once(config: Optional[Path] = typer.Option(None, "--config")) -> None:
    """Run one polling cycle now (Calendly sync, inbox read, conversation
    ticks incl. follow-ups). Same lease as the scheduler, so it is safe to
    call from an external cron or alongside a running server."""
    from .automation import runner

    cfg = _cfg(config)
    conn = db.connect()
    try:
        r = runner.run_cycle(conn, cfg)
        color = {"ok": "green", "partial": "yellow", "skipped_locked": "dim"}.get(r.status, "red")
        console.print(f"[{color}]{r.status}[/{color}]")
        if r.calendly:
            console.print(f"  calendly: {r.calendly}")
        if r.inbox:
            console.print(f"  inbox: {r.inbox}")
        for c in r.campaigns:
            console.print(
                f"  {c['campaign_id']}: waiting={c['moved_to_waiting']} "
                f"followups_sent={c['followups_sent']} drafted={c['followups_drafted']} "
                f"no_response={c['moved_to_no_response']} {c.get('message') or ''}"
            )
        for err in r.errors:
            console.print(f"  [red]{err}[/red]")
    finally:
        conn.close()


@automation_app.command("status")
def automation_status_cmd() -> None:
    """Show the last/next sync times, interval and last error."""
    from .automation import routes

    conn = db.connect()
    try:
        for key, value in routes.status_payload(conn).items():
            if key != "last_result":
                console.print(f"{key}: {value}")
    finally:
        conn.close()


@learning_app.command("backfill")
def learning_backfill(
    apply: bool = typer.Option(False, "--apply", help="Write the snapshots. Without it nothing is written."),
    show: int = typer.Option(0, "--show", help="List this many planned rows (item, kind), 0 = summary only."),
) -> None:
    """Keep the emails people already wrote by hand (and the unedited AI emails sent beside them) as lifecycle
    snapshots. DRY RUN unless --apply. Reads outreach_items/prospects/events; --apply writes ONLY new rows into
    draft_snapshots (migration 017 must be applied first) and never touches an item, campaign or recipient."""
    from .learning import backfill

    conn = db.connect()
    try:
        plan = backfill.plan(conn)
        for key, value in plan.summary().items():
            console.print(f"{key}: {value}")
        for row in plan.rows[:show]:
            console.print(f"  {row['research_domain']:<32} {row['kind']:<11} (backfilled, original AI draft: not recorded)")
        for row in plan.skipped[:show]:
            console.print(f"  skipped {row['research_domain']:<28} {row['reason']}")
        if not apply:
            console.print("[yellow]Dry run: nothing was written. Re-run with --apply (after applying migration 017).[/yellow]")
            return
        result = backfill.apply(conn, plan)
        console.print(f"[green]Wrote {result['written']} snapshot(s); {result['already_present']} were already there.[/green]")
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    finally:
        conn.close()


if __name__ == "__main__":
    app()
