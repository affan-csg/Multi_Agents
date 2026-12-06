import { researchApi, type ReviewContacts } from "../agents/research";
import { useCachedFetch } from "../hooks/useCachedFetch";
import { ReviewContactList } from "./HandoffStatus";
import { EmptyState } from "./ui";

/** Why contacts are withheld, with the stored contacts listed for review. */
export function HeldContacts({ runId, domain, message }: { runId: string; domain: string; message: string }) {
  const { data, error } = useCachedFetch<ReviewContacts>(
    `company-detail:${runId}:${domain}:review`,
    () => researchApi.reviewContacts(runId, domain),
  );
  return (
    <>
      <EmptyState icon="users" message={message} />
      {error ? <p className="error-text">Could not load the contacts for review.</p> : null}
      {data ? <ReviewContactList review={data} /> : null}
    </>
  );
}
