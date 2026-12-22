import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { SegmentBar } from "./components/SegmentBar";
import type { CampaignRow } from "./agents/analytics";
import {
  FUNNEL_ORDER, STAGE_COLOR, STAGE_LABEL, deliverySegments, outcomeSegments, pipelineCounts, sentSoFar, share,
} from "./outreachAnalytics";

describe("Outreach analytics vocabulary", () => {
  it("never calls a send error, a declined prospect and a bounce by the same name", () => {
    expect(STAGE_LABEL.not_interested).toBe("Failed (not interested)");
    expect(STAGE_LABEL.bounced).toBe("Bounced");
    expect(STAGE_LABEL.failed).toBe("Send error");
    expect(new Set(Object.values(STAGE_LABEL)).size).toBe(Object.keys(STAGE_LABEL).length);
  });

  it("gives every funnel stage its own colour", () => {
    const colors = FUNNEL_ORDER.map((s) => STAGE_COLOR[s]);
    expect(new Set(colors).size).toBe(colors.length);
  });

  it("splits 30 sent emails into 26 no reply + 2 failed + 2 bounced (the board's view)", () => {
    const segs = outcomeSegments({
      sent: 30,
      outcomes: { booked: 0, not_interested: 2, bounced: 2, replied: 0, no_reply: 26 },
    });
    const byKey = Object.fromEntries(segs.map((s) => [s.key, s.value]));
    expect(byKey).toEqual({ no_reply: 26, replied: 0, booked: 0, not_interested: 2, bounced: 2 });
    expect(segs.reduce((n, s) => n + s.value, 0)).toBe(30);
  });

  it("works out the outcomes from an older server's separate counts, bounces kept out of no_reply", () => {
    const segs = outcomeSegments({ sent: 30, replies: 2, bookings: 0, not_interested: 2, bounced: 3, no_replies: 25 });
    const byKey = Object.fromEntries(segs.map((s) => [s.key, s.value]));
    expect(byKey).toEqual({ no_reply: 25, replied: 0, booked: 0, not_interested: 2, bounced: 3 });
    // When the server sends no explicit no_replies, bounces are subtracted so the parts still add to sent.
    const inferred = outcomeSegments({ sent: 30, replies: 2, bookings: 0, not_interested: 2, bounced: 3 });
    expect(inferred.reduce((n, s) => n + s.value, 0)).toBe(30);
  });

  it("formats shares with one decimal", () => {
    expect(share(2, 30)).toBe("6.7%");
    expect(share(0, 30)).toBe("0%");
    expect(share(3, 0)).toBe("—");
  });

  it("renders the bar with counts and shares in the legend", () => {
    const html = renderToStaticMarkup(
      <SegmentBar
        label="Outcome of 30 emails sent"
        segments={outcomeSegments({ sent: 30, outcomes: { booked: 0, not_interested: 2, bounced: 0, replied: 0, no_reply: 28 } })}
      />,
    );
    expect(html).toContain("Failed (not interested)");
    expect(html).toContain("6.7%");
    expect(html).toContain("93.3%");
    expect(html).toContain("No reply yet: 28 (93.3%)");
  });

  it("builds the funnel from the same filtered campaign rows as the overview", () => {
    const stages = (over: Partial<CampaignRow["stages"]>): CampaignRow["stages"] => ({
      needs_review: 0, pending: 0, sent: 0, waiting: 0, replied: 0, booked: 0, not_interested: 0,
      bounced: 0, failed: 0, ...over,
    });
    const rows = [
      { campaign_id: "c1", prospects: 11, stages: stages({ sent: 7, not_interested: 2, bounced: 2 }) },
      { campaign_id: "c2", prospects: 19, stages: stages({ sent: 19 }) },
    ] as CampaignRow[];
    const all = pipelineCounts(rows, "all");
    expect(all.prospects).toBe(30);
    expect(all.stages.sent).toBe(26);
    expect(all.stages.not_interested).toBe(2);
    expect(all.stages.bounced).toBe(2);
    // A bounced card was sent too, so it still counts toward "sent so far".
    expect(sentSoFar(all.stages)).toBe(30);
    const one = pipelineCounts(rows, "c1");
    expect(one.prospects).toBe(11);
    expect(sentSoFar(one.stages)).toBe(11);
  });

  it("shows delivery as accepted vs send errors", () => {
    const segs = deliverySegments(30, 0);
    expect(segs.map((s) => [s.label, s.value])).toEqual([
      ["Accepted by the mail server", 30],
      ["Send error", 0],
    ]);
  });
});
