import {
  createColumnHelper,
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type SortingState,
} from "@tanstack/react-table";
import { useMemo } from "react";
import type { ImportedProspect } from "../agents/outreach";
import { Avatar, Icon, ScorePill, TableRowsSkeleton } from "./ui";
import { AssessmentSummary } from "./ResearchAssessment";

const columnHelper = createColumnHelper<ImportedProspect>();

export function makeColumns(
  runLabels: Map<string, string>, onDelete: (row: ImportedProspect) => void,
  onContacts?: (row: ImportedProspect) => void,
) {
  return [
  columnHelper.accessor((r) => r.name || r.research_domain, {
    id: "company",
    header: "Company",
    cell: (info) => {
      const row = info.row.original;
      const runCount = row.research_run_ids?.length ?? 0;
      return (
        <div className="cell-company">
          <Avatar name={row.name || row.research_domain} size="sm" />
          <div className="cell-company-text">
            <div className="cell-company-name">
              {row.name || row.research_domain}
              {runCount > 1 && (
                <span
                  className="run-count-badge"
                  title={`Imported from ${runCount} research runs: ${row.research_run_ids
                    .map((id) => runLabels.get(id) || id)
                    .join(", ")}`}
                >
                  in {runCount} runs
                </span>
              )}
            </div>
            <div className="cell-company-domain">{row.research_domain}</div>
          </div>
        </div>
      );
    },
  }),
  columnHelper.accessor("tier", {
    header: "Tier",
    cell: (info) => (info.getValue() ? <span className={`tier-badge tier-${info.getValue()}`}>{info.getValue()}</span> : <span className="cell-muted">—</span>),
  }),
  columnHelper.accessor("score", {
    header: "Score",
    cell: (info) => {
      const v = info.getValue();
      return v != null ? <ScorePill score={v} /> : <span className="cell-muted">—</span>;
    },
  }),
  columnHelper.accessor("industry", {
    header: "Industry",
    cell: (info) => <span className="cell-muted">{info.getValue() || "—"}</span>,
  }),
  columnHelper.display({
    id: "assessment",
    header: "Targeting",
    cell: (info) => <AssessmentSummary assessment={info.row.original.raw_prospect?.research_assessment} />,
  }),
  columnHelper.accessor("contact_name", {
    header: "Contact",
    cell: (info) => {
      const row = info.row.original;
      return row.contact_email ? (
        <div className="prospect-contact">
          <div className="prospect-contact-name">{row.contact_name || row.contact_email}</div>
          {row.contact_position && <div className="prospect-contact-role">{row.contact_position}</div>}
          <div className="prospect-contact-email">{row.contact_email}</div>
        </div>
      ) : (
        <span className="cell-muted">Contact needed</span>
      );
    },
  }),
  columnHelper.display({
    id: "pain",
    header: "Qualified",
    cell: (info) => {
      const row = info.row.original;
      if (row.pain_summary) {
        return (
          <span className="tier-badge tier-A">
            <Icon name="sparkle" size={12} /> yes
          </span>
        );
      }
      if (row.qualification_failed) {
        return (
          <span
            className="tier-badge tier-D"
            title="AI qualification failed after retries in the Research Agent -- not silently marked complete. Retry it from the company's profile in Research, then re-import here."
          >
            <Icon name="info" size={12} /> failed
          </span>
        );
      }
      return <span className="cell-muted">—</span>;
    },
  }),
  columnHelper.display({
    id: "actions",
    header: "",
    cell: (info) => {
      const row = info.row.original;
      return (
        <div className="row-actions">
          {onContacts && (
            <button
              type="button"
              className="contacts-btn"
              aria-label={`Contacts for ${row.name || row.research_domain}`}
              title="Manage this company's contacts"
              onClick={() => onContacts(row)}
            >
              <Icon name="users" size={16} />
            </button>
          )}
          <button
            type="button"
            className="delete-btn"
            aria-label={`Delete ${row.name || row.research_domain}`}
            title="Delete prospect"
            onClick={() => onDelete(row)}
          >
            <Icon name="trash" size={16} />
          </button>
        </div>
      );
    },
  }),
  ];
}


interface Props {
  prospects: ImportedProspect[];
  loading: boolean;
  runLabels: Map<string, string>;
  sorting: SortingState;
  onSortingChange: (next: SortingState | ((prev: SortingState) => SortingState)) => void;
  onDelete: (row: ImportedProspect) => void;
  /** Open the company's contact manager (found and typed-in contacts, the default). */
  onContacts?: (row: ImportedProspect) => void;
}

/** The Prospects table. Every column has a width of its own and wraps inside it (see `.data-table--prospects`),
 *  so the targeting pills never sit on top of the contact; each row ends with its Delete action. */
export function ProspectsTable({ prospects, loading, runLabels, sorting, onSortingChange, onDelete, onContacts }: Props) {
  const columns = useMemo(() => makeColumns(runLabels, onDelete, onContacts), [runLabels, onDelete, onContacts]);
  const table = useReactTable({
    data: prospects,
    columns,
    state: { sorting },
    onSortingChange,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });
  return (
    <div className="table-scroll">
      <table className="data-table data-table--prospects">
        <thead>
          {table.getHeaderGroups().map((hg) => (
            <tr key={hg.id}>
              {hg.headers.map((header) => (
                <th key={header.id} data-col={header.column.id} onClick={header.column.getToggleSortingHandler()}>
                  <span className="th-inner">{flexRender(header.column.columnDef.header, header.getContext())}</span>
                </th>
              ))}
            </tr>
          ))}
        </thead>
        <tbody>
          {loading ? (
            <TableRowsSkeleton columns={columns.length} />
          ) : (
            table.getRowModel().rows.map((row) => (
              <tr key={row.id}>
                {row.getVisibleCells().map((cell) => (
                  <td key={cell.id} data-col={cell.column.id}>{flexRender(cell.column.columnDef.cell, cell.getContext())}</td>
                ))}
              </tr>
            ))
          )}
        </tbody>
      </table>
    </div>
  );
}
