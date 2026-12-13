import type { CompanyDetail } from "../agents/research";
import { postingSourceLabel, postingUrlKind } from "../jobDiscovery";
import { Icon, relativeTime } from "./ui";

type Posting = CompanyDetail["postings"][number];

/**
 * Every verified opening of a company, whatever source found it. A title is a link only when its
 * address is the opening's own page; an address that only lists openings is labelled "Listing page"
 * and never offered as the job. The source says where each opening was actually found.
 */
export function OpenRolesTable({ postings, companyName }: { postings: Posting[]; companyName: string }) {
  return (
    <div className="table-scroll">
      <table className="mini-table">
        <thead>
          <tr>
            <th>Title</th>
            <th>Location</th>
            <th>Department</th>
            <th>Posted</th>
            <th>Source</th>
            <th>Practice Area</th>
            <th>Delivery</th>
            <th>Link</th>
          </tr>
        </thead>
        <tbody>
          {postings.map((p, index) => {
            const kind = postingUrlKind(p);
            return (
              <tr key={`${p.external_id}-${index}`}>
                <td style={{ fontWeight: 550 }}>
                  {kind === "job" && p.url ? (
                    <a href={p.url} target="_blank" rel="noreferrer" className="job-title-link" title={`Open this job at ${companyName}`}>
                      {p.title}
                    </a>
                  ) : (
                    p.title
                  )}
                  <div className="cell-muted" style={{ fontWeight: 400, fontSize: 12 }}>{companyName}</div>
                </td>
                <td className="cell-muted">
                  {p.location ? (
                    <span className="meta-chip">
                      <Icon name="pin" size={13} />
                      {p.location}
                    </span>
                  ) : (
                    "—"
                  )}
                </td>
                <td className="cell-muted">{p.department || "—"}</td>
                <td className="cell-muted">{relativeTime(p.posted_at)}</td>
                <td className="cell-muted" title="Where this opening was found">{postingSourceLabel(p)}</td>
                <td className="cell-muted">{p.practice_area || "—"}</td>
                <td className="cell-muted">{p.delivery_fit ? <span className="meta-chip">{p.delivery_fit}</span> : "—"}</td>
                <td>
                  {p.url && kind === "job" && (
                    <a href={p.url} target="_blank" rel="noreferrer" style={{ color: "var(--text-faint)", display: "flex" }} title="Open this job">
                      <Icon name="chevronRight" size={15} />
                    </a>
                  )}
                  {p.url && kind === "listing" && (
                    <a href={p.url} target="_blank" rel="noreferrer" className="cell-muted"
                       title="This opening has no page of its own here: the link is the page that lists it, not the job.">
                      Listing page
                    </a>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
