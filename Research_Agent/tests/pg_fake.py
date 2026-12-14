"""An in-memory PostgREST stand-in that behaves like the real one where paging matters.

Unlike the small per-file fakes, this one enforces a server row cap (`db-max-rows`),
honours `order`, `limit`, `offset` and the `eq.`, `neq.`, `gt.` and `in.` filters,
and applies the cap AFTER ordering, so code that assumes one select returns
everything, or that a short page means the end, fails here as it would in production.
Nothing here touches a network or a database.
"""

from __future__ import annotations

import threading
from typing import Any, Optional

KEYS: dict[str, tuple[str, ...]] = {
    "companies": ("domain",),
    "scores": ("domain", "run_id"),
    "runs": ("run_id",),
    "run_company_matches": ("run_id", "domain"),
    "discovery_sources": ("domain", "provider_name"),
    "qualifications": ("domain", "run_id"),
    "qualification_attempts": ("domain", "run_id"),
    "suppression": ("domain",),
    "saved_companies": ("domain",),
    "agent_jobs": ("job_id",),
    "agent_job_checkpoints": ("job_id", "checkpoint_key"),
}


class FakeConn:
    def __init__(self, row_cap: Optional[int] = None) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.lock = threading.Lock()
        self.row_cap = row_cap          # None = unlimited, like a project with a huge db-max-rows
        self.selects: list[tuple[str, dict[str, Any]]] = []   # every select issued, for assertions

    def _key(self, table, row):
        return tuple(row.get(k) for k in KEYS.get(table, ("domain",)))

    def upsert(self, table, rows, on_conflict=""):
        with self.lock:
            store = self.tables.setdefault(table, [])
            for row in rows:
                for i, e in enumerate(store):
                    if self._key(table, e) == self._key(table, row):
                        store[i] = dict(row)
                        break
                else:
                    store.append(dict(row))
        return rows

    def insert_if_absent(self, table, rows, on_conflict=""):
        inserted = []
        with self.lock:
            store = self.tables.setdefault(table, [])
            for row in rows:
                if not any(self._key(table, e) == self._key(table, row) for e in store):
                    store.append(dict(row))
                    inserted.append(row)
        return inserted

    def add(self, table: str, *rows: dict[str, Any]) -> None:
        """Seed rows directly (no conflict handling)."""
        self.tables.setdefault(table, []).extend(dict(r) for r in rows)

    def _filter(self, table, filters):
        rows = self.tables.get(table, [])
        for field, expr in filters.items():
            if expr.startswith("eq."):
                rows = [r for r in rows if str(r.get(field)) == expr[3:]]
            elif expr.startswith("neq."):
                rows = [r for r in rows if str(r.get(field)) != expr[4:]]
            elif expr.startswith("gt."):
                rows = [r for r in rows if r.get(field) is not None and str(r.get(field)) > expr[3:]]
            elif expr.startswith("in."):
                wanted = set(expr[4:-1].split(","))
                rows = [r for r in rows if str(r.get(field)) in wanted]
            else:
                raise AssertionError(f"pg_fake: unsupported filter {field}={expr}")
        return rows

    def select(self, table, select="*", limit=None, order=None, offset=0, **filters):
        self.selects.append((table, {"select": select, "limit": limit, "order": order,
                                     "offset": offset, **filters}))
        rows = list(self._filter(table, filters))
        if order:
            for spec in reversed(order.split(",")):
                column, _, direction = spec.partition(".")
                rows.sort(key=lambda r, c=column: (r.get(c) is None, str(r.get(c))),
                          reverse=direction == "desc")
        rows = rows[offset:]
        if limit:
            rows = rows[:limit]
        if self.row_cap:
            rows = rows[:self.row_cap]
        return [self._project(r, select) for r in rows]

    @staticmethod
    def _project(row, select):
        """The whole row, plus each `alias:column->key->key` PostgREST JSON-path column the
        select asks for (null where the path is absent), as the real server returns it."""
        out = dict(row)
        for part in (select or "").split(","):
            alias, colon, path = part.partition(":")
            if not colon or "->" not in path:
                continue
            column, *keys = path.split("->")
            value = row.get(column)
            for key in keys:
                value = value.get(key) if isinstance(value, dict) else None
            out[alias.strip()] = value
        return out

    def update(self, table, values, **filters):
        for r in self._filter(table, filters):
            r.update(values)

    def delete(self, table, **filters):
        gone = self._filter(table, filters)
        self.tables[table] = [r for r in self.tables.get(table, []) if r not in gone]

    def commit(self): ...
    def close(self): ...
