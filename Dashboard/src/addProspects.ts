/** What a person is told after companies were put into a campaign (from the Prospects import or from the campaign's own
 *  "Add prospects"). The server decides who is added, skipped or already there; this only says it, company by company. */

import type { AddProspectsReport, AddProspectsRow, AddableProspects, ImportJobResult, OtherCampaignCard } from "./agents/outreach";

/** The Prospects page's campaign choice: not chosen yet, import only, or one campaign. Nothing is assigned by guess. */
export const NO_CAMPAIGN_CHOSEN = "";
export const CACHE_ONLY = "__cache_only__";

/** The campaign id to send with an import, or undefined for an import that only fills the cache. */
export function importCampaignId(choice: string): string | undefined {
  return choice && choice !== CACHE_ONLY ? choice : undefined;
}

/** An import may start only once a person has said where its companies go (a campaign, or "cache only"). */
export function canStartImport(runId: string, choice: string): boolean {
  return Boolean(runId) && choice !== NO_CAMPAIGN_CHOSEN;
}

function names(rows: AddProspectsRow[], max = 5): string {
  const shown = rows.slice(0, max).map((r) => r.name || r.domain);
  return shown.join(", ") + (rows.length > max ? `, and ${rows.length - max} more` : "");
}

function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** "Q4 push (sent), Other (needs review)". */
export function otherCampaigns(cards: OtherCampaignCard[] | undefined): string {
  return (cards ?? []).map((c) => `${c.campaign_name || c.campaign_id} (${c.stage.replace(/_/g, " ")})`).join(", ");
}

export interface AddSummary {
  /** "success": something was added and nothing needs a look; "warning": something was left out or already there. */
  tone: "success" | "warning" | "neutral";
  lines: string[];
}

/** One line per outcome that happened, added first. Always ends the "added" line with what did NOT happen. */
export function addSummary(report: AddProspectsReport): AddSummary {
  const lines: string[] = [];
  const label = report.campaign_name || "the campaign";
  if (report.added.length) {
    lines.push(
      `Added ${plural(report.added.length, "company", "companies")} to "${label}" in Manual Review: ${names(report.added)}. ` +
      "Nothing was approved or sent.");
    if (report.awaiting_contact.length) {
      const n = report.awaiting_contact.length;
      lines.push(`${plural(n, "card")} ${n === 1 ? "needs" : "need"} a contact before ${n === 1 ? "it" : "they"} can be approved ("Contact needed").`);
    }
  }
  if (report.already_in_campaign.length) {
    lines.push(
      `${plural(report.already_in_campaign.length, "company", "companies")} already ${report.already_in_campaign.length === 1 ? "has" : "have"} ` +
      `a card in "${label}" and ${report.already_in_campaign.length === 1 ? "was" : "were"} left exactly as ${report.already_in_campaign.length === 1 ? "it was" : "they were"}: ` +
      `${names(report.already_in_campaign)}.`);
  }
  const shared = report.added.filter((r) => r.other_campaigns?.length);
  if (shared.length) {
    lines.push(`Also in other campaigns (each card has its own recipient and draft): ${shared.slice(0, 5).map(
      (r) => `${r.name || r.domain} — ${otherCampaigns(r.other_campaigns)}`).join("; ")}${shared.length > 5 ? "; …" : ""}.`);
  }
  if (report.engaged_elsewhere.length) {
    lines.push(
      `${plural(report.engaged_elsewhere.length, "company", "companies")} held back because another campaign already contacted ` +
      `${report.engaged_elsewhere.length === 1 ? "it" : "them"}: ` +
      `${report.engaged_elsewhere.slice(0, 5).map((r) => `${r.name || r.domain} — ${otherCampaigns(r.other_campaigns)}`).join("; ")}. ` +
      'Tick them in the campaign\'s "Add prospects" list to add them anyway.');
  }
  if (report.not_eligible.length) {
    lines.push(
      `${plural(report.not_eligible.length, "company", "companies")} not eligible, so no card was made: ` +
      report.not_eligible.slice(0, 5).map((r) => `${r.name || r.domain} (${eligibilityReason(r)})`).join("; ") +
      (report.not_eligible.length > 5 ? `; and ${report.not_eligible.length - 5} more` : "") + ".");
  }
  if (report.not_imported.length) {
    lines.push(`${plural(report.not_imported.length, "company", "companies")} not in the prospect cache — import ${report.not_imported.length === 1 ? "it" : "them"} first: ${names(report.not_imported)}.`);
  }
  if (!lines.length) lines.push(`Nothing to add to "${label}".`);
  const left = report.already_in_campaign.length + report.engaged_elsewhere.length + report.not_eligible.length + report.not_imported.length;
  return { tone: !report.added.length && !left ? "neutral" : left ? "warning" : "success", lines };
}

/** A short, plain reason a company was not eligible. */
export function eligibilityReason(row: { reason?: string; message?: string }): string {
  if (row.reason === "not_advanced") return "Research did not select it for outreach";
  if (row.reason === "tier_not_qualified") return "its tier is not qualified";
  return row.message || "not eligible";
}

/** The result of an import job as shown on the Prospects page. */
export function importSummary(runLabel: string, result: ImportJobResult | null | undefined): AddSummary {
  const imported = result?.imported ?? 0;
  const lines = [`${imported === 0 ? "No prospects imported" : `Imported ${plural(imported, "prospect")}`} from "${runLabel}".`];
  let tone: AddSummary["tone"] = imported ? "success" : "warning";
  const blocked = result?.blocked_outside_top_n ?? [];
  if (blocked.length) {
    lines.push(
      `${plural(blocked.length, "company", "companies")} outside this run's Top-N selection ${blocked.length === 1 ? "was" : "were"} not imported ` +
      `(${blocked.slice(0, 5).map((b) => b.domain).join(", ")}${blocked.length > 5 ? ", …" : ""}).`);
    tone = "warning";
  }
  const excluded = result?.excluded_no_contact ?? [];
  if (excluded.length) {
    lines.push(`${excluded.length} not added (Research did not hand them over): ${excluded.map((e) => e.name).join(", ")}.`);
    tone = "warning";
  }
  const failed = result?.fetch_failed ?? [];
  if (failed.length) {
    lines.push(
      `${plural(failed.length, "company", "companies")} could not be read from Research (a timeout or error) and ${failed.length === 1 ? "was" : "were"} not imported: ` +
      `${failed.slice(0, 5).map((f) => f.name || f.domain).join(", ")}${failed.length > 5 ? ", …" : ""}. Re-run the import to bring ${failed.length === 1 ? "it" : "them"} in.`);
    tone = "warning";
  }
  if (result?.campaign) {
    const add = addSummary(result.campaign);
    lines.push(...add.lines);
    if (add.tone === "warning") tone = "warning";
  } else if (result?.campaign_error) {
    lines.push(`The prospects were imported, but they could not be added to the campaign: ${result.campaign_error} ` +
      'Open the campaign and use "Add prospects" to put them in.');
    tone = "warning";
  } else if (imported) {
    lines.push('They are in the prospect cache only: no campaign card was made. Open a campaign and use "Add prospects" to put them in.');
  }
  return { tone, lines };
}

/** How a company in the campaign's "Add prospects" list reads: can it be ticked, and what to say beside it. */
export function addableNote(p: AddableProspects["prospects"][number]): string {
  switch (p.status) {
    case "addable": {
      const parts = [
        p.contact_email ? "" : "No contact yet — it will wait as “Contact needed”",
        p.other_campaigns?.length
          ? `${p.engaged_elsewhere ? "Already contacted in" : "Also in"} ${otherCampaigns(p.other_campaigns)}` +
            (p.engaged_elsewhere ? " — tick it to add anyway" : "")
          : "",
      ].filter(Boolean);
      return parts.join(". ");
    }
    case "already_in_campaign": return `Already has a card here${p.stage ? ` (${p.stage.replace(/_/g, " ")})` : ""}`;
    default: return eligibilityReason(p);
  }
}
