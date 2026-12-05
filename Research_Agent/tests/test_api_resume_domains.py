"""Tests for the optional domain selector on POST /runs/{run_id}/resume.

A resume used to always mean "every stalled company in the run". It can now
carry `{"domains": [...]}` so a controlled 2-3 company validation can be run
without touching the rest of the run. These lock in:

* the no-body path is unchanged (same payload, same response keys, no key),
* subset validation (normalization, dedupe, stalled membership, 3-domain cap),
* the Idempotency-Key contract (replay vs payload-mismatch conflict),
* DB-backed overlap protection (reserve -> arbitrate -> promote; the worker
  never sees a `reserving` row, and a lost arbitration leaves nothing queued),
* checkpoint isolation: a scoped job can only ever address its own job-scoped
  `enrich:<domain>` keys, so sibling companies are unreachable from it.

Same TestClient + monkeypatched db style as test_api_qualify.py: no Supabase,
no provider calls, no background threads.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from csg import api, jobs

RUN = "disc-2da2cb74f4f44be8abfb08cc7f620d78"
STALLED = [
    "apptega.com", "bark.us", "callrail.com", "cyble.com", "evidentid.com",
    "fullstory.com", "onetrust.com", "pindrop.com", "securends.com", "verusen.com",
]


# ---------------------------------------------------------------------------
# Minimal PostgREST-shaped fake: eq./in./gt./gte./lt. filters, limit, order,
# unique-column ON CONFLICT DO NOTHING, and conditional updates.
# ---------------------------------------------------------------------------

def _ts(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


# PostgREST's answer when the admission function is not installed (pre-015
# database). Raising this from the fake exercises the fallback path.
_NO_ADMISSION_FUNCTION = api.db.SupabaseError(
    "POST http://x/rest/v1/rpc/enqueue_resume_job -> 404: "
    '{"code":"PGRST202","message":"Could not find the function public.enqueue_resume_job"}'
)


class _FakeConn:
    def __init__(self, tables=None):
        self.tables = {name: [dict(row) for row in rows] for name, rows in (tables or {}).items()}
        self.closed = False
        self.rpc_error = None          # set to _NO_ADMISSION_FUNCTION for the fallback path
        self.rpc_result = None         # overrides the emulated admission function
        self.rpc_calls = []

    def rpc(self, function, payload):
        """In-memory stand-in for migrations/015 enqueue_resume_job."""
        self.rpc_calls.append((function, dict(payload)))
        if self.rpc_error is not None:
            raise self.rpc_error
        if self.rpc_result is not None:
            return self.rpc_result
        assert function == "enqueue_resume_job", function

        key = payload.get("p_idempotency_key")
        for row in self._rows("agent_jobs"):
            if key and row.get("idempotency_key") == key:
                return {"status": "existing", "job": dict(row)}

        wanted = set(payload["p_domains"])
        conflict = [
            row for row in self._rows("agent_jobs")
            if row.get("run_id") == payload["p_run_id"]
            and row.get("kind") == "discover"
            and row.get("status") in ("pending", "running", "quota_blocked")
            and wanted & set((row.get("request_payload") or {}).get("domains") or [])
        ]
        if conflict:
            return {
                "status": "conflict",
                "jobs": [{"job_id": row["job_id"], "status": row["status"],
                          "domains": (row.get("request_payload") or {}).get("domains") or []}
                         for row in conflict],
            }

        moment = datetime.now(timezone.utc).isoformat()
        row = {
            "job_id": payload["p_job_id"], "kind": "discover", "run_id": payload["p_run_id"],
            "status": "pending", "done": 0, "total": payload["p_total"],
            "request_payload": {"run_id": payload["p_run_id"], "domains": list(payload["p_domains"])},
            "idempotency_key": key, "created_at": moment, "updated_at": moment,
        }
        self._rows("agent_jobs").append(dict(row))
        return {"status": "queued", "job_id": row["job_id"]}

    def close(self):
        self.closed = True

    def _rows(self, table):
        return self.tables.setdefault(table, [])

    @staticmethod
    def _matches(row, filters):
        for key, expected in filters.items():
            if not isinstance(expected, str):
                continue
            actual = row.get(key)
            if key.endswith("_at") or key in ("lease_until", "quota_blocked_until"):
                left, right = _ts(actual), _ts(expected.split(".", 1)[1] if "." in expected else expected)
                if left is not None and right is not None:
                    actual, expected = left, right
            if expected.startswith("eq."):
                if str(actual) != expected[3:]:
                    return False
            elif expected.startswith("neq."):
                if str(actual) == expected[4:]:
                    return False
            elif expected.startswith("in.("):
                if str(actual) not in expected[4:-1].split(","):
                    return False
            elif expected.startswith("gte."):
                if actual is None or not (actual >= expected[4:]):
                    return False
            elif expected.startswith("gt."):
                if actual is None or not (actual > expected[3:]):
                    return False
            elif expected.startswith("lt."):
                if actual is None or not (actual < expected[3:]):
                    return False
        return True

    def select(self, table, **params):
        limit = params.pop("limit", None)
        order = params.pop("order", None)
        params.pop("select", None)
        rows = [dict(row) for row in self._rows(table) if self._matches(row, params)]
        if order:
            field, _, direction = order.partition(".")
            rows.sort(key=lambda row: _ts(row.get(field)) or datetime.min.replace(tzinfo=timezone.utc),
                      reverse=direction == "desc")
        if limit:
            rows = rows[:int(limit)]
        return rows

    def insert_if_absent(self, table, rows, on_conflict):
        inserted = []
        existing_values = {row.get(on_conflict) for row in self._rows(table) if row.get(on_conflict)}
        for row in rows:
            key = row.get(on_conflict)
            if key and key in existing_values:
                continue
            self._rows(table).append(dict(row))
            inserted.append(dict(row))
            if key:
                existing_values.add(key)
        return inserted

    def update_returning(self, table, data, **filters):
        updated = []
        for row in self._rows(table):
            if self._matches(row, filters):
                row.update(data)
                updated.append(dict(row))
        return updated

    def update(self, table, data, **filters):
        self.update_returning(table, data, **filters)

    def delete(self, table, **filters):
        kept = [row for row in self._rows(table) if not self._matches(row, filters)]
        self.tables[table] = kept

    def upsert(self, table, rows, on_conflict):
        for row in rows:
            for existing in self._rows(table):
                if existing.get(on_conflict) == row.get(on_conflict):
                    existing.update(row)
                    break
            else:
                self._rows(table).append(dict(row))
        return rows


def _job(job_id, domains=None, *, status="running", kind="discover", age_seconds=0,
         run_id=RUN, idem=None) -> dict:
    moment = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    return {
        "job_id": job_id, "kind": kind, "run_id": run_id, "status": status,
        "done": 0, "total": len(domains or []),
        "request_payload": {"run_id": run_id, "domains": list(domains or [])},
        "idempotency_key": idem, "worker_id": None, "lease_until": None,
        "created_at": moment.isoformat(), "updated_at": moment.isoformat(),
    }


@pytest.fixture
def conn(monkeypatch):
    fake = _FakeConn({
        "runs": [{"run_id": RUN, "started_at": "2026-11-30T10:00:00+00:00", "label": "New Test"}],
        "agent_jobs": [],
        "agent_job_checkpoints": [],
    })
    monkeypatch.setattr(api.db, "connect", lambda *a, **kw: fake)
    monkeypatch.setattr(api.db, "stalled_companies", lambda _conn, _run_id: list(STALLED))
    # The route only writes the job row; the worker executes it in another
    # process, so nothing starts here (and _run_resume_job stays real for the
    # dispatch test below).
    return fake


@pytest.fixture
def client():
    with TestClient(api.app) as c:
        yield c


def _resume(client, body=None, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    if body is None:
        return client.post(f"/runs/{RUN}/resume", headers=headers)
    return client.post(f"/runs/{RUN}/resume", json=body, headers=headers)


# ---------------------------------------------------------------------------
# 1. No body: the existing contract, byte for byte
# ---------------------------------------------------------------------------

def test_default_resume_without_body_is_unchanged(conn, client):
    response = _resume(client)

    assert response.status_code == 200
    assert response.json().keys() == {"job_id", "run_id", "stalled_count"}
    assert response.json()["stalled_count"] == len(STALLED)

    row = conn.tables["agent_jobs"][-1]
    assert row["status"] == "pending"
    assert row["request_payload"] == {"run_id": RUN, "domains": STALLED}
    assert row["total"] == len(STALLED)
    assert row["idempotency_key"] is None


def test_default_resume_still_honours_an_optional_idempotency_key(conn, client):
    _resume(client, key="all-stalled-1")
    replay = _resume(client, key="all-stalled-1")

    assert replay.status_code == 200
    assert len(conn.tables["agent_jobs"]) == 1
    assert replay.json()["job_id"] == conn.tables["agent_jobs"][0]["job_id"]


# ---------------------------------------------------------------------------
# 2. Subset happy path
# ---------------------------------------------------------------------------

def test_subset_resume_queues_only_the_selected_domains(conn, client):
    response = _resume(client, {"domains": ["callrail.com", "bark.us"]}, key="subset-1")

    assert response.status_code == 200
    body = response.json()
    assert body["selected_domains"] == ["callrail.com", "bark.us"]
    assert body["stalled_count"] == len(STALLED)
    assert "idempotent_replay" not in body

    rows = conn.tables["agent_jobs"]
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"          # released to the worker
    assert rows[0]["request_payload"] == {"run_id": RUN, "domains": ["callrail.com", "bark.us"]}
    assert rows[0]["total"] == 2
    assert rows[0]["idempotency_key"] == "subset-1"


def test_subset_resume_leaves_no_row_in_the_reserving_state(conn, client):
    _resume(client, {"domains": ["callrail.com"]}, key="subset-reserve")

    statuses = [row["status"] for row in conn.tables["agent_jobs"]]
    assert statuses == ["pending"]


def test_subset_resume_normalizes_and_dedupes_domains(conn, client):
    """3 raw entries that collapse to 2 companies: the cap is on distinct work."""
    response = _resume(
        client,
        {"domains": ["HTTPS://WWW.CallRail.com/", "bark.us", "www.callrail.com"]},
        key="subset-normalize",
    )

    assert response.status_code == 200
    assert response.json()["selected_domains"] == ["callrail.com", "bark.us"]
    assert conn.tables["agent_jobs"][0]["request_payload"]["domains"] == ["callrail.com", "bark.us"]


# ---------------------------------------------------------------------------
# 3. Subset validation
# ---------------------------------------------------------------------------

def test_domain_outside_the_stalled_set_is_rejected(conn, client):
    response = _resume(client, {"domains": ["callrail.com", "nope.example"]}, key="subset-unknown")

    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "domains_not_stalled"
    assert response.json()["detail"]["domains"] == ["nope.example"]
    assert conn.tables["agent_jobs"] == []


def test_healthy_company_from_the_same_run_is_rejected(conn, client):
    """The selector may only narrow what the run's stalled set already allows."""
    response = _resume(client, {"domains": ["healthy.example"]}, key="subset-healthy")

    assert response.status_code == 400
    assert response.json()["detail"]["domains"] == ["healthy.example"]
    assert conn.tables["agent_jobs"] == []


def test_empty_domain_list_is_rejected(conn, client):
    response = _resume(client, {"domains": []}, key="subset-empty")

    assert response.status_code == 400
    assert "at least one" in response.json()["detail"]
    assert conn.tables["agent_jobs"] == []


def test_body_without_a_domain_key_is_rejected(conn, client):
    response = _resume(client, {}, key="subset-missing")

    assert response.status_code == 400
    assert "domains is required" in response.json()["detail"]


def test_blank_domain_is_rejected(conn, client):
    response = _resume(client, {"domains": ["   "]}, key="subset-blank")

    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_domains"


def test_more_than_three_domains_is_rejected(conn, client):
    response = _resume(
        client,
        {"domains": ["apptega.com", "bark.us", "callrail.com", "cyble.com"]},
        key="subset-four",
    )

    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "too_many_domains"
    assert response.json()["detail"]["max_domains"] == api.MAX_RESUME_DOMAINS == 3
    assert conn.tables["agent_jobs"] == []


def test_exactly_three_domains_is_allowed(conn, client):
    response = _resume(client, {"domains": ["apptega.com", "bark.us", "callrail.com"]}, key="subset-three")

    assert response.status_code == 200
    assert len(conn.tables["agent_jobs"][0]["request_payload"]["domains"]) == 3


def test_subset_without_idempotency_key_is_rejected(conn, client):
    response = _resume(client, {"domains": ["callrail.com"]})

    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "idempotency_key_required"
    assert conn.tables["agent_jobs"] == []


def test_unknown_run_is_404(conn, client):
    response = client.post("/runs/disc-missing/resume", json={"domains": ["callrail.com"]},
                           headers={"Idempotency-Key": "subset-404"})

    assert response.status_code == 404


def test_run_with_nothing_stalled_is_400(monkeypatch, conn, client):
    monkeypatch.setattr(api.db, "stalled_companies", lambda _conn, _run_id: [])

    response = client.post(f"/runs/{RUN}/resume", json={"domains": ["callrail.com"]},
                           headers={"Idempotency-Key": "subset-nothing"})

    assert response.status_code == 400
    assert conn.tables["agent_jobs"] == []


# ---------------------------------------------------------------------------
# 4. Idempotency-Key contract
# ---------------------------------------------------------------------------

def test_repeated_key_with_the_same_domains_replays_the_same_job(conn, client):
    first = _resume(client, {"domains": ["callrail.com", "bark.us"]}, key="subset-replay")
    second = _resume(client, {"domains": ["callrail.com", "bark.us"]}, key="subset-replay")

    assert first.status_code == second.status_code == 200
    assert second.json()["job_id"] == first.json()["job_id"]
    assert second.json()["idempotent_replay"] is True
    assert len(conn.tables["agent_jobs"]) == 1


def test_repeated_key_after_the_job_finished_is_still_a_replay(conn, client):
    """Same key + same request = same answer, even once the job is terminal."""
    first = _resume(client, {"domains": ["callrail.com"]}, key="subset-done")
    conn.tables["agent_jobs"][0]["status"] = "done"

    second = _resume(client, {"domains": ["callrail.com"]}, key="subset-done")

    assert second.status_code == 200
    assert second.json()["job_id"] == first.json()["job_id"]
    assert second.json()["idempotent_replay"] is True
    assert len(conn.tables["agent_jobs"]) == 1


def test_reused_key_with_a_different_company_set_conflicts(conn, client):
    _resume(client, {"domains": ["callrail.com"]}, key="subset-mismatch")

    response = _resume(client, {"domains": ["bark.us"]}, key="subset-mismatch")

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["error"] == "idempotency_key_conflict"
    assert detail["stored_domains"] == ["callrail.com"]
    assert detail["requested_domains"] == ["bark.us"]
    assert len(conn.tables["agent_jobs"]) == 1
    assert conn.tables["agent_jobs"][0]["request_payload"]["domains"] == ["callrail.com"]


def test_reused_key_from_another_run_conflicts(conn, client):
    conn.tables["agent_jobs"].append(_job("job-other", ["callrail.com"], status="cancelled",
                                          run_id="disc-other", idem="subset-other-run"))

    response = _resume(client, {"domains": ["callrail.com"]}, key="subset-other-run")

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "idempotency_key_conflict"
    assert len(conn.tables["agent_jobs"]) == 1


# ---------------------------------------------------------------------------
# 5. Overlap protection (reserve -> arbitrate -> promote)
# ---------------------------------------------------------------------------

def test_live_job_over_the_same_company_blocks_a_subset_resume(conn, client):
    conn.tables["agent_jobs"].append(_job("job-live", ["callrail.com"], status="running", age_seconds=30))

    response = _resume(client, {"domains": ["callrail.com", "bark.us"]}, key="subset-overlap")

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["error"] == "overlapping_job_live"
    assert detail["domains"] == ["callrail.com"]
    assert detail["jobs"][0]["job_id"] == "job-live"
    assert [row["job_id"] for row in conn.tables["agent_jobs"]] == ["job-live"]


@pytest.mark.parametrize("status", ["pending", "running", "quota_blocked"])
def test_every_live_status_blocks_overlap(conn, client, status):
    conn.tables["agent_jobs"].append(_job("job-live", ["bark.us"], status=status, age_seconds=5))

    response = _resume(client, {"domains": ["bark.us"]}, key=f"subset-{status}")

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "overlapping_job_live"


def test_disjoint_live_job_does_not_block(conn, client):
    conn.tables["agent_jobs"].append(_job("job-live", ["onetrust.com"], status="running"))

    response = _resume(client, {"domains": ["callrail.com", "bark.us"]}, key="subset-disjoint")

    assert response.status_code == 200
    assert len(conn.tables["agent_jobs"]) == 2


def test_finished_job_does_not_block(conn, client):
    for status in ("done", "error", "cancelled"):
        conn.tables["agent_jobs"].append(_job(f"job-{status}", ["bark.us"], status=status, age_seconds=600))

    response = _resume(client, {"domains": ["bark.us"]}, key="subset-finished")

    assert response.status_code == 200


def test_fresh_reservation_wins_the_race_when_its_id_sorts_lower(conn, client, monkeypatch):
    """Two requests mid-arbitration on the same companies: the older reservation
    (lower job_id) keeps the work, and the newcomer cancels itself rather than
    double-booking the run."""
    conn.rpc_error = _NO_ADMISSION_FUNCTION          # pre-015 database: fallback path
    conn.tables["agent_jobs"].append(_job("job-reserving", ["callrail.com"], status="reserving", age_seconds=1))
    _fix_our_job_id(monkeypatch, "zzz-newcomer")

    response = _resume(client, {"domains": ["callrail.com"]}, key="subset-race")

    assert response.status_code == 409
    assert response.json()["detail"]["jobs"][0]["status"] == "reserving"
    ours = [row for row in conn.tables["agent_jobs"] if row["idempotency_key"] == "subset-race"]
    assert [row["status"] for row in ours] == ["cancelled"]


def test_stale_reservation_does_not_block_forever(conn, client):
    """A request whose process died must not lock the run permanently."""
    conn.rpc_error = _NO_ADMISSION_FUNCTION
    stale = api._RESUME_RESERVATION_STALE_SECONDS + 60
    conn.tables["agent_jobs"].append(_job("job-crashed", ["callrail.com"], status="reserving", age_seconds=stale))

    response = _resume(client, {"domains": ["callrail.com"]}, key="subset-after-crash")

    assert response.status_code == 200


def test_lost_arbitration_cancels_the_reservation_and_queues_nothing(conn, client, monkeypatch):
    """The window between insert and promote: a job that appears late wins, and
    the row we reserved must end cancelled -- never pending, never reserving."""
    conn.rpc_error = _NO_ADMISSION_FUNCTION
    late_job = _job("job-late", ["bark.us"], status="running")
    calls = {"n": 0}
    original = api._resume_overlap

    def overlap_with_late_arrival(conn_, run_id, domains, *, exclude_job_id=None,
                                  include_reservations=True):
        calls["n"] += 1
        if calls["n"] == 1:                     # pre-insert check: nothing live yet
            return []
        conn_.tables["agent_jobs"].append(dict(late_job))
        return original(conn_, run_id, domains, exclude_job_id=exclude_job_id)

    monkeypatch.setattr(api, "_resume_overlap", overlap_with_late_arrival)

    response = _resume(client, {"domains": ["bark.us"]}, key="subset-late")

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "overlapping_job_live"
    ours = [row for row in conn.tables["agent_jobs"] if row["idempotency_key"] == "subset-late"]
    assert len(ours) == 1
    assert ours[0]["status"] == "cancelled"
    assert ours[0]["error"] == "Resume request lost arbitration before it was queued."


def test_non_discover_jobs_are_ignored_by_overlap_detection(conn, client):
    conn.tables["agent_jobs"].append(_job("job-qualify", ["bark.us"], status="running", kind="qualify"))

    response = _resume(client, {"domains": ["bark.us"]}, key="subset-qualify")

    assert response.status_code == 200


def test_reserving_rows_are_never_claimable_by_the_worker():
    """The whole arbitration relies on `reserving` being invisible to recovery."""
    row = _job("job-reserving", ["callrail.com"], status="reserving")
    row.update({"lease_until": None, "quota_blocked_until": None})
    fake = _FakeConn({"agent_jobs": [row]})

    assert jobs.recoverable(fake) == []


def test_create_defaults_to_pending_status():
    fake = _FakeConn({"agent_jobs": []})

    row = jobs.create(fake, kind="discover", run_id=RUN, payload={"run_id": RUN, "domains": ["a.com"]})

    assert row["status"] == "pending"
    assert fake.tables["agent_jobs"][0]["status"] == "pending"


# ---------------------------------------------------------------------------
# 5b. Two racers that both reserved before either arbitrated
# ---------------------------------------------------------------------------

class _FixedId:
    def __init__(self, value: str) -> None:
        self.value = value

    def __str__(self) -> str:
        return self.value


def _fix_our_job_id(monkeypatch, value: str) -> None:
    monkeypatch.setattr(jobs.uuid, "uuid4", lambda: _FixedId(value))


def test_racing_reservations_break_the_tie_on_the_lower_job_id(conn, client, monkeypatch):
    """Both requests inserted a reservation before either arbitrated, so each sees
    the other. A plain "any overlap loses" rule would make BOTH abort and leave
    nothing queued; the lower job_id must win and the other must cancel itself."""
    conn.rpc_error = _NO_ADMISSION_FUNCTION
    conn.tables["agent_jobs"].append(
        _job("aaa-other", ["bark.us"], status="reserving", age_seconds=1, idem="other-key")
    )
    _fix_our_job_id(monkeypatch, "zzz-ours")

    response = _resume(client, {"domains": ["bark.us"]}, key="subset-ours")

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "overlapping_job_live"
    assert response.json()["detail"]["jobs"][0]["job_id"] == "aaa-other"
    ours = [row for row in conn.tables["agent_jobs"] if row["idempotency_key"] == "subset-ours"]
    assert ours[0]["status"] == "cancelled"
    assert [row["status"] for row in conn.tables["agent_jobs"] if row["job_id"] == "aaa-other"] == ["reserving"]


def test_rival_inserted_during_the_settle_window_is_seen(conn, client, monkeypatch):
    """The gap that broke the tie-break: this request read the run before the
    rival's row existed. The settle wait is what lets the rival land first, so
    the tie-break can then decide for both of them."""
    conn.rpc_error = _NO_ADMISSION_FUNCTION

    def sleep_then_rival_inserts(_seconds):
        conn.tables["agent_jobs"].append(
            _job("aaa-rival", ["bark.us"], status="reserving", age_seconds=0, idem="rival-key")
        )

    monkeypatch.setattr(api.time, "sleep", sleep_then_rival_inserts)
    _fix_our_job_id(monkeypatch, "zzz-ours")

    response = _resume(client, {"domains": ["bark.us"]}, key="subset-settle")

    assert response.status_code == 409
    assert response.json()["detail"]["jobs"][0]["job_id"] == "aaa-rival"
    ours = [row for row in conn.tables["agent_jobs"] if row["idempotency_key"] == "subset-settle"]
    assert [row["status"] for row in ours] == ["cancelled"]


def test_racing_reservations_let_the_lower_job_id_through(conn, client, monkeypatch):
    conn.rpc_error = _NO_ADMISSION_FUNCTION
    conn.tables["agent_jobs"].append(
        _job("zzz-other", ["bark.us"], status="reserving", age_seconds=1, idem="other-key")
    )
    _fix_our_job_id(monkeypatch, "aaa-ours")

    response = _resume(client, {"domains": ["bark.us"]}, key="subset-ours")

    assert response.status_code == 200
    assert response.json()["job_id"] == "aaa-ours"
    ours = [row for row in conn.tables["agent_jobs"] if row["job_id"] == "aaa-ours"][0]
    assert ours["status"] == "pending"


# ---------------------------------------------------------------------------
# 5c. A reservation whose request died must not be replayed as "queued"
# ---------------------------------------------------------------------------

def test_replay_after_a_crash_releases_the_orphaned_reservation(conn, client):
    """An attempt that reserved and then died leaves the key pointing at a
    `reserving` row. Retrying with the same key must finish the queueing, not
    hand back a job id no worker can claim."""
    conn.tables["agent_jobs"].append(
        _job("job-crashed", ["callrail.com", "bark.us"], status="reserving",
             age_seconds=5, idem="subset-crashed")
    )

    response = _resume(client, {"domains": ["bark.us", "callrail.com"]}, key="subset-crashed")

    assert response.status_code == 200
    assert response.json()["job_id"] == "job-crashed"
    assert response.json()["idempotent_replay"] is True
    assert [row["status"] for row in conn.tables["agent_jobs"]] == ["pending"]


def test_replay_of_an_orphaned_reservation_yields_to_a_live_job(conn, client):
    conn.tables["agent_jobs"].extend([
        _job("job-crashed", ["callrail.com"], status="reserving", age_seconds=5, idem="subset-crashed"),
        _job("job-live", ["callrail.com"], status="running", age_seconds=2),
    ])

    response = _resume(client, {"domains": ["callrail.com"]}, key="subset-crashed")

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "overlapping_job_live"
    crashed = [row for row in conn.tables["agent_jobs"] if row["job_id"] == "job-crashed"][0]
    assert crashed["status"] == "cancelled"
    assert jobs.recoverable(_FakeConn({"agent_jobs": [crashed]})) == []


# ---------------------------------------------------------------------------
# 6. Dispatch + checkpoint isolation
# ---------------------------------------------------------------------------

def test_scoped_job_enriches_exactly_the_selected_domains(conn, client, monkeypatch):
    """The worker's resume runner receives the queued subset, and its checkpoint
    loader resolves keys across the original discovery job and the resume job
    via get_checkpoint_for_resume (run_id, resume_job_id, key)."""
    _resume(client, {"domains": ["callrail.com", "bark.us"]}, key="subset-dispatch")
    row = conn.tables["agent_jobs"][-1]
    queued = row["request_payload"]["domains"]

    seen_resume = {}
    seen_checkpoints = []

    async def fake_resume_stalled(cfg, run_id, domains, *, conn=None, on_progress=None,
                                  checkpoint_load=None, checkpoint_save=None, ensure_owned=None):
        seen_resume["run_id"] = run_id
        seen_resume["domains"] = list(domains)
        checkpoint_load("enrich:bark.us")

        class _Stats:
            run_id = RUN

            def as_dict(self):
                return {}

        return _Stats()

    monkeypatch.setattr(api.discover_mod, "resume_stalled", fake_resume_stalled)
    monkeypatch.setattr(api.jobs, "worker_id", lambda: "worker-1")
    monkeypatch.setattr(api.jobs, "claim", lambda _conn, _job_id, _worker_id: True)
    monkeypatch.setattr(api, "load_config", lambda: object())
    monkeypatch.setattr(api, "_start_job_heartbeat", lambda _job, _worker_id: None)
    monkeypatch.setattr(api.Job, "publish", lambda self, worker_id, **updates: True)
    monkeypatch.setattr(api.jobs, "get_checkpoint_for_resume",
                        lambda _conn, run_id, resume_job_id, key: seen_checkpoints.append((run_id, resume_job_id, key)))

    job = api.Job(job_id=row["job_id"], kind="discover", run_id=RUN, loop=None)
    api._run_resume_job(job, RUN, queued)

    assert seen_resume == {"run_id": RUN, "domains": ["callrail.com", "bark.us"]}
    assert seen_checkpoints == [(RUN, row["job_id"], "enrich:bark.us")]
    assert "onetrust.com" not in seen_resume["domains"]


def test_resume_checkpoint_resolves_across_original_and_resume_job_ids():
    """D0 regression: a checkpoint written by the original discovery job must be
    visible to a resume job with a different job_id via get_checkpoint_for_resume.

    PK is (job_id, checkpoint_key), so get_checkpoint(resume_id, key) would find
    nothing.  get_checkpoint_for_resume falls back to scanning other discover
    jobs in the same run."""
    original_job_id = "job-original-disc"
    resume_job_id = "job-resume-new-uuid"

    conn = _FakeConn({
        "agent_jobs": [
            {
                "job_id": original_job_id, "kind": "discover", "run_id": RUN,
                "status": "done", "done": 10, "total": 10,
                "request_payload": {}, "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:10:00Z",
            },
            {
                "job_id": resume_job_id, "kind": "discover", "run_id": RUN,
                "status": "running", "done": 0, "total": 2,
                "request_payload": {"domains": ["bark.us"]},
                "created_at": "2026-01-02T00:00:00Z",
                "updated_at": "2026-01-02T00:00:00Z",
            },
        ],
        "agent_job_checkpoints": [
            {
                "job_id": original_job_id,
                "checkpoint_key": "enrich:bark.us",
                "status": "done",
                "payload": {"summary": "needs_review", "counts": {"verified": 0}},
            },
        ],
    })

    # Resume job finds the checkpoint written by the original job
    result = jobs.get_checkpoint_for_resume(conn, RUN, resume_job_id, "enrich:bark.us")
    assert result is not None
    assert result["job_id"] == original_job_id
    assert result["checkpoint_key"] == "enrich:bark.us"

    # A key that doesn't exist anywhere returns None
    result = jobs.get_checkpoint_for_resume(conn, RUN, resume_job_id, "enrich:nonexistent.com")
    assert result is None


def test_resume_checkpoint_prefers_own_job_over_original():
    """When the resume job has already written its own checkpoint for a domain,
    that takes precedence over the original job's checkpoint."""
    original_job_id = "job-original"
    resume_job_id = "job-resume"

    conn = _FakeConn({
        "agent_jobs": [
            {
                "job_id": original_job_id, "kind": "discover", "run_id": RUN,
                "status": "done", "done": 10, "total": 10,
                "request_payload": {}, "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:10:00Z",
            },
            {
                "job_id": resume_job_id, "kind": "discover", "run_id": RUN,
                "status": "running", "done": 0, "total": 1,
                "request_payload": {"domains": ["bark.us"]},
                "created_at": "2026-01-02T00:00:00Z",
                "updated_at": "2026-01-02T00:00:00Z",
            },
        ],
        "agent_job_checkpoints": [
            {
                "job_id": original_job_id,
                "checkpoint_key": "enrich:bark.us",
                "status": "done",
                "payload": {"summary": "needs_review", "counts": {"verified": 0}},
            },
            {
                "job_id": resume_job_id,
                "checkpoint_key": "enrich:bark.us",
                "status": "done",
                "payload": {"summary": "complete", "counts": {"verified": 5}},
            },
        ],
    })

    result = jobs.get_checkpoint_for_resume(conn, RUN, resume_job_id, "enrich:bark.us")
    assert result is not None
    assert result["job_id"] == resume_job_id
    assert result["payload"]["summary"] == "complete"


def test_scoped_job_is_routed_to_the_resume_runner_by_its_payload(monkeypatch):
    """worker._dispatch picks the resume path purely from payload.domains, so a
    queued subset needs no worker-side change."""
    from csg import worker

    routed = {}
    monkeypatch.setattr(worker.research_api, "_run_resume_job",
                        lambda job, run_id, domains: routed.update(run_id=run_id, domains=list(domains)))

    row = _job("job-subset", ["callrail.com", "bark.us"])

    worker._dispatch(row)

    assert routed == {"run_id": RUN, "domains": ["callrail.com", "bark.us"]}


# ---------------------------------------------------------------------------
# 7. Database-lock admission (migration 015) -- the primary path
# ---------------------------------------------------------------------------

def test_admission_function_queues_pending_without_any_reservation_row(conn, client, monkeypatch):
    """The atomic path never creates a 'reserving' row: the database checks
    overlap and inserts inside one transaction."""
    def must_not_run(*args, **kwargs):
        raise AssertionError("the reservation fallback must not run when the RPC is installed")

    monkeypatch.setattr(api, "_release_reservation", must_not_run)

    response = _resume(client, {"domains": ["callrail.com", "bark.us"]}, key="lock-subset")

    assert response.status_code == 200
    assert response.json()["selected_domains"] == ["callrail.com", "bark.us"]
    assert [row["status"] for row in conn.tables["agent_jobs"]] == ["pending"]
    assert conn.rpc_calls and conn.rpc_calls[0][0] == "enqueue_resume_job"
    assert conn.rpc_calls[0][1]["p_domains"] == ["callrail.com", "bark.us"]
    assert conn.rpc_calls[0][1]["p_idempotency_key"] == "lock-subset"


def test_admission_function_conflict_is_a_409_and_creates_nothing(conn, client):
    conn.rpc_result = {"status": "conflict", "jobs": [
        {"job_id": "job-live", "status": "running", "domains": ["callrail.com"]},
    ]}

    response = _resume(client, {"domains": ["callrail.com", "bark.us"]}, key="lock-conflict")

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["error"] == "overlapping_job_live"
    assert detail["domains"] == ["callrail.com"]
    assert detail["jobs"][0]["job_id"] == "job-live"
    assert conn.tables["agent_jobs"] == []


def test_admission_function_existing_key_replays_the_stored_job(conn, client):
    stored = _job("job-stored", ["bark.us", "callrail.com"], status="pending", idem="lock-replay")
    conn.rpc_result = {"status": "existing", "job": dict(stored)}

    response = _resume(client, {"domains": ["callrail.com", "bark.us"]}, key="lock-replay")

    assert response.status_code == 200
    assert response.json()["job_id"] == "job-stored"
    assert response.json()["idempotent_replay"] is True
    assert conn.tables["agent_jobs"] == []


def test_admission_function_existing_key_with_a_different_set_conflicts(conn, client):
    stored = _job("job-stored", ["bark.us"], status="done", idem="lock-mismatch")
    conn.rpc_result = {"status": "existing", "job": dict(stored)}

    response = _resume(client, {"domains": ["callrail.com"]}, key="lock-mismatch")

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "idempotency_key_conflict"


def test_missing_admission_function_falls_back_to_the_reservation_path(conn, client):
    """Code and schema deploy independently: on a pre-015 database the route must
    still work, one step weaker."""
    conn.rpc_error = _NO_ADMISSION_FUNCTION

    response = _resume(client, {"domains": ["bark.us"]}, key="pre-015")

    assert response.status_code == 200
    assert [row["status"] for row in conn.tables["agent_jobs"]] == ["pending"]
    assert len(conn.rpc_calls) == 1


def test_a_real_database_error_is_not_downgraded_to_the_weaker_path(conn, client):
    """Only a missing function may fall back; a genuine failure must surface, or
    a broken deployment would silently resume with no overlap protection."""
    conn.rpc_error = api.db.SupabaseError(
        "POST http://x/rest/v1/rpc/enqueue_resume_job -> 500: {" + '"code":"XX000"}'
    )

    with pytest.raises(api.db.SupabaseError):
        _resume(client, {"domains": ["bark.us"]}, key="broken-db")

    assert conn.tables["agent_jobs"] == []


def test_unrecognized_admission_result_is_reported_not_guessed(conn, client):
    conn.rpc_result = {"status": "something-new"}

    response = _resume(client, {"domains": ["bark.us"]}, key="weird-result")

    assert response.status_code == 500
    assert response.json()["detail"]["error"] == "unexpected_admission_result"
    assert conn.tables["agent_jobs"] == []


# ---------------------------------------------------------------------------
# 8. The no-body (full-run) resume goes through the same admission
# ---------------------------------------------------------------------------

def test_full_resume_is_admitted_through_the_database_function(conn, client):
    response = _resume(client)

    assert response.status_code == 200
    assert set(response.json()) == {"job_id", "run_id", "stalled_count"}
    assert response.json()["stalled_count"] == len(STALLED)
    assert conn.rpc_calls and conn.rpc_calls[0][0] == "enqueue_resume_job"
    args = conn.rpc_calls[0][1]
    assert args["p_domains"] == STALLED
    assert args["p_total"] == len(STALLED)
    assert args["p_idempotency_key"] is None
    assert [row["status"] for row in conn.tables["agent_jobs"]] == ["pending"]
    assert conn.tables["agent_jobs"][0]["request_payload"] == {"run_id": RUN, "domains": STALLED}


def test_full_resume_is_refused_while_a_scoped_job_is_live(conn, client):
    conn.tables["agent_jobs"].append(_job("job-scoped", ["callrail.com"], status="pending"))

    response = _resume(client)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["error"] == "overlapping_job_live"
    assert detail["domains"] == ["callrail.com"]
    assert detail["jobs"][0]["job_id"] == "job-scoped"
    assert len(conn.tables["agent_jobs"]) == 1


@pytest.mark.parametrize("status", ["pending", "running", "quota_blocked"])
def test_full_resume_is_refused_by_every_live_status(conn, client, status):
    conn.tables["agent_jobs"].append(_job("job-live", ["bark.us"], status=status, age_seconds=5))

    response = _resume(client)

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "overlapping_job_live"
    assert len(conn.tables["agent_jobs"]) == 1


def test_scoped_resume_is_refused_while_a_full_job_is_live(conn, client):
    conn.tables["agent_jobs"].append(_job("job-full", STALLED, status="running", age_seconds=5))

    response = _resume(client, {"domains": ["bark.us"]}, key="scoped-vs-full")

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "overlapping_job_live"
    assert response.json()["detail"]["domains"] == ["bark.us"]
    assert len(conn.tables["agent_jobs"]) == 1


def test_full_resume_replay_keeps_the_three_field_contract(conn, client):
    first = _resume(client, key="full-key")
    second = _resume(client, key="full-key")

    assert first.status_code == second.status_code == 200
    assert set(second.json()) == {"job_id", "run_id", "stalled_count"}
    assert second.json()["job_id"] == first.json()["job_id"]
    assert len(conn.tables["agent_jobs"]) == 1


def test_full_resume_queues_even_when_no_function_is_installed(conn, client):
    conn.rpc_error = _NO_ADMISSION_FUNCTION

    response = _resume(client)

    assert response.status_code == 200
    assert set(response.json()) == {"job_id", "run_id", "stalled_count"}
    row = conn.tables["agent_jobs"][0]
    assert row["status"] == "pending"
    assert row["request_payload"] == {"run_id": RUN, "domains": STALLED}
    assert row["total"] == len(STALLED)
    assert row["idempotency_key"] is None


def test_full_resume_fallback_refuses_a_detected_overlap(conn, client):
    """The pre-015 path has no lock; it must still refuse overlap it can see
    rather than queueing duplicate work behind a live job."""
    conn.rpc_error = _NO_ADMISSION_FUNCTION
    conn.tables["agent_jobs"].append(_job("job-live", ["callrail.com"], status="running", age_seconds=5))

    response = _resume(client)

    assert response.status_code == 409
    assert response.json()["detail"]["domains"] == ["callrail.com"]
    assert len(conn.tables["agent_jobs"]) == 1


def test_full_resume_fallback_also_refuses_a_fresh_reservation(conn, client):
    conn.rpc_error = _NO_ADMISSION_FUNCTION
    conn.tables["agent_jobs"].append(_job("job-reserving", ["bark.us"], status="reserving", age_seconds=1))

    response = _resume(client)

    assert response.status_code == 409
    assert response.json()["detail"]["jobs"][0]["status"] == "reserving"
