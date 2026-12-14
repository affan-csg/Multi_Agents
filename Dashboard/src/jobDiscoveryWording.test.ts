import { describe, expect, it } from "vitest";

/**
 * The company page, the Companies list and the Outreach prospect drawer are pages with no component
 * tests of their own. These checks keep the misleading job-discovery wording from coming back and
 * keep the pages on the shared, tested wording (jobDiscovery.ts).
 */
const RAW = import.meta.glob<string>("./**/*.{ts,tsx}", { query: "?raw", import: "default", eager: true });

const sources = Object.entries(RAW)
  .map(([path, text]) => ({ file: path.replace(/^\.\//, ""), text }))
  .filter(({ file }) => !/\.test\./.test(file));

function read(file: string): string {
  const found = sources.find((s) => s.file === file);
  if (!found) throw new Error(`${file} is not in the Dashboard sources`);
  return found.text;
}

describe("job discovery wording on the pages", () => {
  const BANNED: Array<[RegExp, string]> = [
    [/every ATS\/careers-page/i, "claims every method was exhausted"],
    [/every ATS\/careers-page\/search method/i, "claims every method was exhausted"],
    [/every discovery method was exhausted/i, "claims every method was exhausted"],
    [/job discovery was exhausted/i, "claims discovery was exhausted"],
    [/a verified ATS board was read/i, "says an ATS board was read whatever the source"],
    [/Research could not find this company's job board or careers page/i, "claims nothing could be found"],
    [/after ATS, careers-page, and web checks/i, "claims web checks ran"],
  ];

  it.each(sources.map((s) => [s.file, s.text] as const))("%s has none of the misleading phrases", (_file, text) => {
    for (const [pattern, why] of BANNED) expect(text, why).not.toMatch(pattern);
  });

  it("the company page shows the status component, the verified and unverified counts, and no raw notes", () => {
    const page = read("pages/research/CompanyDetail.tsx");
    expect(page).toContain("<JobDiscoveryStatus");
    expect(page).toMatch(/\{postings\.length\} verified\s*<\/span>/);
    expect(page).toContain("unverified (not counted)");
    // the "ATS unknown" wording and its tooltip come from one place (unknownAtsChip), which uses ATS_UNKNOWN_TITLE
    expect(page).toContain("unknownAtsChip(");
    expect(read("jobDiscovery.ts")).toMatch(/label: "ATS unknown", title: ATS_UNKNOWN_TITLE/);
    expect(page).not.toMatch(/\{company\.job_discovery_notes\}/);
    expect(page).not.toContain("postings.length} total");
  });

  it("the company page names a seen-but-unconfirmed board only in the ATS-unknown chip, never as the ATS", () => {
    const page = read("pages/research/CompanyDetail.tsx");
    expect(page).toContain("unknownAtsChip(");
    expect(page).toMatch(/!company\.ats_provider && company\.hiring_signal === "unknown"/);
    // The badge for a recorded ATS is untouched, and nothing hands it a candidate.
    expect(page).toMatch(/<AtsBadge provider=\{company\.ats_provider\} method=\{company\.job_discovery_method\}/);
    expect(page).not.toMatch(/<AtsBadge[^>]*atsCandidate/);
    for (const { file, text } of sources) {
      // Only the chip helper reads a candidate; the pages that show the chip call that helper.
      if (file !== "jobDiscovery.ts") expect(text, file).not.toContain("atsCandidate(");
      if (!["pages/research/CompanyDetail.tsx", "components/CompanyDrawer.tsx", "jobDiscovery.ts"].includes(file)) {
        expect(text, file).not.toContain("unknownAtsChip(");
      }
    }
  });

  it("the notes are always passed through readableNotes", () => {
    expect(read("components/JobDiscoveryStatus.tsx")).toContain("readableNotes(input.job_discovery_notes)");
    for (const { file, text } of sources) {
      if (file === "jobDiscovery.ts") continue;
      expect(text, file).not.toMatch(/\{\s*[\w.]*job_discovery_notes\s*\}/);
    }
  });

  it("the lists and the Outreach drawer use the shared hints", () => {
    const list = read("pages/research/Companies.tsx");
    expect(list).toContain("ATS_UNKNOWN_TITLE");
    expect(list).toContain("UNCONFIRMED_JOBS_HINT");
    expect(read("pages/outreach/CampaignDetail.tsx")).toContain("UNCONFIRMED_JOBS_HINT");
  });

  it("a list row only claims a confirmed zero when the company's own source said none", () => {
    const list = read("pages/research/Companies.tsx");
    expect(list).toContain('row.hiring_signal === "none"');
    expect(list).toContain("No verified open role is counted for this company.");
  });
});
