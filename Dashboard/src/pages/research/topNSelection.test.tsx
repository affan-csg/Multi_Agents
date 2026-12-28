import { renderToStaticMarkup } from "react-dom/server";
import type { ReactElement } from "react";
import { describe, expect, it, vi } from "vitest";
import { RunConfig } from "./RunConfig";
import { TopNSelector } from "./TopNSelector";
import {
  TOP_N_MODES, selectionCount, selectionFootnote, selectionLabel, selectionQualifies, selectionRequest,
  selectionSentence, type TopNMode,
} from "./topNSelection";

const MODES: TopNMode[] = ["custom", "tier_a", "tier_ab", "tier_abc"];

describe("what a run asks for in each mode", () => {
  it("custom sends the count exactly as before, and no tier", () => {
    expect(selectionRequest("custom", "25")).toEqual({ auto_qualify_top: 25 });
    expect(selectionRequest("custom", "5")).toEqual({ auto_qualify_top: 5 });
    expect(selectionRequest("custom", "100")).toEqual({ auto_qualify_top: 100 });
    expect("auto_qualify_tiers" in selectionRequest("custom", "25")).toBe(false);
  });

  it("an empty field still means the automatic default cap, and an explicit 0 is a real 0", () => {
    expect(selectionRequest("custom", "").auto_qualify_top).toBeUndefined();
    expect(selectionRequest("custom", "   ").auto_qualify_top).toBeUndefined();
    expect(selectionRequest("custom", "0")).toEqual({ auto_qualify_top: 0 });
    expect(selectionRequest("custom", "abc")).toEqual({ auto_qualify_top: 0 });
  });

  it("All Tier A sends the tier A and no count, whatever the count field holds", () => {
    for (const n of ["25", "0", "", "7"]) {
      expect(selectionRequest("tier_a", n)).toEqual({ auto_qualify_tiers: "A" });
      expect("auto_qualify_top" in selectionRequest("tier_a", n)).toBe(false);
    }
  });

  it("All Tier A + B sends the tier AB and no count, whatever the count field holds", () => {
    for (const n of ["25", "0", "", "7"]) {
      expect(selectionRequest("tier_ab", n)).toEqual({ auto_qualify_tiers: "AB" });
      expect("auto_qualify_top" in selectionRequest("tier_ab", n)).toBe(false);
    }
  });

  it("All Tier A + B + C sends the tier ABC and no count, whatever the count field holds", () => {
    for (const n of ["25", "0", "", "7"]) {
      expect(selectionRequest("tier_abc", n)).toEqual({ auto_qualify_tiers: "ABC" });
      expect("auto_qualify_top" in selectionRequest("tier_abc", n)).toBe(false);
    }
  });

  it("never sends a count and a tier together, in any mode", () => {
    for (const mode of MODES) {
      for (const n of ["", "0", "25", "9999"]) {
        const sent = selectionRequest(mode, n);
        const defined = Object.entries(sent).filter(([, v]) => v !== undefined).map(([k]) => k);
        expect(defined.length).toBeLessThanOrEqual(1);
      }
    }
  });

  it("survives the JSON body the API receives", () => {
    expect(JSON.stringify(selectionRequest("custom", ""))).toBe("{}");
    expect(JSON.stringify(selectionRequest("custom", "0"))).toBe('{"auto_qualify_top":0}');
    expect(JSON.stringify(selectionRequest("tier_a", "25"))).toBe('{"auto_qualify_tiers":"A"}');
    expect(JSON.stringify(selectionRequest("tier_ab", "25"))).toBe('{"auto_qualify_tiers":"AB"}');
    expect(JSON.stringify(selectionRequest("tier_abc", "25"))).toBe('{"auto_qualify_tiers":"ABC"}');
  });
});

describe("how the selected mode reads", () => {
  it("names each mode", () => {
    expect(selectionLabel("custom", "25")).toBe("Custom number: top 25");
    expect(selectionLabel("custom", "0")).toContain("skip qualify + contacts");
    expect(selectionLabel("tier_a", "25")).toBe("All Tier A");
    expect(selectionLabel("tier_ab", "25")).toBe("All Tier A + B");
    expect(selectionLabel("tier_abc", "25")).toBe("All Tier A + B + C");
  });

  it("keeps the custom wording the form always had", () => {
    expect(selectionFootnote("custom", "25")).toBe(
      'Qualify + Hunter.io contacts run automatically for the top 25 Tier A/B companies (free tier: 25 Hunter.io searches/month). Set "Top N" to 0 to skip.');
    expect(selectionFootnote("custom", "0")).toBe(
      "Qualify and Hunter.io contacts are skipped this run (Top N is 0) — you can still run them later from a company's page.");
    expect(selectionSentence("custom", "25")).toBe("then qualify and find contacts for the top 25");
    expect(selectionCount("custom", "25")).toBe("25");
    expect(selectionCount("custom", "")).toBe("0");
  });

  it("says what a tier mode does, and that it can be many companies", () => {
    expect(selectionFootnote("tier_a", "25")).toContain("every Tier A company");
    expect(selectionFootnote("tier_ab", "25")).toContain("every Tier A and Tier B company");
    expect(selectionFootnote("tier_ab", "25")).toContain("many companies");
    expect(selectionFootnote("tier_a", "25")).toContain("no cap");
    expect(selectionFootnote("tier_ab", "25")).toContain("no cap");
    expect(selectionFootnote("tier_ab", "25")).toContain("Hunter.io quota");
    expect(selectionCount("tier_a", "25")).toBe("All A");
    expect(selectionCount("tier_ab", "25")).toBe("All A+B");
    expect(selectionSentence("tier_a", "0")).toContain("every Tier A company");
  });

  it("says what All Tier A + B + C does: every company of the three tiers, uncapped, and the Hunter.io cost", () => {
    expect(selectionFootnote("tier_abc", "25")).toContain("every Tier A, Tier B and Tier C company");
    expect(selectionFootnote("tier_abc", "25")).toContain("no cap");
    expect(selectionFootnote("tier_abc", "25")).toContain("many companies");
    expect(selectionFootnote("tier_abc", "25")).toContain("Hunter.io quota");
    expect(selectionSentence("tier_abc", "0")).toBe("then qualify and find contacts for every Tier A, Tier B and Tier C company");
    expect(selectionCount("tier_abc", "25")).toBe("All A+B+C");
    expect(selectionCount("tier_ab", "25")).toBe("All A+B");                // the other options read as before
  });

  it("a tier mode always qualifies someone; a custom count only when it is above zero", () => {
    expect(selectionQualifies("tier_a", "0")).toBe(true);
    expect(selectionQualifies("tier_ab", "")).toBe(true);
    expect(selectionQualifies("tier_abc", "0")).toBe(true);
    expect(selectionQualifies("custom", "0")).toBe(false);
    expect(selectionQualifies("custom", "")).toBe(false);
    expect(selectionQualifies("custom", "5")).toBe(true);
  });

  it("offers exactly the four modes, once each, with the existing three first and unchanged", () => {
    expect(TOP_N_MODES.map((m) => m.mode)).toEqual(["custom", "tier_a", "tier_ab", "tier_abc"]);
    expect(TOP_N_MODES.map((m) => m.label)).toEqual(
      ["Custom number", "All Tier A", "All Tier A\u00a0+\u00a0B", "All Tier A\u00a0+\u00a0B\u00a0+\u00a0C"]);
  });
});

describe("the run form", () => {
  const noop = () => undefined;
  const html = renderToStaticMarkup(
    <RunConfig regions={null} activeJob={null} error={null} onDiscover={noop} onCancel={noop} onResume={noop}
      cancelling={false} />);

  it("shows the four modes as one choice, with exactly one selected", () => {
    expect(html).toContain('role="radiogroup"');
    expect(html.match(/role="radio"/g)).toHaveLength(4);
    expect(html.match(/aria-checked="true"/g)).toHaveLength(1);
    expect(html).toContain("Custom number");
    expect(html).toContain("All Tier A");
    expect(html).toContain("All Tier A\u00a0+\u00a0B");
    expect(html).toContain("All Tier A\u00a0+\u00a0B\u00a0+\u00a0C");
  });

  it("starts on the custom number with the count it always had, and says so", () => {
    expect(html).toContain("Selected: Custom number: top 25");
    expect(html).toContain('id="top-n"');
    expect(html).toContain('value="25"');
    expect(html).toContain("for the top 25 Tier A/B companies");
  });
});

function findAll(node: unknown, test: (el: ReactElement) => boolean, found: ReactElement[] = []): ReactElement[] {
  if (Array.isArray(node)) node.forEach((n) => findAll(n, test, found));
  else if (node && typeof node === "object" && "props" in (node as object)) {
    const el = node as ReactElement<{ children?: unknown }>;
    if (test(el)) found.push(el);
    findAll(el.props.children, test, found);
  }
  return found;
}

describe("the Top N selector", () => {
  const render = (mode: TopNMode, topN = "25", disabled = false) =>
    renderToStaticMarkup(<TopNSelector mode={mode} topN={topN} onMode={() => undefined} onTopN={() => undefined} disabled={disabled} />);

  it.each([
    ["custom", "Custom number"],
    ["tier_a", "All Tier A"],
    ["tier_ab", "All Tier A\u00a0+\u00a0B"],
    ["tier_abc", "All Tier A\u00a0+\u00a0B\u00a0+\u00a0C"],
  ] as [TopNMode, string][])("%s selects only its own card and says so", (mode, label) => {
    const html = render(mode);
    expect(html.match(/aria-checked="true"/g)).toHaveLength(1);
    expect(html.match(/aria-checked="false"/g)).toHaveLength(3);
    expect(html.match(/region-card--active/g)).toHaveLength(1);
    const active = html.match(/<button[^>]*aria-checked="true"[^>]*>.*?<\/button>/)?.[0] ?? "";
    expect(active).toContain(`>${label}</span>`);
    expect(html).toContain("Selected: ");
  });

  it("shows the number field only for the custom number", () => {
    expect(render("custom")).toContain('id="top-n"');
    expect(render("tier_a")).not.toContain('id="top-n"');
    expect(render("tier_ab")).not.toContain('id="top-n"');
    expect(render("tier_abc")).not.toContain('id="top-n"');
  });

  it("states the chosen mode, and keeps the custom count shown", () => {
    expect(render("custom", "40")).toContain("Selected: Custom number: top 40");
    expect(render("custom", "40")).toContain('value="40"');
    expect(render("tier_a")).toContain("Selected: All Tier A");
    expect(render("tier_ab")).toContain("Selected: All Tier A + B");
    expect(render("tier_abc")).toContain("Selected: All Tier A + B + C");
    expect(render("tier_abc")).toContain("nothing about scoring changes");
    expect(render("tier_ab")).toContain("nothing about scoring changes");
    for (const mode of ["tier_a", "tier_ab", "tier_abc"] as TopNMode[]) {          // the warning is on the form itself
      expect(render(mode)).toContain("No cap");
      expect(render(mode)).toContain("Hunter.io quota");
    }
    expect(render("custom")).not.toContain("No cap");
  });

  it("is locked while a run is going", () => {
    expect(render("custom", "25", true).match(/disabled=""/g)?.length).toBe(6);       // four cards, the number, "choose later"
    expect(render("tier_a", "25", true).match(/disabled=""/g)?.length).toBe(5);
    expect(render("tier_abc", "25", true).match(/disabled=""/g)?.length).toBe(5);
  });

  it("picking a card switches to exactly that mode and the field edits the count", () => {
    const onMode = vi.fn();
    const onTopN = vi.fn();
    const tree = TopNSelector({ mode: "custom", topN: "25", onMode, onTopN, disabled: false });
    const cards = findAll(tree, (el) => el.type === "button");
    expect(cards).toHaveLength(4);
    for (const card of cards) (card.props as { onClick: () => void }).onClick();
    expect(onMode.mock.calls.map((c) => c[0])).toEqual(["custom", "tier_a", "tier_ab", "tier_abc"]);
    const [field] = findAll(tree, (el) => el.type === "input");
    (field.props as { onChange: (e: { target: { value: string } }) => void }).onChange({ target: { value: "40" } });
    expect(onTopN).toHaveBeenCalledWith("40");
  });
});

describe("choosing who advances later", () => {
  it("sends Top N 0 with the tiers to remember; a custom count means Tier A/B", () => {
    expect(selectionRequest("tier_a", "25", true)).toEqual({ auto_qualify_top: 0, auto_qualify_tiers: "A" });
    expect(selectionRequest("tier_ab", "", true)).toEqual({ auto_qualify_top: 0, auto_qualify_tiers: "AB" });
    expect(selectionRequest("tier_abc", "", true)).toEqual({ auto_qualify_top: 0, auto_qualify_tiers: "ABC" });
    expect(selectionRequest("custom", "7", true)).toEqual({ auto_qualify_top: 0, auto_qualify_tiers: "AB" });
  });
});
