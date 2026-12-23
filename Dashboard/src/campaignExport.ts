/** The campaign's "Export to Excel" download: what the file is called and what a person is told when it fails.
 *  The workbook itself is built by the Outreach Agent (GET /campaigns/{id}/export/excel); nothing here reads or
 *  changes a campaign. */

export const EXCEL_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

/** The name the server suggests (Content-Disposition), else one made from the campaign's name. */
export function exportFileName(disposition: string | null, campaignName: string | null | undefined, today = new Date()): string {
  const suggested = /filename="?([^";]+)"?/i.exec(disposition ?? "")?.[1]?.trim();
  if (suggested && /\.xlsx$/i.test(suggested) && !/[\\/]/.test(suggested)) return suggested;
  const base = (campaignName ?? "").replace(/[^A-Za-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 60) || "campaign";
  return `campaign-${base}-${today.toISOString().slice(0, 10)}.xlsx`;
}

/** The name for the every-campaign workbook: the server's suggestion (Content-Disposition), else a dated default. */
export function allCampaignsFileName(disposition: string | null, today = new Date()): string {
  const suggested = /filename="?([^";]+)"?/i.exec(disposition ?? "")?.[1]?.trim();
  if (suggested && /\.xlsx$/i.test(suggested) && !/[\\/]/.test(suggested)) return suggested;
  return `all-campaigns-${today.toISOString().slice(0, 10)}.xlsx`;
}

/** What a person reads when the download fails: the server's reason when it gave one, never a raw dump. */
export function exportErrorMessage(status: number | null, body: string, thrown?: unknown): string {
  if (status === null) {
    const why = thrown instanceof Error && thrown.message ? ` (${thrown.message})` : "";
    return `The export could not be downloaded${why}. Check the connection and try again.`;
  }
  let detail = "";
  try {
    const parsed = JSON.parse(body) as { detail?: unknown };
    detail = typeof parsed.detail === "string" ? parsed.detail : "";
  } catch {
    detail = "";
  }
  detail = detail.replace(/[.\s]+$/, "");      // the sentence below supplies the full stop
  if (status === 404) return "This campaign no longer exists, so there is nothing to export. Reload the page.";
  return `The export failed${detail ? `: ${detail}` : ` (error ${status})`}. Nothing in the campaign was changed.`;
}
