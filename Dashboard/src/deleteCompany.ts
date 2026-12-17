/** Wording and error handling for the permanent "Delete company" action. */

export function deleteCompanyMessage(name: string, domain: string): string {
  const who = name && name !== domain ? `${name} (${domain})` : domain;
  return (
    `Permanently delete ${who} from research? Its research, scores, job postings, qualification, ` +
    "contacts and saved entry are removed from every run, and a future run can discover it again. " +
    "Anything already imported into Outreach (prospects, drafts, campaigns) is not removed, and the " +
    "audit history of past research is kept. This cannot be undone."
  );
}

/** The server's own explanation from a failed request ("409 Conflict: {\"detail\": ...}"). */
export function deleteErrorMessage(error: unknown): string {
  const text = error instanceof Error ? error.message : String(error);
  const start = text.indexOf("{");
  if (start >= 0) {
    try {
      const detail = (JSON.parse(text.slice(start)) as { detail?: unknown }).detail;
      if (typeof detail === "string") return detail;
    } catch {
      // not JSON: show the message as it came
    }
  }
  return text;
}
