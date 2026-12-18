import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { RunOverlay, type GenericJobSnapshot } from "./components/RunOverlay";

const job = (over: Partial<GenericJobSnapshot> = {}): GenericJobSnapshot => ({
  job_id: "j1", kind: "discover", status: "running", done: 3, total: 10,
  current_domain: "enrich: acme.com", error: null, ...over,
});
const render = (j: GenericJobSnapshot, minimized: boolean) =>
  renderToStaticMarkup(<RunOverlay job={j} minimized={minimized} onToggleMinimized={() => {}} />);

describe("research progress card: minimize / expand", () => {
  it("the full card has a minimize button and still shows steps, status and count", () => {
    const html = render(job(), false);
    expect(html).toContain("Minimize research progress");
    expect(html).toContain("run-overlay-card");
    expect(html).toContain("Currently running: Firmographic Research");
    expect(html).toContain("3 of 10");
    expect(html).not.toContain("run-overlay-mini ");
  });

  it("minimized: a thin bar with status, percentage and count, plus an expand button, no card", () => {
    const html = render(job(), true);
    expect(html).toContain("run-overlay-mini");
    expect(html).not.toContain("run-overlay-card");
    expect(html).toContain("Discovering companies");
    expect(html).toContain("30%");
    expect(html).toContain("3/10");
    expect(html).toContain("Expand research progress");
    expect(html).toContain("width:30%");
  });

  it("minimized while starting shows Starting…, not a percentage", () => {
    expect(render(job({ status: "pending", done: 0 }), true)).toContain("Starting…");
  });

  it("minimized completion says Completed with a full bar and a dismiss button", () => {
    const html = render(job({ status: "done", done: 10 }), true);
    expect(html).toContain("run-overlay-mini--done");
    expect(html).toContain("Completed");
    expect(html).toContain("width:100%");
    expect(html).toContain("Dismiss research status");
  });

  it("minimized error says Failed and carries the message", () => {
    const html = render(job({ status: "error", error: "Gemini returned 500" }), true);
    expect(html).toContain("run-overlay-mini--error");
    expect(html).toContain("Failed");
    expect(html).toContain("Gemini returned 500");
    expect(html).toContain("width:30%"); // where it stopped, not a fake 100%
  });

  it("minimized cancelled and quota-paused say so; quota pause offers Resume", () => {
    expect(render(job({ status: "cancelled" }), true)).toContain("Cancelled");
    const quota = renderToStaticMarkup(
      <RunOverlay job={job({ status: "quota_blocked" })} minimized onToggleMinimized={() => {}} onResume={() => {}} />);
    expect(quota).toContain("Paused by Gemini quota");
    expect(quota).toContain("Resume");
  });

  it("without onToggleMinimized (Outreach's own overlays) nothing changes: no button, full card", () => {
    const html = renderToStaticMarkup(<RunOverlay job={job({ kind: "send" })} minimized />);
    expect(html).toContain("run-overlay-card");
    expect(html).not.toContain("Minimize research progress");
    expect(html).not.toContain("run-overlay-mini");
  });

  it("never reports more than 100%", () => {
    expect(render(job({ done: 12, total: 10 }), true)).toContain("100%");
  });
});
