import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { DatabaseUsage, JobSnapshot } from "./agents/research";
import { formatBytes, formatDuration, usageOutlook } from "./databaseUsage";
import { fetchShared, invalidate } from "./hooks/useCachedFetch";
import { JobMonitor } from "./jobMonitor";

// The card reaches the API client, which reads `window` at import time: stub it first.
let DatabaseUsageView: typeof import("./components/DatabaseUsageCard").DatabaseUsageView;
beforeAll(async () => {
  vi.stubGlobal("window", { location: { href: "http://localhost:5173/" } });
  ({ DatabaseUsageView } = await import("./components/DatabaseUsageCard"));
  vi.unstubAllGlobals();
});

/* What the Dashboard asks of the servers, and so of the database: how often a
   watched run is polled, how many times one list is requested, and the card
   that shows the result. */

const running = (done = 1): JobSnapshot => ({
  job_id: "job-1", kind: "discover", run_id: null, status: "running", done, total: 9,
  current_domain: null, result: null, error: null,
});

const flush = async () => { for (let i = 0; i < 5; i += 1) await Promise.resolve(); };

describe("polling a watched run", () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  function watch(jobStatus: () => Promise<JobSnapshot>) {
    let deliver: (s: JobSnapshot) => void = () => {};
    const socket = { readyState: 1, close: vi.fn(), onopen: null, onclose: null, onerror: null } as unknown as WebSocket;
    const status = vi.fn(jobStatus);
    const seen: JobSnapshot[] = [];
    const monitor = new JobMonitor(
      "job-1",
      { jobStatus: status, jobSocket: (_id, onMessage) => { deliver = onMessage; return socket; } },
      (s) => { seen.push(s); },
      { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    );
    monitor.start();
    return { status, seen, monitor, deliver: (s: JobSnapshot) => deliver(s) };
  }

  it("polls every 15 seconds, not every 3, while the socket delivers", async () => {
    const { status, monitor, deliver } = watch(async () => running());
    await flush();
    deliver(running());
    status.mockClear();
    for (let second = 3; second <= 120; second += 3) {
      if (second % 15 === 0) deliver(running());   // the server's heartbeat: nothing changed
      await vi.advanceTimersByTimeAsync(3000);
    }
    expect(status.mock.calls.length).toBeGreaterThanOrEqual(7);
    expect(status.mock.calls.length).toBeLessThanOrEqual(8);
    monitor.stop();
  });

  it("goes back to 3 seconds when an open socket stops delivering, and still sees the run finish", async () => {
    let finished = false;
    const { status, seen, monitor, deliver } = watch(
      async () => (finished ? { ...running(9), status: "done" } : running()));
    await flush();
    deliver(running(2));
    await vi.advanceTimersByTimeAsync(21_000);     // silent for longer than the heartbeat allows
    status.mockClear();
    await vi.advanceTimersByTimeAsync(12_000);
    expect(status).toHaveBeenCalledTimes(4);
    finished = true;
    await vi.advanceTimersByTimeAsync(3000);
    expect(seen.at(-1)?.status).toBe("done");
    monitor.stop();
  });

  it("polls every 3 seconds while the socket has delivered nothing at all", async () => {
    const { status, monitor } = watch(async () => running());
    await flush();
    status.mockClear();
    await vi.advanceTimersByTimeAsync(15_000);
    expect(status).toHaveBeenCalledTimes(5);
    monitor.stop();
  });
});

describe("one request per list", () => {
  function deferred() {
    let resolve!: (v: string) => void;
    let reject!: (e: Error) => void;
    const promise = new Promise<string>((ok, fail) => { resolve = ok; reject = fail; });
    return { promise, resolve, reject };
  }

  it("answers everyone who asks for the same key at once with one request", async () => {
    const answer = deferred();
    const fetcher = vi.fn(() => answer.promise);
    const all = [fetchShared("same", fetcher), fetchShared("same", fetcher), fetchShared("same", fetcher)];
    expect(fetcher).toHaveBeenCalledTimes(1);
    answer.resolve("runs");
    expect(await Promise.all(all)).toEqual(["runs", "runs", "runs"]);
    await fetchShared("same", fetcher);            // finished: a later ask is a new request
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("never hands out an answer that was asked for before a change", async () => {
    const before = deferred();
    const old = fetchShared("runs", () => before.promise);
    invalidate("runs");                            // e.g. a run was just deleted
    const fresh = vi.fn(async () => "without the deleted run");
    expect(await fetchShared("runs", fresh)).toBe("without the deleted run");
    expect(fresh).toHaveBeenCalledTimes(1);
    before.resolve("with the deleted run");
    await old;
    // The late answer did not close or replace anything that belongs to the newer request.
    const again = vi.fn(async () => "current");
    expect(await fetchShared("runs", again)).toBe("current");
  });

  it("invalidates the list, the cards and the counts of prospects together", async () => {
    const answers = ["prospects:all", "prospects:cards", "prospects:count", "prospects:count:run1"];
    const pending = answers.map((key) => ({ key, before: deferred() }));
    pending.forEach(({ key, before }) => void fetchShared(key, () => before.promise));
    invalidate("prospects");
    for (const { key } of pending) expect(await fetchShared(key, async () => "after")).toBe("after");
    pending.forEach(({ before }) => before.resolve("before"));
  });

  it("lets the next ask try again after a failure", async () => {
    await expect(fetchShared("flaky", async () => { throw new Error("offline"); })).rejects.toThrow("offline");
    expect(await fetchShared("flaky", async () => "back")).toBe("back");
  });
});

const usage = (over: Partial<DatabaseUsage> = {}): DatabaseUsage => ({
  since_seconds: 7200, requests: 10, bytes: 2_500_000,
  tables: [{ table: "companies", requests: 4, bytes: 2_000_000 }],
  projected_month: { egress_bytes: 500_000_000, log_bytes: 50_000_000 },
  limits: { egress_bytes: 5_000_000_000, log_bytes: 1_000_000_000 },
  level: "ok", ...over,
});

describe("the database usage card", () => {
  it("adds both databases up, because the plan's limits are shared", () => {
    const half = usage({ projected_month: { egress_bytes: 2_000_000_000, log_bytes: 0 } });
    expect(usageOutlook([half, usage({ projected_month: { egress_bytes: 0, log_bytes: 0 } })]).level).toBe("ok");
    expect(usageOutlook([half, half])).toEqual({ level: "alert", egressShare: 0.8, logShare: 0 });
    expect(usageOutlook([usage(), usage({ projected_month: { egress_bytes: 0, log_bytes: 600_000_000 } })]).level).toBe("warn");
  });

  it("claims no projection until both servers have one", () => {
    expect(usageOutlook([usage(), usage({ projected_month: null })]).level).toBe("unknown");
    const html = renderToStaticMarkup(<DatabaseUsageView research={usage()} outreach={usage({ projected_month: null })} />);
    expect(html).toContain("after the server has been up for an hour");
  });

  it("shows the costliest tables of both databases and warns in words", () => {
    const outreach = usage({
      tables: [{ table: "prospects", requests: 1200, bytes: 4_100_000_000 }],
      projected_month: { egress_bytes: 4_100_000_000, log_bytes: 0 },
    });
    const html = renderToStaticMarkup(<DatabaseUsageView research={usage()} outreach={outreach} />);
    expect(html.indexOf("prospects")).toBeLessThan(html.indexOf("companies"));
    expect(html).toContain("4.10 GB");
    expect(html).toContain("92% of the free egress");
    expect(html).toContain("close to the limit");
  });

  it("formats sizes and times for a person", () => {
    expect([formatBytes(12), formatBytes(1500), formatBytes(2_500_000)]).toEqual(["12 B", "1.5 KB", "2.5 MB"]);
    expect([formatDuration(20), formatDuration(7200), formatDuration(259_200)]).toEqual(["1 min", "2 h", "3 days"]);
  });
});
