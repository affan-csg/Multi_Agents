/** Display label for a researched company type.
 *
 * The Research Agent stores a canonical value (`public_company`, `smb`, ...)
 * and slugs any unfamiliar wording, so the raw string is not suitable for the
 * Dashboard chip. Display formatting belongs in the UI; the API keeps the
 * canonical value that scoring and field applicability rely on.
 */
const LABELS: Record<string, string> = {
  startup: "Startup",
  smb: "SMB",
  system_integrator: "System Integrator",
  public_company: "Public Company",
  private_company: "Private Company",
};

export function companyTypeLabel(value: string | null | undefined): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  if (!text) return null;
  const canonical = LABELS[text.toLowerCase().replace(/\s+/g, "_")];
  if (canonical) return canonical;
  if (!text.includes("_")) return text;
  return text
    .split("_")
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}
