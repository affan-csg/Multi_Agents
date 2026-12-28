import { describe, expect, it } from "vitest";
import { senderWarning, toLocalInput } from "./pages/outreach/scheduledSend";

describe("scheduling a send", () => {
  it("shows a stored UTC time as the same moment in the picker", () => {
    for (const stored of ["2026-12-29T10:30:00.000Z", "2026-12-29T10:30:00", "2026-12-29T10:30:00+00:00"]) {
      expect(new Date(toLocalInput(stored)).toISOString()).toBe("2026-12-29T10:30:00.000Z");
    }
    expect(toLocalInput(null)).toBe("");
  });
  it("warns only when nothing has looked for due email lately", () => {
    const now = Date.parse("2026-12-28T12:00:00Z");
    expect(senderWarning("2026-12-28T11:55:00Z", now)).toBeNull();
    expect(senderWarning("2026-12-28T10:00:00Z", now)).toContain("may not go out on time");
    expect(senderWarning(null, now)).not.toBeNull();
  });
});
