import type { CompanyDetail } from "../agents/research";
import { Icon } from "./ui";

interface Props {
  website: string | null;
  websiteTitle?: string;
  careersUrl: string | null;
  outcomes: CompanyDetail["company"]["research_outcomes"];
}

const sameLink = (a: string, b: string) => a.replace(/\/+$/, "") === b.replace(/\/+$/, "");

/** The company's links in the header of its research details. */
export function CompanyLinks({ website, websiteTitle, careersUrl, outcomes }: Props) {
  // Research keeps the Oracle board apart from the careers link (research_outcomes._oracle_board).
  const saved = outcomes?._oracle_board?.url;
  const oracle = typeof saved === "string" && saved.startsWith("https://") ? saved : null;
  // With no careers page of its own, the careers link is the board itself: show it once, as the board.
  const careers = careersUrl && !(oracle && sameLink(careersUrl, oracle)) ? careersUrl : null;

  if (!website && !careers && !oracle) return null;
  return (
    <div className="detail-links">
      {website && (
        <a href={website} target="_blank" rel="noreferrer" title={websiteTitle}>
          <Icon name="link" size={14} /> Official website
        </a>
      )}
      {careers && (
        <a href={careers} target="_blank" rel="noreferrer" title={careers}>
          <Icon name="link" size={14} /> Company Careers Page
        </a>
      )}
      {oracle && (
        <a href={oracle} target="_blank" rel="noreferrer" title={oracle}>
          <Icon name="link" size={14} /> Oracle Job Board
        </a>
      )}
    </div>
  );
}
