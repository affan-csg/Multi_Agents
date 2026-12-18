import { useMemo, useState } from "react";
import {
  createColumnHelper,
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type SortingState,
} from "@tanstack/react-table";
import type { CompanyFilter, ScoredCompany } from "../../agents/research";
import { ATS_UNKNOWN_TITLE, UNCONFIRMED_JOBS_HINT, reasonChip } from "../../jobDiscovery";
import { AtsBadge, Avatar, EmptyState, Icon, ScorePill, StatCard, TableRowsSkeleton, relativeTime } from "../../components/ui";
import {
  AssessmentSummary,
} from "../../components/ResearchAssessment";
import {
  AssessmentFilterControls,
} from "../../components/ResearchAssessmentFilters";
import {
  EMPTY_ASSESSMENT_FILTERS,
  matchesAssessmentFilters,
  type AssessmentFilters,
} from "../../components/assessmentFilterLogic";

const columnHelper = createColumnHelper<ScoredCompany>();

function metric(row: ScoredCompany, key: string): unknown {
  return (row.metrics as Record<string, unknown>)?.[key];
}

interface TableMeta {
  savedDomains: Set<string>;
  onToggleSave: (domain: string) => void;
  onDelete: (row: ScoredCompany) => void;
}

const columns = [
  columnHelper.accessor((r) => r.name || r.domain, {
    id: "company",
    header: "Company",
    cell: (info) => {
      const row = info.row.original;
      return (
        <div className="cell-company">
          <Avatar name={row.name || row.domain} size="sm" />
          <div>
            <div className="cell-company-name">{row.name || row.domain}{row.needs_contact && <span className="run-badge cell-company-badge" title="No usable contact email yet. It still goes to Outreach and waits in Manual Review for a contact (found with Find contacts, or added by hand).">Contact needed</span>}{row.existing_match && <span className="run-badge cell-company-badge" title={`Already exists${row.matched_from_run ? ` (from ${row.matched_from_run})` : ""} — not added again`}>Already exists</span>}</div>
            <div className="cell-company-domain">{row.domain}</div>
          </div>
        </div>
      );
    },
  }),
  columnHelper.accessor("industry", {
    header: "Industry",
    cell: (info) => <span className="cell-muted">{info.getValue() || "—"}</span>,
  }),
  columnHelper.accessor("ats_provider", {
    header: "Job source",
    cell: (info) => {
      const row = info.row.original;
      if (!info.getValue() && row.hiring_signal === "unknown") {
        const reason = row.job_source_reason?.ats;
        if (reason) {
          const chip = reasonChip(reason);
          return (
            <span className="cell-muted" title={chip.title} data-reason={reason.code}>
              {chip.label}
            </span>
          );
        }
        return (
          <span className="cell-muted" title={ATS_UNKNOWN_TITLE}>
            unknown
          </span>
        );
      }
      return <AtsBadge provider={info.getValue()} method={row.job_discovery_method} />;
    },
  }),
  columnHelper.accessor((r) => metric(r, "req_count") ?? 0, {
    id: "req_count",
    header: "Open roles",
    cell: (info) => {
      const v = info.getValue();
      const row = info.row.original;
      if (typeof v === "number" && v > 0) return v;
      if (row.hiring_signal === "unknown") {
        const reason = row.job_source_reason?.jobs;
        if (reason) {
          const chip = reasonChip(reason, { jobs: true });
          return (
            <span className="cell-muted" title={chip.title} data-reason={reason.code}>
              {chip.label}
            </span>
          );
        }
        return (
          <span
            className="cell-muted"
            title={UNCONFIRMED_JOBS_HINT}
          >
            unknown
          </span>
        );
      }
      return (
        <span
          className="cell-muted"
          title={row.hiring_signal === "none"
            ? "Confirmed: a source of the company's own was read and lists no open roles."
            : "No verified open role is counted for this company."}
        >
          0
        </span>
      );
    },
  }),
  columnHelper.accessor("score", {
    header: "ICP score",
    cell: (info) => <ScorePill score={info.getValue()} />,
  }),
  columnHelper.accessor("tier", {
    header: "Tier",
    cell: (info) => <span className={`tier-badge tier-${info.getValue()}`}>{info.getValue()}</span>,
  }),
  columnHelper.display({
    id: "assessment",
    header: "Targeting",
    cell: (info) => <AssessmentSummary assessment={info.row.original.research_assessment} />,
  }),
  columnHelper.accessor("scored_at", {
    header: "Scored",
    cell: (info) => <span className="cell-muted">{relativeTime(info.getValue())}</span>,
  }),
  columnHelper.display({
    id: "saved",
    header: "",
    cell: (info) => {
      const { savedDomains, onToggleSave, onDelete } = info.table.options.meta as TableMeta;
      const domain = info.row.original.domain;
      const isSaved = savedDomains.has(domain);
      return (
        <div className="row-actions">
          <button
            type="button"
            className={`save-btn${isSaved ? " save-btn--on" : ""}`}
            aria-label={isSaved ? "Remove from saved" : "Save company"}
            title={isSaved ? "Remove from saved" : "Save company"}
            onClick={(e) => {
              e.stopPropagation();
              onToggleSave(domain);
            }}
          >
            <Icon name="bookmark" size={16} />
          </button>
          <button
            type="button"
            className="delete-btn"
            aria-label={`Delete ${info.row.original.name || domain}`}
            title="Delete company"
            onClick={(e) => {
              e.stopPropagation();
              onDelete(info.row.original);
            }}
          >
            <Icon name="trash" size={16} />
          </button>
        </div>
      );
    },
  }),
];

interface Props {
  rows: ScoredCompany[];
  loading: boolean;
  hasRun: boolean;
  filter: CompanyFilter;
  selectedDomain: string | null;
  savedDomains: Set<string>;
  onFilterChange: (f: CompanyFilter) => void;
  onSelect: (domain: string) => void;
  onToggleSave: (domain: string) => void;
  onDelete: (row: ScoredCompany) => void;
  onNewRun: () => void;
}

export function Companies({
  rows,
  loading,
  hasRun,
  filter,
  selectedDomain,
  savedDomains,
  onFilterChange,
  onSelect,
  onToggleSave,
  onDelete,
  onNewRun,
}: Props) {
  const [sorting, setSorting] = useState<SortingState>([{ id: "score", desc: true }]);
  const [showFilters, setShowFilters] = useState(false);
  const [assessmentFilters, setAssessmentFilters] = useState<AssessmentFilters>(EMPTY_ASSESSMENT_FILTERS);
  const filteredRows = useMemo(
    () => rows.filter((row) => matchesAssessmentFilters(row.research_assessment, assessmentFilters)),
    [rows, assessmentFilters],
  );

  const table = useReactTable({
    data: filteredRows,
    columns,
    state: { sorting },
    onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
    meta: { savedDomains, onToggleSave, onDelete } satisfies TableMeta,
  });

  const assessmentFiltersActive = JSON.stringify(assessmentFilters) !== JSON.stringify(EMPTY_ASSESSMENT_FILTERS);
  const activeFilterCount =
    [filter.tier, filter.state, filter.industry].filter(Boolean).length
    + (filter.min_score !== undefined && filter.min_score !== null ? 1 : 0)
    + (assessmentFiltersActive ? 1 : 0);
  const clearFilters = () => {
    onFilterChange({ ...filter, tier: undefined, min_score: undefined, state: undefined, industry: undefined });
    setAssessmentFilters(EMPTY_ASSESSMENT_FILTERS);
  };

  const stats = useMemo(() => {
    const hiring = rows.filter((r) => {
      const n = metric(r, "req_count");
      return typeof n === "number" && n > 0;
    }).length;
    return {
      screened: rows.length,
      hiring,
      tierA: rows.filter((r) => r.tier === "A").length,
      tierB: rows.filter((r) => r.tier === "B").length,
    };
  }, [rows]);

  return (
    <>
      <div className="page-head">
        <div className="page-head-text">
          <p className="breadcrumb">Research Agent / <span>Companies</span></p>
          <h1>Companies</h1>
          <p>Explore and track companies in your research pipeline.</p>
        </div>
        <div className="page-head-actions">
          <div className="search-wrap">
            <Icon name="search" size={16} />
            <input
              value={filter.keyword || ""}
              onChange={(e) => onFilterChange({ ...filter, keyword: e.target.value || undefined })}
              placeholder="Search job titles or descriptions…"
            />
            {filter.keyword && (
              <button
                type="button"
                className="search-wrap-clear"
                aria-label="Clear search"
                onClick={() => onFilterChange({ ...filter, keyword: undefined })}
              >
                <Icon name="close" size={13} />
              </button>
            )}
          </div>
          <button
            type="button"
            className={activeFilterCount > 0 ? "filters-toggle filters-toggle--active" : "filters-toggle"}
            aria-expanded={showFilters}
            onClick={() => setShowFilters((v) => !v)}
          >
            <Icon name="filter" size={15} />
            Filters
            {activeFilterCount > 0 && <span className="filters-toggle-count" aria-label={`${activeFilterCount} active`}>{activeFilterCount}</span>}
          </button>
        </div>
      </div>

      <div className="stat-grid">
        <StatCard icon="building" tone="accent" value={stats.screened.toLocaleString()} label="Screened" />
        <StatCard icon="users" tone="mint" value={stats.hiring.toLocaleString()} label="Hiring now" />
        <StatCard icon="star" tone="violet" value={stats.tierA.toLocaleString()} label="Tier A" />
        <StatCard icon="tag" tone="amber" value={stats.tierB.toLocaleString()} label="Tier B" />
      </div>

      {showFilters && (
        <div className="card filters-card">
          <div className="field-row">
            <div className="field-group">
              <label>Tier</label>
              <select
                value={filter.tier || ""}
                onChange={(e) => onFilterChange({ ...filter, tier: e.target.value || undefined })}
              >
                <option value="">All tiers</option>
                {["A", "B", "C", "D"].map((t) => (
                  <option key={t} value={t}>
                    Tier {t}
                  </option>
                ))}
              </select>
            </div>
            <div className="field-group">
              <label>Min score</label>
              <input
                type="number"
                value={filter.min_score ?? ""}
                onChange={(e) =>
                  onFilterChange({ ...filter, min_score: e.target.value ? Number(e.target.value) : undefined })
                }
                placeholder="0"
              />
            </div>
            <div className="field-group">
              <label>State</label>
              <input
                value={filter.state || ""}
                onChange={(e) => onFilterChange({ ...filter, state: e.target.value || undefined })}
                placeholder="e.g. CA"
              />
            </div>
            <div className="field-group">
              <label>Industry contains</label>
              <input
                value={filter.industry || ""}
                onChange={(e) => onFilterChange({ ...filter, industry: e.target.value || undefined })}
                placeholder="e.g. Healthcare"
              />
            </div>
          </div>
          <AssessmentFilterControls filters={assessmentFilters} onChange={setAssessmentFilters} />
        </div>
      )}

      {hasRun && !loading && (
        <div className="results-bar" role="status">
          <span>
            Showing <strong>{filteredRows.length.toLocaleString()}</strong>
            {filteredRows.length !== rows.length && <> of <strong>{rows.length.toLocaleString()}</strong></>} companies
          </span>
          {activeFilterCount > 0 && (
            <button type="button" className="ghost results-bar-clear" onClick={clearFilters}>
              <Icon name="close" size={12} />
              Clear filters
            </button>
          )}
        </div>
      )}

      <div className="table-card">
        {!hasRun ? (
          <EmptyState icon="play" message="No completed run yet — start a research run to see companies." />
        ) : !loading && filteredRows.length === 0 ? (
          <EmptyState icon="search" message="No companies match these filters." />
        ) : (
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                {table.getHeaderGroups().map((hg) => (
                  <tr key={hg.id}>
                    {hg.headers.map((header) => {
                      const sorted = header.column.getIsSorted();
                      return (
                        <th
                          key={header.id}
                          onClick={header.column.getToggleSortingHandler()}
                          aria-sort={sorted === "asc" ? "ascending" : sorted === "desc" ? "descending" : undefined}
                        >
                          <span className="th-inner">
                            {flexRender(header.column.columnDef.header, header.getContext())}
                            <span className={`sort-caret${sorted ? " sort-caret--active" : ""}`}>
                              <Icon name={sorted === "asc" ? "chevronDown" : "chevronDown"} size={12} />
                            </span>
                          </span>
                        </th>
                      );
                    })}
                  </tr>
                ))}
              </thead>
              <tbody>
                {loading ? (
                  <TableRowsSkeleton columns={columns.length} />
                ) : (
                  table.getRowModel().rows.map((row) => (
                    <tr
                      key={row.id}
                      onClick={() => onSelect(row.original.domain)}
                      className={row.original.domain === selectedDomain ? "row--selected" : ""}
                      tabIndex={0}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && e.target === e.currentTarget) onSelect(row.original.domain);
                      }}
                    >
                      {row.getVisibleCells().map((cell) => (
                        <td key={cell.id}>{flexRender(cell.column.columnDef.cell, cell.getContext())}</td>
                      ))}
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {!hasRun && (
        <div className="empty-actions">
          <button type="button" className="primary" onClick={onNewRun}>
            <Icon name="plus" size={15} />
            New research run
          </button>
        </div>
      )}
    </>
  );
}
