import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { CompanyLinks } from "./CompanyLinks";

const OWN = "https://northwind.com/careers";
const BOARD = "https://abcd.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/NorthwindCareers";

const saved = (url: string) => ({ _oracle_board: { token: "x", url } });

/** Each link as [label, address]. */
function links(careersUrl: string | null, outcomes?: Parameters<typeof CompanyLinks>[0]["outcomes"], website: string | null = null) {
  const html = renderToStaticMarkup(<CompanyLinks website={website} careersUrl={careersUrl} outcomes={outcomes} />);
  return [...html.matchAll(/<a href="([^"]+)"[^>]*>.*?<\/svg>\s*([^<]+)<\/a>/g)].map((m) => [m[2].trim(), m[1]]);
}

describe("CompanyLinks", () => {
  it("shows the company's careers page and the Oracle board as separate links", () => {
    expect(links(OWN, saved(BOARD), "https://northwind.com")).toEqual([
      ["Official website", "https://northwind.com"],
      ["Company Careers Page", OWN],
      ["Oracle Job Board", BOARD],
    ]);
  });

  it("opens each link in a new tab", () => {
    const html = renderToStaticMarkup(<CompanyLinks website={null} careersUrl={OWN} outcomes={saved(BOARD)} />);
    expect(html.match(/target="_blank" rel="noreferrer"/g)).toHaveLength(2);
  });

  it("shows only the careers page when no Oracle board is saved", () => {
    expect(links(OWN, {})).toEqual([["Company Careers Page", OWN]]);
    expect(links(OWN, undefined)).toEqual([["Company Careers Page", OWN]]);
  });

  it("shows only the Oracle board when there is no careers page", () => {
    expect(links(null, saved(BOARD))).toEqual([["Oracle Job Board", BOARD]]);
  });

  it("shows the board once when the careers link is the board itself", () => {
    expect(links(BOARD, saved(BOARD))).toEqual([["Oracle Job Board", BOARD]]);
    expect(links(`${BOARD}/`, saved(BOARD))).toEqual([["Oracle Job Board", BOARD]]);
  });

  it("ignores a saved board that is not a web address", () => {
    expect(links(OWN, saved("javascript:alert(1)"))).toEqual([["Company Careers Page", OWN]]);
  });

  it("renders nothing when there are no links", () => {
    expect(renderToStaticMarkup(<CompanyLinks website={null} careersUrl={null} outcomes={{}} />)).toBe("");
  });
});
