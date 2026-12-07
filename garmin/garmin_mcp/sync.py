"""The archive sync engine (garmin-local-archive design §4).

Runs as a background task INSIDE the deployed garmin server process (a
FastMCP lifespan task; no second container, no second credential, §4.1). It
reuses the module-level client and token state the tools already use — it
never mints tokens on its own schedule and never touches the token cache
file directly; a restart re-derives the token from the key in one call, as
today. One key, one token flow.

Cadences (§4.2):
- one-time backfill (paced, resumable, starts on deploy per M4);
- nightly sweep self-scheduled at 04:17 local (asyncio timer in the
  cadence task, not a cron), gap backfill after the sweep;
- hourly tier implemented but DISABLED until the phase-5 verdict
  (adoption decisions M1/OD-3 — env-gated, default off);
- weekly re-verify of the newest 30 activities (OD-8);
- freshness edge handled on the read path (readpath.py, §3.5).

Budget and pacing (§4.3): per-run hard cap GARMIN_SYNC_MAX_CALLS (default
1500) aborting cleanly at a chunk boundary, pacing floor
GARMIN_SYNC_PACING_S (default 2 s) between every two upstream calls, no
parallelism (families run sequentially, one engine run at a time).

Rate/error policy (§4.4): retry via the existing call_with_backoff
semantics; a 429/5xx that survives backoff — or a 403 — opens a per-family
circuit (30 min, doubling to a 6 h cap) visible in garmin_api_status; 401 is
not retried (family error + the attended key-rotation runbook).

Crash resume (§4.5): every write is atomic (store handles temp+rename;
SQLite transactional); sync-state.json is rewritten temp+rename+fsync after
every completed unit (chunk, page, activity). BACKFILL and GAP units are
idempotent (skip when stored); SWEEP / HOURLY / freshness units are
idempotent-overwrite by design; ZIPs are stored only when the sha256 differs
from the stored one.

Failure isolation: the sync task is guarded — any unhandled exception kills
only the affected unit/run; the engine logs it, surfaces it in
garmin_api_status (last_error + circuits), and the tools keep working live
(§7.5 acceptance: a crashing sync task must leave all seven tools serving).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Callable

from garmin_mcp import cache, families, ranges
from garmin_mcp.store import Store, StoreError, has_data, parse_ts, utc_now_iso

log = logging.getLogger("mcp.garmin.sync")

STATE_SCHEMA_VERSION = 1
SYNC_STATE_RELPATH = ("state", "sync-state.json")

CIRCUIT_BASE_SECONDS = 1800        # 30 min
CIRCUIT_MAX_SECONDS = 21600        # 6 h cap
NIGHTLY_HOUR = 4                   # 04:17 local, after the matrix 03:17 cron
NIGHTLY_MINUTE = 17
HOURLY_MINUTE = 43                 # hourly tier, gated off (OD-3)
SWEEP_TRAILING_DAYS = 32           # covers every cap (28-31) with slack
WEEKLY_VERIFY_SIZE = 30            # OD-8: newest 30 activities
WEEKLY_VERIFY_SECONDS = 7 * 86400
PAGE_SIZE = 100
SWEEP_PAGE_CAP = 5
GAP_PAGE_CAP = 20                  # 2000 activities safety cap
PROBE_BUDGET_CALLS = 800           # OD-7 sparse probe rides the run budget; safety cap, not a target
PROBE_FLOOR_YEARS_BACK = 10
PROBE_MAX_ATTEMPTS = 3
ABSENT_RECHECK_DAYS = 7
HEARTBEAT_TICK_MIN_S = 60          # idle heartbeat write throttle (§4.1 liveness)
HEARTBEAT_STALE_SECONDS = 60 * 60  # a frozen heartbeat past this is unhealthy
CADENCE_TICK_S = 20                # the loop's timer resolution
PRE_ERA_PROBE_DAYS = 7             # narrow read that corroborates a 4xx empty marker

ENV_MAX_CALLS = "GARMIN_SYNC_MAX_CALLS"
ENV_PACING_S = "GARMIN_SYNC_PACING_S"
ENV_HOURLY = "GARMIN_SYNC_HOURLY"


class CircuitOpen(RuntimeError):
    """The family's circuit is open; upstream calls are refused."""


class BudgetExhausted(RuntimeError):
    """The run's hard call budget is spent; abort cleanly, resume next fire."""


class SkippedRun(RuntimeError):
    """Another engine run is active; this fire is skipped (no parallelism)."""


class StopRequested(RuntimeError):
    """The process asked the engine to stop mid-run (shutdown).

    Deliberately distinct from BudgetExhausted: both abort a run cleanly and
    resume next fire, but a stop is not a spent budget and sync_log must not
    claim it was (the two were indistinguishable in the log that hid the
    Nov 21 stall).
    """


class UpstreamFailure(RuntimeError):
    """A non-retryable upstream failure surfaced by the engine."""

    def __init__(self, family: str, exc: BaseException) -> None:
        super().__init__(f"{family}: {exc}")
        self.family = family
        self.status_code = getattr(exc, "status_code", None)


def local_today() -> dt.date:
    """The local calendar day (container TZ; deployment may set TZ)."""
    return dt.datetime.now().astimezone().date()


def local_day_end(day: dt.date) -> dt.datetime:
    """Local midnight ending ``day`` (the staleness rule's boundary)."""
    return dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0, 0)).astimezone()


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


class SyncEngine:
    """Paced, budgeted, circuit-aware sync over the store."""

    def __init__(self, store: Store, *, client_module: Any = None,
                 max_calls: int | None = None, pacing_s: float | None = None,
                 hourly_enabled: bool | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 stop: threading.Event | None = None) -> None:
        if client_module is None:
            from garmin_mcp import client as client_module  # monkeypatch target
        self.store = store
        self.client = client_module
        self._failed_chunks: dict[str, set[tuple[dt.date, dt.date]]] = {}
        self._failed_families: set[str] = set()   # families that failed THIS run
        self.max_calls = max_calls if max_calls is not None else int(
            os.environ.get(ENV_MAX_CALLS, "1500") or 1500)
        self.pacing_s = pacing_s if pacing_s is not None else float(
            os.environ.get(ENV_PACING_S, "2") or 2.0)
        self.hourly_enabled = (hourly_enabled if hourly_enabled is not None
                               else _truthy(os.environ.get(ENV_HOURLY)))
        self.clock = clock
        self.sleep = sleep
        self.stop = stop if stop is not None else threading.Event()
        self.run_lock = threading.Lock()  # one engine run at a time, no parallelism
        self._state_lock = threading.RLock()  # serialises state writes (two threads)
        self._current_run: str | None = None
        self._calls_used = 0
        self._last_call_start = 0.0
        self._state = self._load_state()

    # ------------------------------------------------------------------ state

    def state_path(self):
        return self.store.root.joinpath(*SYNC_STATE_RELPATH)

    def _default_state(self) -> dict[str, Any]:
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "anchor": None,
            "backfill": {
                "state": "pending",
                "stages_complete": [],
                "probe_done": False,
                "probe_attempts": 0,
                "activity_offset": 0,
                "activities_page_complete": False,
                "perday_cursor": {},
                "point_done": False,
                "deepest_page_scanned": 0,
                "last_unit_at": None,
            },
            "watermarks": {},
            "absent_families": {},
            "circuits": {},
            "ranged_grid": {},
            "runs": {"last_nightly": None, "last_run": None,
                     "started_at": None, "last_unit_at": None},
            "weekly_verify_last": None,
            "totals": {"calls": 0},
            "last_error": None,
            "heartbeat": {"tick_at": None, "phase": "starting", "run": None,
                          "pid": None},
        }

    def _load_state(self) -> dict[str, Any]:
        defaults = self._default_state()
        try:
            raw = self.store.read_json(self.state_path())
        except StoreError:
            return defaults
        if not isinstance(raw, dict):
            return defaults
        merged = {**defaults, **raw}
        for section in ("backfill", "runs", "totals"):
            merged[section] = {**defaults[section], **(raw.get(section) or {})}
        merged.setdefault("watermarks", {})
        merged.setdefault("absent_families", {})
        merged.setdefault("circuits", {})
        if not isinstance(merged.get("heartbeat"), dict):
            merged["heartbeat"] = dict(defaults["heartbeat"])
        return merged

    def save_state(self) -> None:
        """temp + rename + fsync after every completed unit (§4.5).

        Serialised: the loop thread and the run thread both write, and the
        JSON dump must not race a concurrent mutation.
        """
        path = self.state_path()
        with self._state_lock:
            payload = json.dumps(self._state, ensure_ascii=False, indent=1,
                                 sort_keys=True).encode("utf-8")
            self.store.write_bytes_atomic(path, payload)

    @property
    def state(self) -> dict[str, Any]:
        return self._state

    def touch_heartbeat(self, phase: str, run: str | None = None,
                        *, force: bool = False) -> None:
        """Record liveness in sync-state.json (§4.1 liveness).

        Throttled: an idle tick rewrites the file at most once a minute, and a
        running fire refreshes it from its upstream calls, so a live engine
        never looks frozen while a dead one stops moving. ``force`` writes on
        a phase change (run start/end) regardless of the throttle.

        Only one thread ever writes: an idle tick stands down while a run
        holds the lock (the run keeps the heartbeat moving itself), so the
        fixed temp-file name in the store's atomic write is never shared by
        two writers.
        """
        if phase != "running" and self.run_lock.locked():
            return
        with self._state_lock:
            heartbeat = self._state.get("heartbeat") or {}
            self._state["heartbeat"] = heartbeat
            now = dt.datetime.now(dt.timezone.utc)
            previous = parse_ts(heartbeat.get("tick_at"))
            same_phase = (heartbeat.get("phase") == phase
                          and heartbeat.get("run") == run)
            if (not force and same_phase and previous is not None
                    and (now - previous).total_seconds() < HEARTBEAT_TICK_MIN_S):
                return
            heartbeat.update({"tick_at": utc_now_iso(), "phase": phase,
                              "run": run, "pid": os.getpid()})
            try:
                self.save_state()
            except StoreError:
                log.warning("heartbeat write failed (sync continues)")

    # --------------------------------------------------------------- circuits

    def circuit_open(self, family: str, now: float | None = None) -> bool:
        entry = self._state["circuits"].get(family)
        if not entry:
            return False
        until = parse_ts(entry.get("open_until"))
        now = self.clock() if now is None else now
        return bool(until and until.timestamp() > now)

    def _open_circuit(self, family: str) -> None:
        entry = self._state["circuits"].setdefault(family, {"failures": 0})
        entry["failures"] = int(entry.get("failures", 0)) + 1
        duration = min(CIRCUIT_BASE_SECONDS * (2 ** (entry["failures"] - 1)),
                       CIRCUIT_MAX_SECONDS)
        opened = dt.datetime.fromtimestamp(self.clock(), tz=dt.timezone.utc)
        entry["opened_at"] = opened.isoformat(timespec="seconds")
        entry["open_until"] = (opened + dt.timedelta(seconds=duration)).isoformat(timespec="seconds")

    def _clear_circuit(self, family: str) -> None:
        self._state["circuits"].pop(family, None)

    def open_circuits(self) -> dict[str, dict[str, Any]]:
        """Currently-open circuits for garmin_api_status (§5.3)."""
        now = self.clock()
        return {fam: dict(entry) for fam, entry in self._state["circuits"].items()
                if self.circuit_open(fam, now)}

    # --------------------------------------------------------- call machinery

    def _pace(self) -> None:
        """Pacing floor between every two upstream calls (§4.3)."""
        if self._last_call_start <= 0:
            return
        elapsed = time.monotonic() - self._last_call_start
        wait = self.pacing_s - elapsed
        if wait > 0:
            self.sleep(wait)

    def _budget_left(self) -> bool:
        return self._calls_used < self.max_calls

    def _upstream(self, family: str, fn: Callable[[], Any], *, cost: int = 1,
                  record: bool = True) -> Any:
        """One paced, budgeted, circuit-gated upstream call (§4.3, §4.4).

        Raises BudgetExhausted when the run budget is spent, CircuitOpen when
        the family's circuit is open, and the original error for anything the
        backoff could not survive (401/403/non-status). ``record=False``
        defers the per-family error-map entry to the caller (the chunk layer
        classifies pre-era 400/404 as empty markers, not family errors).
        """
        if not self._budget_left():
            raise BudgetExhausted(
                f"run budget spent ({self._calls_used}/{self.max_calls} calls)")
        if self.circuit_open(family):
            raise CircuitOpen(f"family {family!r} circuit is open")
        if self._current_run is not None:
            # a long fire must keep the heartbeat moving (throttled to 60 s)
            self.touch_heartbeat("running", self._current_run)
        self._pace()
        self._last_call_start = time.monotonic()
        try:
            result = cache.call_with_backoff(fn)
        except Exception as exc:  # noqa: BLE001 — classified below
            self._record_call_failure(family, exc, record=record)
            raise
        self._record_call_success(family)
        self._calls_used += cost
        self._state["totals"]["calls"] = int(self._state["totals"].get("calls", 0)) + cost
        return result

    def _record_call_failure(self, family: str, exc: BaseException,
                             record: bool = True) -> None:
        status = getattr(exc, "status_code", None)
        if record:
            self.client.record_family_error(family, exc)
        if status == 401:
            # 401: token/key problem; never retried, no circuit (§4.4 runbook).
            self._note_error(f"{family}: 401 unauthorized ({exc})")
            return
        if status == 403:
            # 403: non-retryable policy/scope signal; record + open the circuit.
            self._note_error(f"{family}: 403 forbidden ({exc})")
            self._open_circuit(family)
            return
        if isinstance(status, int) and (status == 429 or 500 <= status < 600):
            # Survived backoff: open/double the per-family circuit (§4.4).
            self._note_error(f"{family}: {status} after backoff ({exc})")
            self._open_circuit(family)
            return
        self._note_error(f"{family}: upstream failure ({exc})")

    def _record_call_success(self, family: str) -> None:
        self.client.record_family_ok(family)
        self._clear_circuit(family)

    def _note_error(self, detail: str) -> None:
        self._state["last_error"] = {"detail": detail, "ts": utc_now_iso()}

    # ------------------------------------------------------------ sync writes

    def _sync_state_note(self, kind: str, detail: str) -> None:
        self.store.log(kind, 0, detail)

    def _fetch_ranged_unit(self, family: str, chunk_start: dt.date,
                           chunk_end: dt.date, *, overwrite: bool = False) -> None:
        """Fetch + store one canonical chunk (the ONLY ranged write shape, §3.2).

        The upstream call is clipped to today (a canonical chunk can end in
        the future) but the chunk is still stored under its canonical
        boundaries, so every ranged write stays on the grid.

        An unclassified 4xx (400/404) on a historical chunk is recorded as the
        family's empty-chunk marker (empty array + coverage), not a family
        error — the pre-era semantics of §3.2 — but only after a narrow probe
        confirms the window really is empty. On the trailing chunk (end >=
        today) a 400/404 cannot be pre-era and keeps the normal error path.
        """
        today = local_today()
        window = ranges.fetch_window(chunk_start, chunk_end, today)
        if window is None:
            log.debug("%s %s..%s is wholly in the future; nothing to fetch",
                      family, chunk_start, chunk_end)
            return
        fetch_start, fetch_end = window
        try:
            data = self._upstream(family, lambda: self.client.fetch_ranged_archive(
                family, fetch_start, fetch_end), record=False)
        except (CircuitOpen, BudgetExhausted, StopRequested):
            raise
        except Exception as exc:  # noqa: BLE001 — pre-era marker check below
            status = getattr(exc, "status_code", None)
            if (isinstance(status, int) and status in (400, 404)
                    and chunk_end < today
                    and self._window_is_empty(family, chunk_start, chunk_end)):
                self.client.record_family_ok(family)  # pre-era: not a family error
                self.store.write_ranged_chunk(family, chunk_start, chunk_end, [])
                self._sync_state_note(
                    "pre-era-marker",
                    f"{family} {chunk_start}..{chunk_end}: {status} recorded as empty chunk")
                self._after_unit(family, chunk_start, chunk_end)
                return
            self.client.record_family_error(family, exc)  # real failure: record it
            # UpstreamFailure, not the raw error: the stage and sweep loops
            # isolate a family with `except UpstreamFailure` (mark absent, keep
            # the rest of the run), and a raw 4xx would abort the whole fire.
            raise UpstreamFailure(family, exc) from exc
        self.store.write_ranged_chunk(family, chunk_start, chunk_end, data)
        self._after_unit(family, chunk_start, chunk_end)

    def _window_is_empty(self, family: str, chunk_start: dt.date,
                         chunk_end: dt.date) -> bool:
        """Does a 4xx on this window prove the window has no data?

        A 400 is ALSO what an over-wide or mis-shaped range produces, and the
        empty-chunk marker writes a coverage row that claims evidence of
        emptiness for ever - the stress family carried 133 such rows while the
        real cause was a 30-day cap that the API rejects at 29. So corroborate
        with narrow reads of the SAME window: only probes that all succeed and
        carry no records make the rejection look like an empty era.

        Every slice of the window is probed, not just the head: data starts
        mid-chunk at the era boundary, and the head of a chunk is the emptiest
        part of it, so a head-only probe is biased towards the false positive
        it exists to prevent. A probe that fails the same way means the
        parameters were refused, and the caller must treat the chunk as a real
        family error.
        """
        for probe_start, probe_end in _probe_slices(chunk_start, chunk_end):
            try:
                probe = self._upstream(
                    family,
                    lambda: self.client.fetch_ranged_archive(family, probe_start,
                                                             probe_end))
            except (CircuitOpen, BudgetExhausted, StopRequested):
                raise
            except Exception:  # noqa: BLE001 — a failed probe disproves emptiness
                return False
            if has_data(probe):
                return False
        return True

    def _fetch_perday_unit(self, family: str, day: dt.date, *, advance_cursor: bool) -> None:
        """Fetch + atomically replace one per-day file (§3.5)."""
        try:
            data = self._upstream(family, lambda: self.client.fetch_perday_archive(family, day))
        except (CircuitOpen, BudgetExhausted, StopRequested):
            raise
        except Exception as exc:  # noqa: BLE001 — re-record (error map), then raise
            self.client.record_family_error(family, exc)
            # UpstreamFailure, not the raw error: one refused day must not
            # abort the whole fire (same reason as the ranged path).
            raise UpstreamFailure(family, exc) from exc
        self.store.write_perday(family, day, data)
        if advance_cursor:
            self._advance_perday_cursor(family, day)

    def _fetch_point_unit(self, name: str) -> None:
        family = f"point:{name}"
        try:
            data = self._upstream(family, lambda: self.client.fetch_point(name))
        except (CircuitOpen, BudgetExhausted, StopRequested):
            raise
        except Exception as exc:  # noqa: BLE001 — re-record, then isolate
            self.client.record_family_error(family, exc)
            raise UpstreamFailure(family, exc) from exc
        self.store.write_json_atomic(self.store.point_path(name), data)

    def _fetch_activity_payloads(self, activity_id: int, *, zip_gate: bool) -> None:
        """detail + workouts + ZIP for one activity (backfill/sweep/verify).

        ZIPs are stored only when the sha256 differs from the stored one (§4.5).
        """
        now = utc_now_iso()
        if not self._activity_marker_set(activity_id, "detail"):
            data = self._upstream("activities",
                                  lambda: self.client.get_activity(str(activity_id)))
            self.store.write_json_atomic(
                self.store.activity_dir(activity_id) / "detail.json", data)
            self.store.set_activity_marker(activity_id, "detail_fetched_at", now)
        if not self._activity_marker_set(activity_id, "workouts"):
            data = self._upstream("activities",
                                  lambda: self.client.get_activity_workouts(str(activity_id)))
            self.store.write_json_atomic(
                self.store.activity_dir(activity_id) / "workouts.json",
                data if data is not None else [])
            self.store.set_activity_marker(activity_id, "workouts_fetched_at", now)
        if not self._activity_marker_set(activity_id, "zip") or zip_gate:
            blob = self._upstream("activities",
                                  lambda: self.client.download_activity(str(activity_id)))
            if isinstance(blob, str):
                blob = blob.encode()
            digest = hashlib.sha256(blob).hexdigest()
            row = self.store.activity_row(activity_id) or {}
            if not zip_gate or row.get("zip_sha256") != digest:
                self.store.write_bytes_atomic(
                    self.store.activity_dir(activity_id) / "file.zip", blob)
            self.store.set_activity_marker(activity_id, "zip_fetched_at", now,
                                           zip_sha256=digest, zip_size=len(blob))
        self._touch_progress()
        self.save_state()

    @staticmethod
    def _marker_column(marker: str) -> str:
        return {"detail": "detail_fetched_at",
                "workouts": "workouts_fetched_at",
                "zip": "zip_fetched_at"}[marker]

    def _activity_marker_set(self, activity_id: int, marker: str) -> bool:
        row = self.store.activity_row(activity_id) or {}
        return row.get(self._marker_column(marker)) is not None

    def _after_unit(self, family: str, chunk_start: dt.date, chunk_end: dt.date) -> None:
        """Watermark + sync-state persist after a completed unit (§4.5)."""
        self._state["watermarks"][family] = {
            "chunk_start": chunk_start.isoformat(),
            "chunk_end": chunk_end.isoformat(),
            "fetched_at": utc_now_iso(),
        }
        self._touch_progress()
        self.save_state()

    def _touch_progress(self) -> None:
        """Record real progress (a unit landed), separate from the loop
        heartbeat: "loop alive" and "sync moving" are different facts, and a
        stalled backfill on a live loop must not read healthy.

        Two clocks: ``runs.last_unit_at`` moves for any run kind, while
        ``backfill.last_unit_at`` moves only for the backfill (and outside
        runs, so the first deploy pass counts).
        """
        now = utc_now_iso()
        self._state["runs"]["last_unit_at"] = now
        if self._current_run in (None, "backfill"):
            self._state["backfill"]["last_unit_at"] = now

    def _advance_perday_cursor(self, family: str, day: dt.date) -> None:
        self._state["backfill"]["perday_cursor"][family] = day.isoformat()
        self._touch_progress()
        self.save_state()

    def _absent_skip(self, family: str, now: float | None = None) -> bool:
        """True when the family is absent-marked and not yet due for recheck."""
        entry = self._state["absent_families"].get(family)
        if not entry:
            return False
        now = self.clock() if now is None else now
        recheck = parse_ts(entry.get("next_recheck"))
        return bool(recheck and recheck.timestamp() > now)

    def _mark_absent(self, family: str, reason: str) -> None:
        recheck = (dt.datetime.fromtimestamp(self.clock(), tz=dt.timezone.utc)
                   + dt.timedelta(days=ABSENT_RECHECK_DAYS))
        self._state["absent_families"][family] = {
            "reason": reason, "next_recheck": recheck.isoformat(timespec="seconds"),
        }
        self.save_state()

    def _chunk_failure(self, family: str, exc: BaseException,
                       chunk_start: dt.date | None = None,
                       chunk_end: dt.date | None = None) -> None:
        """Record one refused unit. One unit, not the family and not the run.

        Absent-marking a family silences every other window of it for a week,
        and one refused window is no evidence that the family is gone, so the
        failure is recorded and the caller carries on: the stage completes with
        that unit recorded as settled for this pass, and the gap pass retries
        it on the next run. The sync_log line is written once per family per
        run, because the same chunk is attempted by the stage, the sweep and
        the gap pass.
        """
        if chunk_start is not None and chunk_end is not None:
            self._failed_chunks.setdefault(family, set()).add((chunk_start, chunk_end))
        self._note_error(f"{family} unit failed: {exc}")
        if family not in self._failed_families:
            self._failed_families.add(family)
            self._sync_state_note("unit-failed", f"{family}: {exc}")

    def _maybe_absent(self, family: str, exc: BaseException) -> None:
        """Repeated non-retryable failures mark a family absent (§4.5)."""
        status = getattr(exc, "status_code", None)
        if status in (400, 404, 403):
            self._mark_absent(family, f"{status} ({exc})")
            self._sync_state_note("absent-family", f"{family}: {exc}")

    # ------------------------------------------------------------ stage marks

    def _complete_stage(self, stage: int) -> None:
        stages = self._state["backfill"].setdefault("stages_complete", [])
        if stage not in stages:
            stages.append(stage)
            self._sync_state_note("backfill", f"stage {stage} complete")
        self._touch_progress()
        self.save_state()

    def _set_backfill_state(self) -> None:
        stages = self._state["backfill"].get("stages_complete", [])
        self._state["backfill"]["state"] = "complete" if len(stages) >= 5 else "running"
        self.save_state()

    def backfill_incomplete(self) -> bool:
        return self._state["backfill"].get("state") != "complete"

    def backfill_progress(self) -> dict[str, str]:
        stages = len(self._state["backfill"].get("stages_complete", []))
        state = self._state["backfill"].get("state", "pending")
        return {"state": state, "progress": f"{stages} of 5 stages"}

    # ------------------------------------------------------- backfill (§4.2)

    def run_deploy_backfill(self) -> None:
        """M4: backfill starts on deploy — first run after startup."""
        self.run_backfill()

    def run_backfill(self) -> None:
        """One backfill pass under the shared run budget (resumable, §4.2/§4.5)."""
        with self._guarded_run("backfill"):
            try:
                self._backfill_body()
            except (StopRequested, BudgetExhausted, CircuitOpen):
                raise  # the body already logged it; the pass did not finish
            except StoreError:
                raise  # logged by the body; a failed pass is not a run
            else:
                # a completed pass is a run: record it so liveness does not
                # depend on the nightly/sweep kinds having fired yet. A crash
                # deliberately leaves this alone, so staleness still shows.
                self._state["runs"]["last_run"] = {
                    "kind": "backfill", "ended_at": utc_now_iso(),
                    "calls": self._calls_used,
                }
            finally:
                self.save_state()

    def _backfill_body(self) -> None:
        try:
            self._drop_offgrid_chunks()
            self._stage_probe()
            self._stage_activities()
            self._stage_activity_payloads()
            self._stage_ranged()
            self._stage_perday()
            self._stage_points()
        except StopRequested:
            self._sync_state_note("backfill", "stop requested (shutdown); resuming next fire")
        except BudgetExhausted:
            self._sync_state_note("backfill", "run budget spent; resuming next fire")
        except CircuitOpen:
            self._sync_state_note("backfill", "circuit open; resuming next fire")
        except StoreError as exc:
            self._note_error(f"backfill store I/O error: {exc}")
            log.warning("backfill degraded by store I/O error: %s", exc)
        self._set_backfill_state()

    def _stage_probe(self) -> None:
        """OD-7 sparse probe: sets the GLOBAL anchor A once (§3.2)."""
        backfill = self._state["backfill"]
        if self._state.get("anchor"):
            backfill["probe_done"] = True
            return
        if backfill.get("probe_done"):
            return
        attempts = int(backfill.get("probe_attempts", 0))
        if attempts >= PROBE_MAX_ATTEMPTS:
            # The probe never settled: fall back to the floor year — biased
            # complete (empty chunks are cheap; missed history is not, §3.2).
            anchor = dt.date(local_today().year - PROBE_FLOOR_YEARS_BACK, 1, 1)
            self._set_anchor(anchor)
            backfill["probe_done"] = True
            self._sync_state_note("probe", "probe unsettled after max attempts; "
                                           f"anchor set to floor {anchor}")
            return
        backfill["probe_attempts"] = attempts + 1
        self.save_state()
        anchor = self._sparse_probe()
        if anchor is None:
            self._sync_state_note("probe", "sparse probe incomplete; will re-probe next fire")
            return
        self._set_anchor(anchor)
        backfill["probe_done"] = True
        self._sync_state_note("probe", f"anchor set to {anchor}")

    def _set_anchor(self, anchor: dt.date) -> None:
        self._state["anchor"] = anchor.isoformat()
        self.store.set_meta("anchor", anchor.isoformat())
        self.save_state()

    def anchor(self) -> dt.date | None:
        raw = self._state.get("anchor")
        if not raw:
            raw = self.store.get_meta("anchor")
        if not raw:
            return None
        try:
            return dt.date.fromisoformat(str(raw)[:10])
        except ValueError:
            return None

    def _stage_activities(self) -> None:
        """Stage 1: page search_activities by start offset into the index."""
        backfill = self._state["backfill"]
        if backfill.get("activities_page_complete"):
            self._complete_stage(1)
            return
        offset = int(backfill.get("activity_offset", 0))
        try:
            while True:
                self._check_stop()
                records = self._upstream(
                    "activities",
                    lambda o=offset: self.client.search_activities_page(o, PAGE_SIZE))
                for record in records or []:
                    aid = record.get("activityId") if isinstance(record, dict) else None
                    if not isinstance(aid, int):
                        continue
                    if self.store.has_activity(aid):
                        continue  # idempotent: skip if stored (§4.5)
                    self.store.write_json_atomic(
                        self.store.activity_dir(aid) / "search-record.json", record)
                    self.store.upsert_activity_search(record, utc_now_iso())
                if not records or len(records) < PAGE_SIZE:
                    backfill["activities_page_complete"] = True
                    self._complete_stage(1)
                    return
                offset += len(records)
                backfill["activity_offset"] = offset
                self._touch_progress()
                self.save_state()
        except CircuitOpen:
            self.save_state()

    def _stage_activity_payloads(self) -> None:
        """Stage 2: detail/workouts/ZIP per activity, newest first, resumable."""
        while True:
            self._check_stop()
            pending = self.store.activities_pending_payloads(limit=50)
            if not pending:
                self._complete_stage(2)
                return
            for activity_id in pending:
                self._check_stop()
                try:
                    self._fetch_activity_payloads(activity_id, zip_gate=False)
                except CircuitOpen:
                    return

    def _stage_ranged(self) -> None:
        """Stage 3: ranged families from anchor A to now in canonical chunks."""
        anchor = self.anchor()
        if anchor is None:
            return  # the probe must settle first; next fire re-enters here
        today = local_today()
        self._failed_chunks = {}
        all_done = True
        for family_spec in families.RANGED_FAMILIES:
            family = family_spec.name
            self._check_stop()
            if self._absent_skip(family):
                continue  # absent families recheck on their own schedule
            for chunk_start, chunk_end in families.canonical_chunks(
                    anchor, family_spec.cap_days, anchor, today):
                self._check_stop()
                if self.store.coverage_row(family, chunk_start, chunk_end):
                    continue
                try:
                    self._fetch_ranged_unit(family, chunk_start, chunk_end)
                except CircuitOpen:
                    all_done = False
                    break
                except UpstreamFailure as exc:
                    # one refused chunk costs one chunk, never the family
                    self._chunk_failure(family, exc, chunk_start, chunk_end)
            # the family is done when its whole grid is covered (this pass or
            # an earlier one) — not merely "nothing was fetched". A chunk the
            # API refused on THIS pass is recorded and retried by the gap
            # pass; it must not stall the stage for ever.
            for chunk_start, chunk_end in families.canonical_chunks(
                    anchor, family_spec.cap_days, anchor, today):
                if self.store.coverage_row(family, chunk_start, chunk_end):
                    continue
                if (chunk_start, chunk_end) in self._failed_chunks.get(family, ()):
                    continue
                all_done = False
                break
        if all_done:
            self._complete_stage(3)

    def _stage_perday(self) -> None:
        """Stage 4: per-day families over the data-bearing era (OD-7 anchor)."""
        anchor = self.anchor()
        if anchor is None:
            return
        today = local_today()
        all_done = True
        for family in families.PERDAY_FAMILIES_ARCHIVE:
            self._check_stop()
            if self._absent_skip(family):
                continue
            cursor = self._state["backfill"]["perday_cursor"].get(family)
            day = (dt.date.fromisoformat(cursor) + dt.timedelta(days=1)
                   if cursor else anchor)
            while day <= today:
                self._check_stop()
                if self.store.has_daily_row(family, day):
                    self._advance_perday_cursor(family, day)
                    day += dt.timedelta(days=1)
                    continue
                try:
                    self._fetch_perday_unit(family, day, advance_cursor=True)
                except CircuitOpen:
                    all_done = False
                    break
                except UpstreamFailure as exc:
                    # one refused day costs a day: the cursor does not advance
                    # past it, so the next fire retries it, and the stage can
                    # still complete for everything else
                    self._chunk_failure(family, exc)
                day += dt.timedelta(days=1)
            if day <= today:
                all_done = False
        if all_done:
            self._complete_stage(4)

    def _stage_points(self) -> None:
        """Stage 5: the three point reads."""
        if self._state["backfill"].get("point_done"):
            self._complete_stage(5)
            return
        for name in families.POINT_NAMES:
            self._check_stop()
            if self.store.point_path(name).exists():
                continue
            try:
                self._fetch_point_unit(name)
            except CircuitOpen:
                continue
            except UpstreamFailure as exc:
                self._chunk_failure(f"point:{name}", exc)
                continue
        self._state["backfill"]["point_done"] = True
        self._complete_stage(5)

    # ---------------------------------------------------------- nightly fire

    def _drop_offgrid_chunks(self) -> None:
        """Drop chunk rows that belong to a superseded canonical grid (§3.2).

        A family's cap re-partitions the grid, so rows written under the old
        cap are unreadable for ever while still counting towards coverage -
        and the empty-array rows a parameter bug leaves behind are worse than
        useless, because they claim evidence of emptiness. Drop the off-grid
        rows once per cap per family, and never a chunk that carries data.

        Runs before the backfill so stage 3 refills the new grid in the same
        fire; dropping anything also puts stage 3 back on the queue, because a
        family whose backfill had already finished would otherwise never be
        refetched.
        """
        anchor = self.anchor()
        if anchor is None:
            return
        seen = self._state.get("ranged_grid")
        if not isinstance(seen, dict):        # corrupt state must not wedge the run
            seen = self._state["ranged_grid"] = {}
        changed = False
        for family_spec in families.RANGED_FAMILIES:
            family = family_spec.name
            cap = family_spec.cap_days
            # the marker carries the anchor too: a re-probed anchor re-partitions
            # the grid without touching the cap
            marker = {"cap": cap, "anchor": anchor.isoformat()}
            if seen.get(family) == marker:
                continue
            if self._absent_skip(family):
                continue          # rows of an absent family are rebuilt on recheck
            try:
                result = self.store.drop_offgrid_chunks(family, cap, anchor)
            except (StoreError, ValueError) as exc:
                log.warning("grid check failed for %s: %s", family, exc)
                continue
            seen[family] = marker
            changed = True
            if not (result["dropped"] or result["kept"] or result["unreadable"]):
                continue
            note = (f"{family} cap {cap}d: dropped {result['dropped']} off-grid "
                    f"chunks, kept {result['kept']} with data, "
                    f"{result['unreadable']} unreadable")
            self._sync_state_note("grid-repartition", note)
            log.info("%s", note)
            if result["dropped"]:
                self._requeue_ranged_stage()
        if changed:
            self.save_state()

    def _requeue_ranged_stage(self) -> None:
        """Stage 3 must run again after its grid lost chunks (§4.2)."""
        stages = self._state["backfill"].setdefault("stages_complete", [])
        if 3 in stages:
            stages.remove(3)
            self._state["backfill"]["state"] = "running"
            self._sync_state_note("backfill", "stage 3 requeued (grid re-partition)")

    def run_nightly(self) -> None:
        """The 04:17 fire (§4.2 runner composition): on backfill nights the
        backfill runs first under the shared budget; the sweep runs on budget
        remaining, or is skipped when the backfill consumed the budget; after
        the backfill completes, the fire is the sweep plus gap backfill."""
        with self._guarded_run("nightly"):
            self._state["runs"]["last_nightly"] = {
                "started_at": utc_now_iso(), "date": local_today().isoformat(),
            }
            self.save_state()
            try:
                self._drop_offgrid_chunks()
                if self.backfill_incomplete():
                    self._backfill_body()
                if self._budget_left():
                    self._sweep_body()
                if not self.backfill_incomplete():
                    if self._weekly_verify_due():
                        self._weekly_body()
                    self._gap_body()
            finally:
                self._state["runs"]["last_run"] = {
                    "kind": "nightly", "ended_at": utc_now_iso(),
                    "calls": self._calls_used,
                }
                self.save_state()

    # ------------------------------------------------------------- sweep (§4.2)

    def run_sweep(self) -> None:
        with self._guarded_run("sweep"):
            self._sweep_body()

    def _sweep_body(self) -> None:
        """Nightly sweep: trailing 32-day window for all ranged families in
        canonical chunks, per-day families over the same window, arrival-safe
        activity paging, point-read tail (§4.2)."""
        try:
            self._sweep_ranged()
            self._sweep_perday()
            new_ids = self._arrival_safe_paging(page_cap=SWEEP_PAGE_CAP)
            for activity_id in new_ids:
                self._check_stop()
                try:
                    self._fetch_activity_payloads(activity_id, zip_gate=True)
                except CircuitOpen:
                    continue
            self._sweep_points()
        except StopRequested:
            self._sync_state_note("sweep", "stop requested (shutdown)")
        except BudgetExhausted:
            self._sync_state_note("sweep", "run budget spent")
        except StoreError as exc:
            self._note_error(f"sweep store I/O error: {exc}")
            log.warning("sweep degraded by store I/O error: %s", exc)
        finally:
            self._state["runs"]["last_run"] = {
                "kind": "sweep", "ended_at": utc_now_iso(), "calls": self._calls_used,
            }
            self.save_state()

    def _sweep_ranged(self) -> None:
        anchor = self.anchor()
        if anchor is None:
            return
        today = local_today()
        window_start = today - dt.timedelta(days=SWEEP_TRAILING_DAYS - 1)
        for family_spec in families.RANGED_FAMILIES:
            family = family_spec.name
            self._check_stop()
            if self._absent_skip(family):
                continue
            for chunk_start, chunk_end in families.canonical_chunks(
                    anchor, family_spec.cap_days, window_start, today):
                self._check_stop()
                try:
                    self._fetch_ranged_unit(family, chunk_start, chunk_end,
                                            overwrite=True)
                except CircuitOpen:
                    break
                except UpstreamFailure as exc:
                    self._chunk_failure(family, exc, chunk_start, chunk_end)

    def _sweep_perday(self) -> None:
        today = local_today()
        start = today - dt.timedelta(days=SWEEP_TRAILING_DAYS - 1)
        for family in families.PERDAY_FAMILIES_ARCHIVE:
            self._check_stop()
            if self._absent_skip(family):
                continue
            day = start
            while day <= today:
                self._check_stop()
                try:
                    self._fetch_perday_unit(family, day, advance_cursor=False)
                except CircuitOpen:
                    break
                except UpstreamFailure as exc:
                    self._chunk_failure(family, exc)
                day += dt.timedelta(days=1)

    def _sweep_points(self) -> None:
        for name in families.POINT_NAMES:
            self._check_stop()
            try:
                self._fetch_point_unit(name)
            except CircuitOpen:
                continue
            except UpstreamFailure as exc:
                self._chunk_failure(f"point:{name}", exc)
                continue

    def _arrival_safe_paging(self, *, page_cap: int) -> list[int]:
        """Newest-first search paging with activity_id dedupe (§4.2).

        Stops at the first fully-known page or the page safety cap; the
        page-depth cursor resets to 0 whenever a page yields any new id, and
        sync-state records the deepest page scanned.
        """
        new_ids: list[int] = []
        pages_scanned = 0
        depth = 0
        offset = 0
        try:
            while pages_scanned < page_cap:
                self._check_stop()
                records = self._upstream(
                    "activities",
                    lambda o=offset: self.client.search_activities_page(o, PAGE_SIZE))
                if not records:
                    break
                fresh = 0
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    aid = record.get("activityId")
                    if not isinstance(aid, int):
                        continue
                    if self.store.has_activity(aid):
                        continue
                    self.store.write_json_atomic(
                        self.store.activity_dir(aid) / "search-record.json", record)
                    self.store.upsert_activity_search(record, utc_now_iso())
                    new_ids.append(aid)
                    fresh += 1
                if fresh:
                    depth = 0  # page-depth cursor resets on any new id (§4.2)
                else:
                    depth += 1
                pages_scanned += 1
                offset += len(records)
                if len(records) < PAGE_SIZE:
                    break
        except CircuitOpen:
            pass
        except (BudgetExhausted, StopRequested):
            raise
        self._state["backfill"]["deepest_page_scanned"] = max(
            int(self._state["backfill"].get("deepest_page_scanned", 0)),
            pages_scanned if depth else depth)
        self.save_state()
        return new_ids

    # --------------------------------------------------- weekly verify (OD-8)

    def _weekly_verify_due(self) -> bool:
        last = self._state.get("weekly_verify_last")
        if not last:
            return True
        parsed = parse_ts(str(last)) or _parse_date_only(str(last))
        if parsed is None:
            return True
        return (self.clock() - parsed.timestamp()) >= WEEKLY_VERIFY_SECONDS

    def run_weekly_verify(self) -> None:
        with self._guarded_run("weekly_verify"):
            self._weekly_body()

    def _weekly_body(self) -> None:
        """OD-8: re-fetch detail/workouts/ZIP for the newest 30 activities;
        the sha256 gate catches an edit (§4.5)."""
        try:
            for activity_id in self.store.newest_activity_ids(WEEKLY_VERIFY_SIZE):
                self._check_stop()
                try:
                    self._fetch_activity_payloads(activity_id, zip_gate=True)
                except CircuitOpen:
                    continue
                except UpstreamFailure as exc:
                    self._note_error(f"weekly verify: {exc}")
                    continue
        except StopRequested:
            self._sync_state_note("weekly_verify", "stop requested (shutdown)")
        except BudgetExhausted:
            self._sync_state_note("weekly_verify", "run budget spent")
        else:
            # only a completed pass counts: a stopped or budget-cut verify
            # must run again next fire, not sleep for another 7 days
            self._state["weekly_verify_last"] = utc_now_iso()
        finally:
            self.save_state()

    # -------------------------------------------------------- gap backfill

    def run_gap_backfill(self) -> None:
        with self._guarded_run("gap_backfill"):
            try:
                self._gap_body()
            except StopRequested:
                self._sync_state_note("gap_backfill", "stop requested (shutdown)")

    def _gap_body(self) -> None:
        """Nightly, after the sweep: scan daily_records and coverage for
        missing dates/windows, refill oldest-first within the run budget, then
        re-run the activity paging to the 20-page safety cap (§4.2)."""
        anchor = self.anchor()
        today = local_today()
        if anchor is not None:
            for family_spec in families.RANGED_FAMILIES:
                family = family_spec.name
                self._check_stop()
                if self._absent_skip(family):
                    continue
                for chunk_start, chunk_end in families.canonical_chunks(
                        anchor, family_spec.cap_days, anchor, today):
                    self._check_stop()
                    if self.store.coverage_row(family, chunk_start, chunk_end):
                        continue
                    try:
                        self._fetch_ranged_unit(family, chunk_start, chunk_end)
                    except CircuitOpen:
                        break
                    except UpstreamFailure as exc:
                        self._chunk_failure(family, exc, chunk_start, chunk_end)
            for family in families.PERDAY_FAMILIES_ARCHIVE:
                self._check_stop()
                if self._absent_skip(family):
                    continue
                day = anchor
                while day <= today:
                    self._check_stop()
                    if self.store.has_daily_row(family, day):
                        day += dt.timedelta(days=1)
                        continue
                    try:
                        self._fetch_perday_unit(family, day, advance_cursor=True)
                    except CircuitOpen:
                        break
                    except UpstreamFailure as exc:
                        self._chunk_failure(family, exc)
                    day += dt.timedelta(days=1)
        try:
            new_ids = self._arrival_safe_paging(page_cap=GAP_PAGE_CAP)
        except StopRequested:
            raise
        except BudgetExhausted:
            new_ids = []
        for activity_id in new_ids:
            self._check_stop()
            try:
                self._fetch_activity_payloads(activity_id, zip_gate=True)
            except CircuitOpen:
                continue

    # ---------------------------------------------------- hourly tier (OD-3)

    def run_hourly(self) -> None:
        with self._guarded_run("hourly"):
            try:
                self._hourly_body()
            except StopRequested:
                self._sync_state_note("hourly", "stop requested (shutdown)")

    def _hourly_body(self) -> None:
        """Hourly tier (§4.2): ranged families over yesterday..today, per-day
        families over the same 2 days, one page of arrival-safe activity
        paging. Implemented but DISABLED until the phase-5 verdict (OD-3/M1):
        the cadence loop only fires it when GARMIN_SYNC_HOURLY is truthy."""
        anchor = self.anchor()
        today = local_today()
        if anchor is not None:
            yesterday = today - dt.timedelta(days=1)
            for family_spec in families.RANGED_FAMILIES:
                family = family_spec.name
                self._check_stop()
                if self._absent_skip(family):
                    continue
                for chunk_start, chunk_end in families.canonical_chunks(
                        anchor, family_spec.cap_days, yesterday, today):
                    self._check_stop()
                    try:
                        self._fetch_ranged_unit(family, chunk_start, chunk_end,
                                                overwrite=True)
                    except CircuitOpen:
                        break
                    except UpstreamFailure as exc:
                        self._chunk_failure(family, exc)
                        break
            for family in families.PERDAY_FAMILIES_ARCHIVE:
                self._check_stop()
                if self._absent_skip(family):
                    continue
                for day in (yesterday, today):
                    self._check_stop()
                    try:
                        self._fetch_perday_unit(family, day, advance_cursor=False)
                    except CircuitOpen:
                        break
                    except UpstreamFailure as exc:
                        self._chunk_failure(family, exc)
        try:
            new_ids = self._arrival_safe_paging(page_cap=1)
        except StopRequested:
            raise
        except BudgetExhausted:
            new_ids = []
        for activity_id in new_ids:
            self._check_stop()
            try:
                self._fetch_activity_payloads(activity_id, zip_gate=True)
            except CircuitOpen:
                continue
        self._state["runs"]["last_run"] = {
            "kind": "hourly", "ended_at": utc_now_iso(), "calls": self._calls_used,
        }
        self.save_state()

    # ----------------------------------------------------- sparse probe (OD-7)

    def _sparse_probe(self) -> dt.date | None:
        """Find the data-bearing era across ALL ranged families (§3.2, OD-7).

        Probes are 28-day ranged windows (every cap >= 28). Within a known
        data-bearing year the 12 month-start windows cover every day of the
        year, so the per-family era is blind-spot free; the quarterly samples
        are only a cheap pre-filter. Errors on old windows follow the §3.2
        pre-era semantics (400/404 = no data). Returns the earliest era start
        found, or None when the probe could not settle (budget spent / every
        family errored) — the caller retries next fire.
        """
        started = self._calls_used
        best: dt.date | None = None
        for family_spec in families.RANGED_FAMILIES:
            if self._calls_used - started >= PROBE_BUDGET_CALLS:
                return None  # unsettled: re-probe next fire (cheap, idempotent)
            if self._absent_skip(family_spec.name):
                continue
            try:
                era = self._probe_family_era(family_spec.name)
            except (BudgetExhausted, StopRequested):
                return None
            except CircuitOpen:
                continue
            except UpstreamFailure:
                continue
            if era is not None and (best is None or era < best):
                best = era
        return best

    def _probe_family_era(self, family: str) -> dt.date | None:
        today = local_today()
        floor_year = today.year - PROBE_FLOOR_YEARS_BACK
        era: dt.date | None = None
        year = today.year
        while year >= floor_year:
            self._check_stop()
            if year == today.year:
                # The current year is scanned from its first window directly:
                # its Nov/Dec tail is invisible to the quarterly samples
                # (Jan/Apr/Jul/Oct).
                year_has_data = True
            else:
                year_has_data = self._year_quarterly_has_data(family, year)
            if year_has_data:
                window = self._first_data_window(family, year)
                if window is not None:
                    candidate = self._halve_window(family, window[0], window[1])
                    if era is None or candidate < era:
                        era = candidate
                year -= 1
                continue
            if era is not None:
                # Boundary year below found data: close the quarterly filter's
                # blind spots with one full-year window scan before concluding
                # empty.
                window = self._first_data_window(family, year)
                if window is not None:
                    candidate = self._halve_window(family, window[0], window[1])
                    if era is None or candidate < era:
                        era = candidate
                    year -= 1
                    continue
                break  # first truly empty year below found data bounds the era
            year -= 1  # nothing found yet; keep walking down
        return era

    def _first_data_window(self, family: str, year: int):
        """Earliest data-bearing 28-day window of a year, contiguous from Jan 1.

        The windows tile the year with no gap and no overlap, so every day of
        the year lies inside exactly one of them. Tiling from the MONTH starts
        (the shape this used to have) leaves the 29th-31st of each month inside
        no window at all: a 6-day era beginning on one of those days anchored
        to the next month, which both lost those days and made the anchor
        assertion in test_backfill_full_run_completes fail on Saturdays and
        Sundays — a real blind spot, not a date-coupled test artifact.

        The last window is clipped to Dec 31 so a probe never reads data that
        belongs to the following year.
        """
        jan1 = dt.date(year, 1, 1)
        # never tile past today: a window that starts in the future is not a
        # pre-era probe, it is a question with no answer
        dec31 = min(dt.date(year, 12, 31), local_today())
        span = dt.timedelta(days=families.PROBE_WINDOW_DAYS)
        start = jan1
        while start <= dec31:
            self._check_stop()
            end = min(start + span - dt.timedelta(days=1), dec31)
            if self._probe_window(family, start, end):
                return (start, end)
            start += span
        return None

    def _year_quarterly_has_data(self, family: str, year: int) -> bool:
        for month in (1, 4, 7, 10):
            try:
                if self._probe_window(family, dt.date(year, month, 1)):
                    return True
            except ValueError:
                continue
        return False

    def _probe_window(self, family: str, start: dt.date,
                      end: dt.date | None = None) -> bool:
        """True when one probe window carries data (pre-era 4xx = no, §3.2)."""
        if end is None:
            end = start + dt.timedelta(days=families.PROBE_WINDOW_DAYS - 1)
        try:
            data = self._upstream(family, lambda: self.client.fetch_ranged_archive(
                family, start, end), record=False)
        except ValueError:
            # the window itself is invalid locally (e.g. it starts after
            # today); that says nothing about the family
            return False
        except Exception as exc:  # noqa: BLE001
            status = getattr(exc, "status_code", None)
            if isinstance(status, int) and status in (400, 404):
                # Measured 2026-12-06: a pre-era window answers 200 with an
                # empty payload for every family, so this branch should never
                # fire. If it does, say so - silently reading a rejection as
                # "no data" is how a wrong cap mis-anchored the era probe.
                self.client.record_family_ok(family)
                note = (f"{family} probe {start}..{end}: {status} read as an "
                        f"empty era")
                self._sync_state_note("probe-4xx", note)
                log.warning("%s", note)
                return False
            if isinstance(exc, (CircuitOpen, BudgetExhausted, StopRequested)):
                raise
            self.client.record_family_error(family, exc)
            raise UpstreamFailure(family, exc) from exc
        return has_data(data)

    def _halve_window(self, family: str, start: dt.date, end: dt.date) -> dt.date:
        """Narrow a data-bearing window to <= 7 days; return its start.

        Invariant: the family's earliest data lies in [start, end], so the
        returned start is never after it (anchor biased early = safe, §3.2).
        """
        while (end - start).days + 1 > 7:
            self._check_stop()
            mid = start + dt.timedelta(days=(end - start).days // 2)
            try:
                lower_has = self._probe_window(family, start, mid)
            except UpstreamFailure:
                break
            if lower_has:
                end = mid
            else:
                start = mid + dt.timedelta(days=1)
        return start

    # ------------------------------------------------------------- run guard

    def _check_stop(self) -> None:
        if self.stop.is_set():
            raise StopRequested("stop requested")

    class _Guard:
        def __init__(self, engine: "SyncEngine", kind: str) -> None:
            self.engine = engine
            self.kind = kind

        def __enter__(self) -> "SyncEngine._Guard":
            if not self.engine.run_lock.acquire(blocking=False):
                raise SkippedRun(f"another engine run is active; {self.kind} skipped")
            self.engine._calls_used = 0
            self.engine._last_call_start = 0.0
            self.engine._failed_families = set()
            self.engine._current_run = self.kind
            self.engine._state["runs"]["started_at"] = utc_now_iso()
            self.engine.touch_heartbeat("running", self.kind, force=True)
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            self.engine.run_lock.release()
            self.engine._current_run = None
            try:
                self.engine.touch_heartbeat("idle", None, force=True)
            except Exception:  # noqa: BLE001 — a heartbeat must never mask the run
                log.warning("run-end heartbeat failed", exc_info=True)
            if exc_type is not None and not issubclass(
                    exc_type, (BudgetExhausted, SkippedRun, StopRequested)):
                # Guard: a crashing run kills only this run (§4.1, §7.5).
                self.engine._note_error(f"sync {self.kind} crashed: {exc!r}")
                try:
                    self.engine.save_state()
                except StoreError:
                    pass
                log.exception("sync %s crashed (isolated; tools keep serving)", self.kind)
                return True  # swallow: the task never propagates
            return False

    def _guarded_run(self, kind: str) -> "SyncEngine._Guard":
        return self._Guard(self, kind)

    # ------------------------------------------------------------- run stats

    def run_stats(self) -> dict[str, Any]:
        return {"calls_used": self._calls_used, "max_calls": self.max_calls,
                "pacing_s": self.pacing_s, "hourly_enabled": self.hourly_enabled,
                "runs": dict(self._state.get("runs", {})),
                "backfill": self.backfill_progress(),
                "anchor": self._state.get("anchor"),
                "circuits": self.open_circuits(),
                "absent_families": dict(self._state.get("absent_families", {})),
                "last_error": self._state.get("last_error")}


def _probe_slices(chunk_start: dt.date,
                  chunk_end: dt.date) -> list[tuple[dt.date, dt.date]]:
    """Every PRE_ERA_PROBE_DAYS-long slice of a window, tail included.

    Corroborating a 4xx before it is written as an empty chunk: the marker has
    to be earned by the whole window, not by its emptiest head.
    """
    out: list[tuple[dt.date, dt.date]] = []
    day = chunk_start
    while day <= chunk_end:
        slice_end = min(day + dt.timedelta(days=PRE_ERA_PROBE_DAYS - 1), chunk_end)
        out.append((day, slice_end))
        if slice_end >= chunk_end:
            break
        day = slice_end + dt.timedelta(days=1)
    return out


def _parse_date_only(value: str) -> dt.datetime | None:
    try:
        return dt.datetime.combine(dt.date.fromisoformat(value[:10]), dt.time(0, 0),
                                   tzinfo=dt.timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Cadence task wiring (FastMCP lifespan; §4.1)
# ---------------------------------------------------------------------------

_ENGINE: SyncEngine | None = None
_TASK: asyncio.Task | None = None
_ENGINE_LOCK = threading.Lock()
_STOP = threading.Event()


def engine() -> SyncEngine | None:
    return _ENGINE


def request_stop() -> None:
    """Ask the loop and any in-flight run to stop (process shutdown)."""
    _STOP.set()
    if _ENGINE is not None:
        _ENGINE.stop.set()


def reset_for_tests() -> None:
    global _ENGINE, _TASK
    with _ENGINE_LOCK:
        task, _TASK = _TASK, None
        _ENGINE = None
    _STOP.clear()
    if task is not None and not task.done():
        try:
            task.cancel()
        except RuntimeError:  # its loop is already closed
            pass


def start_cadence_task() -> asyncio.Task | None:
    """Ensure the cadence task is running; return it (None when gated off).

    Sync runs only when the store dir is set and the mode is live_only or
    read_through (§5.1): mode off means the PR alone changes nothing — no
    background calls at all.

    Idempotent and re-arming: this is called from the FastMCP lifespan, which
    the MCP SDK enters once per client SESSION, not once per process (the
    streamable-http transport runs ``Server.run()`` per session — see
    mcp/server/streamable_http_manager.py). A single session ending used to
    leave the loop stopped forever while the engine object survived, so the
    next session's call returned None and sync stayed dead until the
    container restarted (the Nov 21 stall). A live task is reused; a stopped
    one is replaced. The STOP flag is cleared here, never left behind.
    """
    from garmin_mcp import readpath

    store = readpath.store()
    mode = readpath.mode()
    if store is None or mode not in ("live_only", "read_through"):
        return None
    global _ENGINE, _TASK
    with _ENGINE_LOCK:
        loop = asyncio.get_running_loop()
        if (_TASK is not None and not _TASK.done()
                and not _TASK.cancelling()
                and _TASK.get_loop() is loop):
            return _TASK
        if _TASK is not None and not _TASK.done():
            # bound to a loop that is gone (or being cancelled): never reuse it
            log.warning("garmin sync cadence task is not usable in this loop; "
                        "starting a new one")
        _STOP.clear()
        if _ENGINE is None:
            _ENGINE = SyncEngine(store)
        else:
            if not _ENGINE.run_lock.locked():
                # a re-armed loop must not inherit a stop; while an abandoned
                # run still holds the lock, let it observe the stop first
                _ENGINE.stop.clear()
        _ENGINE.touch_heartbeat("idle", force=True)
        _TASK = asyncio.ensure_future(_cadence_loop(_ENGINE))
        _TASK.add_done_callback(_cadence_finished)
        return _TASK


def _cadence_finished(task: asyncio.Task) -> None:
    """Log why the loop ended (it must never end silently, §4.1)."""
    if task.cancelled():
        log.warning("garmin sync cadence task cancelled (re-armed on next start)")
        return
    exc = task.exception()
    if exc is not None:
        log.error("garmin sync cadence task ended with an exception; "
                  "re-armed on next start", exc_info=exc)
    else:
        log.warning("garmin sync cadence task returned; re-armed on next start")


def cadence_status() -> dict[str, Any]:
    """Liveness of the in-process loop, for the additive api_status block.

    ``api_status`` is answered by the process that owns the engine, so
    "engine_present: false" is direct evidence that nothing is syncing — the
    old status rendered a dead loop exactly like an idle one.
    """
    task = _TASK
    heartbeat = dict((_ENGINE.state.get("heartbeat") or {})) if _ENGINE else {}
    tick = parse_ts(heartbeat.get("tick_at"))
    age: int | None = None
    if tick is not None:
        age = max(0, round((dt.datetime.now(dt.timezone.utc) - tick).total_seconds()))
    return {
        "engine_present": _ENGINE is not None,
        "task_alive": bool(task is not None and not task.done()),
        "stop_requested": _STOP.is_set(),
        "heartbeat": heartbeat or None,
        "heartbeat_age_s": age,
    }


async def _cadence_loop(engine_ref: SyncEngine) -> None:
    """Asyncio timer inside the task: nightly 04:17 local (+ hourly :43 when
    enabled), deploy-time backfill first (M4). Fires run in worker threads so
    the event loop stays responsive; runs are sequential by the engine lock."""
    loop = asyncio.get_running_loop()
    log.info("garmin sync cadence started (hourly tier %s)",
             "ENABLED" if engine_ref.hourly_enabled else "disabled (OD-3)")
    engine_ref.touch_heartbeat("idle", force=True)
    try:
        await loop.run_in_executor(
            None, _guarded_thread(engine_ref.run_deploy_backfill))
    except asyncio.CancelledError:
        # the first and longest fire: a cancel here must stop the run too
        _STOP.set()
        engine_ref.stop.set()
        raise
    except Exception:  # noqa: BLE001 — startup backfill must never kill the task
        log.exception("deploy backfill crashed (isolated)")
    last_nightly_date: str | None = None
    last_hourly_hour: tuple[dt.date, int] | None = None
    while not _STOP.is_set():
        try:
            await asyncio.sleep(CADENCE_TICK_S)
            if _STOP.is_set():
                return
            engine_ref.touch_heartbeat("idle")
            now = dt.datetime.now().astimezone()
            today = now.date()
            due_nightly = (
                (now.hour, now.minute) >= (NIGHTLY_HOUR, NIGHTLY_MINUTE)
                and last_nightly_date != today.isoformat()
            )
            due_hourly = (
                engine_ref.hourly_enabled
                and now.minute >= HOURLY_MINUTE
                and last_hourly_hour != (today, now.hour)
            )
            if engine_ref.run_lock.locked():
                continue  # a run is active; never parallel
            if due_nightly:
                last_nightly_date = today.isoformat()
                await loop.run_in_executor(
                    None, _guarded_thread(engine_ref.run_nightly))
            elif due_hourly:
                last_hourly_hour = (today, now.hour)
                await loop.run_in_executor(
                    None, _guarded_thread(engine_ref.run_hourly))
        except asyncio.CancelledError:
            _STOP.set()
            engine_ref.stop.set()  # a run in the executor must abort too
            return
        except Exception:  # noqa: BLE001 — the cadence task itself must not die
            log.exception("cadence loop iteration failed (continuing)")
            await asyncio.sleep(5)


def _guarded_thread(run: Callable[[], Any]) -> Callable[[], Any]:
    def _runner() -> None:
        try:
            run()
        except Exception:  # noqa: BLE001 — guarded: logged, never propagated
            log.exception("engine run crashed (isolated; tools keep serving)")
    return _runner
