# Snapshot privacy rules (`snapshot-privacy-v1`)

Snapshots are permanent, so these rules apply to every capture (backfill, research,
scoring, rescore, pre-overwrite), not only to the backfill. They change only the
copy: no live table, contact records included, is modified. Implemented in
`csg/snapshots.py`.

## Never in a snapshot

| Item | Rule |
|---|---|
| the `contacts` table | never copied; read only to know what to exclude. If it cannot be read, nothing is captured |
| decision makers from Hunter | whole record removed: name, title, persona, email, Hunter outcome and id |
| evidence sourced from Hunter | whole entry removed |
| a contact's full name in any text | replaced with `[contact removed]`, unless the same person has a retained public record |
| a contact's profile link | removed, source fields included |
| email addresses | replaced with `[email removed]` |
| phone numbers (`tel:` links and phone-shaped numbers with separators) | replaced with `[phone removed]` |
| personal LinkedIn profile links in text | replaced with `[profile link removed]` |

## Publicly sourced people

A person record is retained only when all of these hold:

1. it has a name;
2. its role is executive or hiring leadership: chief and C-level titles, founder,
   president, chair, VP, head, director, general manager, partner, officer,
   talent, recruiting, people, human resources, procurement;
3. it has a public source URL, its own or that of the record around it.

A retained record keeps its role, source URL and the evidence provenance it was
stored with (source name, tier, confidence, retrieval time, excerpt). A record
that fails is removed together with its evidence entry. Names listed without a
role are removed.

A decision maker that did not come from Hunter is retained only if public evidence
it references names that person; the evidence URLs are stored with it.

A person who is both a contact and a publicly sourced executive keeps the public
record only; nothing from the contact record goes with it.

Each snapshot states what was done (`company._privacy`: rules version and counts).
The build fails, and nothing is written, if any contact email, retained-excluded
name or contact profile link is still present afterwards.

## Limits

- Names inside public free text (excerpts, descriptions) are not detected unless
  they belong to a stored contact. A public page naming a non-executive can
  therefore keep that name in an excerpt.
- Contact names are matched as full names; a first or last name alone is not.
- A contact found after a snapshot was taken cannot be removed from it. It could
  only be there if it was already in public research.
- A source URL is kept as provenance even if the address itself contains a name.
