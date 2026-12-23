import { describe, expect, it } from "vitest";
import { allCampaignsFileName, exportErrorMessage, exportFileName } from "./campaignExport";

const day = new Date("2026-12-17T10:00:00Z");

describe("exportFileName", () => {
  it("uses the name the server suggests", () => {
    expect(exportFileName('attachment; filename="campaign-East-Coast-2026-12-17.xlsx"', "x", day))
      .toBe("campaign-East-Coast-2026-12-17.xlsx");
  });

  it("makes one from the campaign's name when the server gave none", () => {
    expect(exportFileName(null, "East Coast / Q4: Tier A", day)).toBe("campaign-East-Coast-Q4-Tier-A-2026-12-17.xlsx");
    expect(exportFileName(null, "", day)).toBe("campaign-campaign-2026-12-17.xlsx");
    expect(exportFileName(null, undefined, day)).toBe("campaign-campaign-2026-12-17.xlsx");
  });

  it("never takes a path or another file type from the header", () => {
    expect(exportFileName('attachment; filename="../../evil.exe"', "Spring", day)).toBe("campaign-Spring-2026-12-17.xlsx");
    expect(exportFileName('attachment; filename="a/b.xlsx"', "Spring", day)).toBe("campaign-Spring-2026-12-17.xlsx");
  });
});

describe("allCampaignsFileName", () => {
  it("uses the name the server suggests", () => {
    expect(allCampaignsFileName('attachment; filename="all-campaigns-2026-12-17.xlsx"', day))
      .toBe("all-campaigns-2026-12-17.xlsx");
  });

  it("falls back to a dated default when the server gave none", () => {
    expect(allCampaignsFileName(null, day)).toBe("all-campaigns-2026-12-17.xlsx");
  });

  it("never takes a path or another file type from the header", () => {
    expect(allCampaignsFileName('attachment; filename="../../evil.exe"', day)).toBe("all-campaigns-2026-12-17.xlsx");
    expect(allCampaignsFileName('attachment; filename="a/b.xlsx"', day)).toBe("all-campaigns-2026-12-17.xlsx");
  });
});

describe("exportErrorMessage", () => {
  it("says a missing campaign is missing", () => {
    expect(exportErrorMessage(404, '{"detail":"c1 not found"}')).toMatch(/no longer exists/);
  });

  it("gives the server's reason and says nothing was changed", () => {
    const text = exportErrorMessage(500, '{"detail":"the export could not be built (RuntimeError); nothing was changed"}');
    expect(text).toMatch(/could not be built/);
    expect(text).toMatch(/Nothing in the campaign was changed/);
  });

  it("never doubles the full stop when the server's reason already ends with one", () => {
    const text = exportErrorMessage(500, '{"detail":"The Excel file could not be built. Nothing was changed."}');
    expect(text).not.toContain("..");
    expect(text).toBe("The export failed: The Excel file could not be built. Nothing was changed. Nothing in the campaign was changed.");
  });

  it("does not print a raw body it cannot read", () => {
    expect(exportErrorMessage(502, "<html>Bad gateway</html>")).toBe("The export failed (error 502). Nothing in the campaign was changed.");
  });

  it("explains a network failure", () => {
    expect(exportErrorMessage(null, "", new Error("Failed to fetch"))).toMatch(/could not be downloaded \(Failed to fetch\)/);
  });
});
