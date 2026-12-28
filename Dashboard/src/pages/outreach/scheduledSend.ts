/** A stored (UTC) time as the local value a datetime-local input expects. */
export function toLocalInput(iso: string | null | undefined): string {
  if (!iso) return "";
  const at = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
  if (Number.isNaN(at.getTime())) return "";
  return new Date(at.getTime() - at.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

/** What to say after scheduling when nothing has recently looked for due email. */
export function senderWarning(checkedAt: string | null | undefined, now = Date.now()): string | null {
  if (checkedAt && now - Date.parse(checkedAt) < 15 * 60_000) return null;
  return "Scheduled, but the server has not checked for scheduled email in the last 15 minutes, so it may not "
    + "go out on time. Check that the scheduled-send job is running.";
}
