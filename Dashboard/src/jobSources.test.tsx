import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { OpenRolesTable } from "./components/OpenRolesTable";
import { AtsBadge } from "./components/ui";
import {
  discoverySourceLabel, postingSourceLabel, postingUrlKind, providerName, type PostingLike,
} from "./jobDiscovery";
import type { CompanyDetail } from "./agents/research";

type Posting = CompanyDetail["postings"][number];

const base = {
  domain: "datarobot.com", location: null, department: null, employment_type: null, posted_at: null,
  description: "", delivery_fit: null, practice_area: null,
};
function posting(over: Partial<Posting>): Posting {
  return {
    ...base, ats_provider: null, source: "careers_page", external_id: "link:1", title: "Lead Account Executive",
    url: "https://www.datarobot.com/careers/open-positions/job/102737/", ...over,
  } as Posting;
}

describe("discovery source labels", () => {
  it("names the ATS, the careers page and the search; a dash only when nothing is known", () => {
    expect(discoverySourceLabel("greenhouse", "ats")).toBe("Greenhouse");
    expect(discoverySourceLabel("ukg", "ats")).toBe("UKG Pro Recruiting");
    expect(discoverySourceLabel(null, "careers_page")).toBe("Careers page");
    expect(discoverySourceLabel(null, "web_search")).toBe("Google Search");
    expect(discoverySourceLabel(null, "unknown")).toBeNull();
    expect(discoverySourceLabel(null, null)).toBeNull();
    expect(providerName("someNewBoard")).toBe("SomeNewBoard");
  });

  it("shows the source in the badge and never a dash when one is known", () => {
    const badge = (provider: string | null, method?: string | null) =>
      renderToStaticMarkup(<AtsBadge provider={provider} method={method} />);
    expect(badge("greenhouse", "ats")).toContain("Greenhouse");
    expect(badge("workday")).toContain("Workday");
    expect(badge(null, "careers_page")).toContain("Careers page");
    expect(badge(null, "web_search")).toContain("Google Search");
    expect(badge(null, "careers_page")).not.toContain("—");
    expect(badge(null, "unknown")).toContain("—");
    expect(badge(null)).toContain("—");
  });
});

describe("a posting's own source and link", () => {
  it("says where each opening was actually found", () => {
    const via = (discovered_via: string, source: PostingLike["source"] = "careers_page", external_id = "link:1") =>
      postingSourceLabel({ source, ats_provider: null, external_id, url: null, raw: { _csg_validation: { discovered_via } } });
    expect(postingSourceLabel({ source: "ats", ats_provider: "lever", external_id: "1", url: null })).toBe("Lever");
    expect(via("careers_page")).toBe("Careers page");
    expect(via("grounded_search")).toBe("Google Search");
    expect(via("grounded_search", "web_search", "search:1")).toBe("Google Search");
    expect(via("research_stage", "web_search", "research:1")).toBe("Research lead");
    expect(postingSourceLabel({ source: "ats", ats_provider: "ashby", external_id: "1", url: null, source_label: "Ashby" })).toBe("Ashby");
  });

  it("never treats a listing page as a job link", () => {
    const kind = (over: Partial<PostingLike>) =>
      postingUrlKind({ source: "careers_page", ats_provider: null, external_id: "link:1", url: "https://acme.com/jobs/1", ...over });
    expect(kind({ url_kind: "listing" })).toBe("listing");          // Research's answer wins
    expect(kind({ external_id: "entry:ab" })).toBe("listing");       // an older Research that sends none
    expect(kind({ external_id: "link:ab" })).toBe("job");
    expect(kind({ source: "ats", ats_provider: "greenhouse", external_id: "9" })).toBe("job");
    expect(kind({ url: null })).toBe("none");
    expect(kind({ url: "javascript:alert(1)" })).toBe("none");
  });
});

describe("OpenRolesTable", () => {
  const rows: Posting[] = [
    posting({ title: "Lead Account Executive", location: "Boston, United States", source_label: "Careers page", url_kind: "job" }),
    posting({ title: "Security Staff Product Security Engineer multiple locations", external_id: "entry:9",
      url: "https://www.datarobot.com/careers/open-positions/", source_label: "Careers page", url_kind: "listing" }),
    posting({ title: "Data Engineer", source: "ats", ats_provider: "greenhouse", external_id: "55", url: "https://boards.greenhouse.io/x/jobs/55",
      posted_at: new Date().toISOString(), source_label: "Greenhouse", url_kind: "job" }),
  ];
  const html = renderToStaticMarkup(<OpenRolesTable postings={rows} companyName="DataRobot" />);

  it("links a title only when it is the job's own page", () => {
    expect(html).toContain('href="https://www.datarobot.com/careers/open-positions/job/102737/" target="_blank" rel="noreferrer" class="job-title-link"');
    expect(html).toContain('href="https://boards.greenhouse.io/x/jobs/55"');
    const listing = html.slice(html.indexOf("Security Staff Product Security Engineer"));
    expect(listing.slice(0, listing.indexOf("</tr>"))).not.toContain("job-title-link");
  });

  it("labels a listing address honestly and offers no job link for it", () => {
    expect(html).toContain("Listing page");
    expect(html.match(/Listing page/g)).toHaveLength(1);
    expect(html).toContain("not the job");
  });

  it("shows title, company, location, source, posted date and link for every opening", () => {
    for (const heading of ["Title", "Location", "Posted", "Source", "Link"]) expect(html).toContain(`<th>${heading}</th>`);
    expect(html).toContain("Boston, United States");
    expect(html).toContain("DataRobot");
    expect(html).toContain("Greenhouse");
    expect(html).toContain("today");
  });

  it("does not stop at forty openings", () => {
    const many = Array.from({ length: 66 }, (_, i) =>
      posting({ title: `Engineer ${i}`, external_id: String(i), source: "ats", ats_provider: "greenhouse", url: `https://boards.greenhouse.io/x/jobs/${i}` }));
    const out = renderToStaticMarkup(<OpenRolesTable postings={many} companyName="Dragos" />);
    expect(out.match(/<tr>/g)).toHaveLength(67);
    expect(out).toContain("Engineer 65");
  });

  it("links a role research reported once the careers page gave its own address, and keeps its place", () => {
    const confirmed = [
      posting({ title: "Backend Engineer", location: "Vietnam", external_id: "link:77", url: "https://careers.acme.com/jobs/1234-backend-engineer",
        raw: { _csg_validation: { discovered_via: "research_stage", listing_url: "https://careers.acme.com/jobs" } } as Posting["raw"] }),
      posting({ title: "Support Specialist", location: null, external_id: "entry:5", url: "https://careers.acme.com/jobs",
        raw: { _csg_validation: { discovered_via: "research_stage" } } as Posting["raw"] }),
    ];
    const out = renderToStaticMarkup(<OpenRolesTable postings={confirmed} companyName="Acme" />);
    expect(postingUrlKind(confirmed[0] as PostingLike)).toBe("job");
    expect(postingUrlKind(confirmed[1] as PostingLike)).toBe("listing");
    expect(out).toContain('href="https://careers.acme.com/jobs/1234-backend-engineer" target="_blank" rel="noreferrer" class="job-title-link"');
    expect(out).toContain("Vietnam");
    expect(out.match(/Listing page/g)).toHaveLength(1);                 // only the entry with no address of its own
  });

  it("keeps two openings that share a title and an address as two rows", () => {
    const twins = [posting({ external_id: "link:a" }), posting({ external_id: "link:b" })];
    expect(renderToStaticMarkup(<OpenRolesTable postings={twins} companyName="X" />).match(/<tr>/g)).toHaveLength(3);
  });
});

describe("where the pages use it", () => {
  const RAW = import.meta.glob<string>("./**/*.{ts,tsx}", { query: "?raw", import: "default", eager: true });
  const read = (path: string) => RAW[path] ?? "";
  it("the company page, the list, the drawer and saved lists all name the source", () => {
    expect(read("./pages/research/CompanyDetail.tsx")).toMatch(/<AtsBadge provider=\{company\.ats_provider\} method=\{company\.job_discovery_method\}/);
    expect(read("./pages/research/CompanyDetail.tsx")).toContain("<OpenRolesTable");
    expect(read("./pages/research/Companies.tsx")).toMatch(/<AtsBadge provider=\{info\.getValue\(\)\} method=\{row\.job_discovery_method\}/);
    expect(read("./components/CompanyDrawer.tsx")).toContain("method={detail.company.job_discovery_method}");
    expect(read("./pages/research/SavedLists.tsx")).toContain("job_discovery_method");
  });
});
