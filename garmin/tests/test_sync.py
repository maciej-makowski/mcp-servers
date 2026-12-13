"""Sync engine (design §4): budget, pacing, circuits, backfill stages,
sweep, arrival-safe paging, gap backfill, hourly tier gate, weekly verify,
and the §7.5 acceptance test: a crashing sync task must leave the seven
tools serving live."""
import asyncio
import contextlib
import datetime as dt
import json
import time

import pytest

import garmin_mcp.cache as cache_mod
from garmin_mcp import client, readpath, sync, tools
from garmin_mcp.sync import BudgetExhausted, CircuitOpen, SyncEngine
from storekit import (FakeClock, FakeClient, FakeStatusException, FakeToken,
                      SleepingClock, load_fixture, make_store)

DAY = dt.date(2026, 11, 10)


@pytest.fixture()
def clean_state(monkeypatch):
    monkeypatch.setattr(cache_mod.time, "sleep", lambda s: None)  # no real backoff waits
    monkeypatch.delenv("GARMIN_API_KEY", raising=False)
    monkeypatch.delenv(sync.ENV_HOURLY, raising=False)
    readpath.reset_for_tests(None, "off")
    sync.reset_for_tests()
    client._FAMILY_ERRORS.clear()
    tools.CACHE.clear()
    yield
    readpath.reset_for_tests(None, "off")
    sync.reset_for_tests()
    client._FAMILY_ERRORS.clear()
    tools.CACHE.clear()


def engine(store, fake, clock=None, pacing=0.0, max_calls=1500, hourly=None,
           sleep=None):
    return SyncEngine(
        store, client_module=fake, max_calls=max_calls, pacing_s=pacing,
        hourly_enabled=hourly, clock=(clock or FakeClock()).time,
        sleep=(sleep or (lambda s: None)))


def era_script(era_start: dt.date, era_end: dt.date):
    """Window-aware ranged script: data for any window touching
    [era_start, era_end], empty for the rest (the §3.2 empty-array
    semantics). A family with no data uses an empty era far in the future."""
    def _script(family, start, end):
        if end >= era_start and start <= era_end:
            return [{"calendarDate": max(start, era_start).isoformat(), "v": 1}]
        return []
    return _script


EMPTY_ERA = (dt.date(9999, 9, 9), dt.date(9999, 9, 9))


def test_budget_aborts_cleanly_and_resumes(tmp_path, clean_state, monkeypatch):
    # Ranged fetches are clipped to today, so a drifting clock would turn the
    # second chunk into a no-op and the budget assertion would prove nothing.
    monkeypatch.setattr(sync, "local_today", lambda: dt.date(2027, 1, 10))
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake, max_calls=1)
    eng._fetch_ranged_unit("steps", DAY, DAY + dt.timedelta(days=27))
    assert store.coverage_row("steps", DAY, DAY + dt.timedelta(days=27)) is not None
    with pytest.raises(BudgetExhausted):
        eng._fetch_ranged_unit("steps", DAY + dt.timedelta(days=28),
                               DAY + dt.timedelta(days=55))
    # resume on the next run: stored, watermark advanced
    eng2 = engine(store, fake, max_calls=5)
    eng2._fetch_ranged_unit("steps", DAY + dt.timedelta(days=28),
                            DAY + dt.timedelta(days=55))
    assert store.coverage_row("steps", DAY + dt.timedelta(days=28),
                              DAY + dt.timedelta(days=55)) is not None
    assert eng2.state["watermarks"]["steps"]["chunk_end"] == \
        (DAY + dt.timedelta(days=55)).isoformat()


def test_pacing_floor_between_calls(tmp_path, clean_state):
    fake = FakeClient()
    clock = FakeClock()
    sleeper = SleepingClock(clock)
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake, clock=clock, pacing=2.0, sleep=sleeper.sleep)
    eng._upstream("steps", lambda: [{"calendarDate": "2026-11-10"}])
    eng._upstream("steps", lambda: [{"calendarDate": "2026-11-11"}])
    # the second call waited out the 2 s floor (the first call waits none)
    assert sleeper.sleeps and 1.0 <= sleeper.sleeps[0] <= 2.0, sleeper.sleeps


def test_circuit_opens_doubles_and_caps(tmp_path, clean_state):
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake, clock=clock, max_calls=100)
    # three attempts all 429 (survives the existing backoff semantics)
    fake.ranged_script["steps"] = [FakeStatusException(429)] * 3
    with pytest.raises(FakeStatusException):
        eng._upstream("steps", lambda: fake._next(fake.ranged_script["steps"], "w"))
    assert eng.circuit_open("steps")
    entry = eng.state["circuits"]["steps"]
    assert entry["failures"] == 1
    until = dt.datetime.fromisoformat(entry["open_until"])
    assert (until - clock.utc()).total_seconds() == pytest.approx(1800, abs=2)
    # while open, calls are refused without touching upstream
    calls_before = len(fake.ranged_calls)
    with pytest.raises(CircuitOpen):
        eng._upstream("steps", lambda: [])
    assert len(fake.ranged_calls) == calls_before
    # after the circuit expires, a surviving failure doubles to 60 min
    clock.advance(1801)
    fake.ranged_script["steps"] = [FakeStatusException(429)] * 3
    with pytest.raises(FakeStatusException):
        eng._upstream("steps", lambda: fake._next(fake.ranged_script["steps"], "w"))
    until2 = dt.datetime.fromisoformat(eng.state["circuits"]["steps"]["open_until"])
    assert (until2 - clock.utc()).total_seconds() == pytest.approx(3600, abs=2)
    # the doubling sequence caps at 6 h
    for _ in range(4):
        clock.advance(21601)
        fake.ranged_script["steps"] = [FakeStatusException(429)] * 3
        try:
            eng._upstream("steps", lambda: fake._next(fake.ranged_script["steps"], "w"))
        except FakeStatusException:
            pass
    until_last = dt.datetime.fromisoformat(eng.state["circuits"]["steps"]["open_until"])
    assert (until_last - clock.utc()).total_seconds() <= 21600 + 2


def test_401_not_retried_no_circuit(tmp_path, clean_state):
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake, clock=clock)
    with pytest.raises(FakeStatusException):
        eng._upstream("steps", lambda: (_ for _ in ()).throw(FakeStatusException(401)))
    assert not eng.circuit_open("steps")
    assert "steps" in fake.family_errors


def test_403_non_retryable_opens_circuit(tmp_path, clean_state):
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake, clock=clock)
    with pytest.raises(FakeStatusException):
        eng._upstream("steps", lambda: (_ for _ in ()).throw(FakeStatusException(403)))
    assert eng.circuit_open("steps")
    assert "steps" in fake.family_errors


def test_backfill_full_run_completes(tmp_path, clean_state):
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path)
    today = sync.local_today()
    eng = engine(store, fake, clock=clock, max_calls=1000)
    # sparse probe: steps' era starts 6 days ago; every other family empty
    fake.ranged_script["steps"] = era_script(today - dt.timedelta(days=6), today)
    for other in ("daily", "stress", "hrv", "sleep", "body_battery", "hydration",
                  "weight", "weight_goals", "wellness_activities", "weight_all"):
        fake.ranged_script[other] = era_script(*EMPTY_ERA)
    # stage 1: one page then a short page -> paging complete
    fake.page_script = [
        [{"activityId": 11, "activityName": "a", "startTimeGMT": "2026-11-07 10:57:57"}],
        [],
    ]
    # stage 2 payloads
    fake.detail_script = [{"activityId": 11}]
    fake.workout_script = [[]]
    fake.zip_script = [b"ZIPBYTES11"]
    # stage 4 per-day families over the short era
    for fam in ("spo2", "fitness_age", "heart_rate", "sleep_detail", "hrv_detail",
                "nutrition", "menstrual_summary", "menstrual_day_view"):
        fake.perday_script[fam] = [None] * 20
    # stage 5 points
    fake.point_script = {"profile_settings": [{"a": 1}], "hr_zones": {"z": 1},
                         "legacy_daily": {"d": 1}}
    eng.run_backfill()
    progress = eng.backfill_progress()
    assert progress["state"] == "complete", progress
    assert progress["progress"] == "5 of 5 stages"
    # the anchor is biased early (§3.2): the era's first day lies inside
    # [anchor, anchor + 6], never after it. Exact values are date-coupled.
    era_start = today - dt.timedelta(days=6)
    assert eng.anchor() is not None
    assert eng.anchor() <= era_start <= eng.anchor() + dt.timedelta(days=6)
    assert store.activity_row(11)["detail_fetched_at"] is not None
    assert (store.activity_dir(11) / "file.zip").read_bytes() == b"ZIPBYTES11"
    assert store.coverage_row("steps", eng.anchor(),
                              eng.anchor() + dt.timedelta(days=27)) is not None
    assert store.point_path("profile_settings").exists()


def test_probe_covers_month_end_era_starts(tmp_path, clean_state):
    """Days 29-31 of a month must sit inside some probe window.

    Probe windows used to start at each month start and run 28 days, so the
    29th-31st belonged to none of them: an era starting on one of those days
    anchored to the NEXT month. That lost those days and made
    test_backfill_full_run_completes fail on Saturdays and Sundays.
    """
    era_starts = [dt.date(2026, 1, 29), dt.date(2026, 3, 30),
                  dt.date(2026, 4, 29), dt.date(2026, 5, 31),
                  dt.date(2026, 7, 30), dt.date(2026, 10, 31)]
    others = ("daily", "stress", "hrv", "sleep", "body_battery", "hydration",
              "weight", "weight_goals", "wellness_activities", "weight_all")
    for index, era_start in enumerate(era_starts):
        fake = FakeClient()
        fake.ranged_script["steps"] = era_script(
            era_start, era_start + dt.timedelta(days=5))
        for other in others:
            fake.ranged_script[other] = era_script(*EMPTY_ERA)
        eng = engine(make_store(tmp_path / str(index)), fake, max_calls=2000)
        eng._stage_probe()
        anchor = eng.anchor()
        assert anchor is not None, era_start
        assert anchor <= era_start, (era_start, anchor)
        assert era_start <= anchor + dt.timedelta(days=6), (era_start, anchor)


def test_backfill_resumable_across_runs(tmp_path, clean_state):
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path)
    today = sync.local_today()
    eng = engine(store, fake, clock=clock, max_calls=12)
    fake.ranged_script["steps"] = era_script(today - dt.timedelta(days=6), today)
    for other in ("daily", "stress", "hrv", "sleep", "body_battery", "hydration",
                  "weight", "weight_goals", "wellness_activities", "weight_all"):
        fake.ranged_script[other] = era_script(*EMPTY_ERA)
    fake.page_script = [
        [{"activityId": 1, "startTimeGMT": "2026-11-01 00:00:00"}], [],
    ]
    eng.run_backfill()  # the small budget dies before the last stages
    assert eng.backfill_progress()["state"] in ("running", "pending")
    # a fresh engine (a restart) resumes from sync-state and completes
    fake2 = FakeClient()
    eng2 = SyncEngine(store, client_module=fake2, max_calls=1000, pacing_s=0.0,
                      clock=clock.time, sleep=lambda s: None)
    fake2.ranged_script["steps"] = era_script(today - dt.timedelta(days=6), today)
    for other in ("daily", "stress", "hrv", "sleep", "body_battery", "hydration",
                  "weight", "weight_goals", "wellness_activities", "weight_all"):
        fake2.ranged_script[other] = era_script(*EMPTY_ERA)
    fake2.page_script = [
        [{"activityId": 1, "startTimeGMT": "2026-11-01 00:00:00"}], [],
    ]
    for fam in ("spo2", "fitness_age", "heart_rate", "sleep_detail", "hrv_detail",
                "nutrition", "menstrual_summary", "menstrual_day_view"):
        fake2.perday_script[fam] = [None] * 20
    fake2.point_script = {"profile_settings": {}, "hr_zones": {}, "legacy_daily": {}}
    fake2.detail_script = [{"activityId": 1}]
    fake2.workout_script = [[]]
    fake2.zip_script = [b"Z1"]
    eng2.run_backfill()
    assert eng2.backfill_progress()["state"] == "complete"
    assert store.activity_row(1)["zip_fetched_at"] is not None


def test_sparse_probe_sets_global_anchor_at_min(tmp_path, clean_state):
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path)
    today = sync.local_today()
    eng = engine(store, fake, clock=clock, max_calls=2000)
    fake.ranged_script["steps"] = era_script(today - dt.timedelta(days=6), today)
    fake.ranged_script["daily"] = era_script(today - dt.timedelta(days=40), today)
    for other in ("stress", "hrv", "sleep", "body_battery", "hydration",
                  "weight", "weight_goals", "wellness_activities", "weight_all"):
        fake.ranged_script[other] = era_script(*EMPTY_ERA)
    anchor = eng._sparse_probe()
    # the oldest family's era wins (§3.2): the anchor is biased early, so the
    # era's first day (40 days back) lies inside [anchor, anchor + 6]
    era_start = today - dt.timedelta(days=40)
    assert anchor is not None and anchor <= era_start <= anchor + dt.timedelta(days=6), (
        anchor, era_start)


def test_preera_404_recorded_as_empty_marker(tmp_path, clean_state):
    """A 4xx on a historical chunk becomes an empty-chunk marker, but only
    once a probe of the same window confirms there are no records."""
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path, anchor=DAY)
    today = sync.local_today()
    old_end = today - dt.timedelta(days=90)
    old_start = old_end - dt.timedelta(days=27)

    def script(family, start, end):
        if start == old_start and end == old_end:
            raise FakeStatusException(404)      # the wide window is refused
        return []                               # the window really is empty

    fake.ranged_script["hrv"] = script
    eng = engine(store, fake, clock=clock, max_calls=10)
    eng._fetch_ranged_unit("hrv", old_start, old_end)
    # marker: empty-array file + coverage row + sync_log note, NOT a family error
    assert store.read_json(store.raw_path("hrv", old_start, old_end)) == []
    assert store.coverage_row("hrv", old_start, old_end) is not None
    assert "hrv" not in fake.family_errors
    # the probe really ran, over every slice of the same window
    assert len(fake.ranged_calls) == len(sync._probe_slices(old_start, old_end)) + 1
    for _family, probe_start, probe_end in fake.ranged_calls[1:]:
        assert old_start <= dt.date.fromisoformat(probe_start)
        assert dt.date.fromisoformat(probe_end) <= old_end
    # the trailing chunk (end >= today) keeps real error semantics
    trailing_start = today - dt.timedelta(days=5)
    fake.ranged_script["hrv"] = [FakeStatusException(404)]
    with pytest.raises(sync.UpstreamFailure):
        eng._fetch_ranged_unit("hrv", trailing_start, today)


def test_sweep_overwrites_trailing_chunks_and_records_watermark(
        tmp_path, clean_state, monkeypatch):
    # Pin the sweep to one trailing steps chunk. As the real calendar moves
    # past the next chunk boundary, a second fetch consumes the one-item fake
    # script and overwrites the target chunk with the default empty response.
    monkeypatch.setattr(sync, "local_today", lambda: dt.date(2026, 12, 6))
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path, anchor=DAY)
    today = sync.local_today()
    from garmin_mcp.families import chunk_for_day
    cs, ce = chunk_for_day(DAY, 28, today)
    store.write_ranged_chunk("steps", cs, ce,
                             [{"calendarDate": cs.isoformat(), "totalSteps": 1}])
    old_size = store.raw_path("steps", cs, ce).stat().st_size
    fake.ranged_script["steps"] = [[{"calendarDate": cs.isoformat(), "totalSteps": 99}]]
    eng = engine(store, fake, clock=clock, max_calls=50)
    eng.run_sweep()
    data = store.read_json(store.raw_path("steps", cs, ce))
    assert data == [{"calendarDate": cs.isoformat(), "totalSteps": 99}]
    assert store.raw_path("steps", cs, ce).stat().st_size != old_size
    assert eng.state["watermarks"]["steps"]["chunk_end"] == ce.isoformat()


def test_arrival_safe_paging_dedupe_stop_and_cap(tmp_path, clean_state):
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake, clock=clock, max_calls=50)
    known = {"activityId": 1, "startTimeGMT": "2026-11-01 00:00:00"}
    store.upsert_activity_search(known, sync.utc_now_iso())
    fake.page_script = [
        [{"activityId": 2, "startTimeGMT": "2026-11-05 00:00:00"}, known],
        [],
    ]
    new_ids = eng._arrival_safe_paging(page_cap=5)
    assert new_ids == [2]
    assert store.has_activity(2)
    # a fully-known page stops the scan immediately (§4.2)
    fake2 = FakeClient()
    eng2 = SyncEngine(store, client_module=fake2, max_calls=50, pacing_s=0.0,
                      clock=clock.time, sleep=lambda s: None)
    fake2.page_script = [[known]] * 10
    assert eng2._arrival_safe_paging(page_cap=5) == []
    assert len(fake2.page_calls) == 1


def test_gap_backfill_refills_holes(tmp_path, clean_state):
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path, anchor=DAY)
    today = sync.local_today()
    fake.ranged_script["steps"] = [[{"calendarDate": today.isoformat(),
                                     "totalSteps": 7}]]
    fake.perday_script["spo2"] = [None] * 40
    eng = engine(store, fake, clock=clock, max_calls=500)
    eng.run_gap_backfill()
    assert store.coverage_row("steps", DAY, DAY + dt.timedelta(days=27)) is not None


def test_hourly_tier_gated_off_by_default(tmp_path, clean_state):
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake)
    assert eng.hourly_enabled is False  # OD-3/M1: disabled until the verdict


def test_hourly_tier_runs_when_enabled(tmp_path, clean_state, monkeypatch):
    monkeypatch.setenv(sync.ENV_HOURLY, "1")
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake)
    assert eng.hourly_enabled is True
    eng.run_hourly()  # cadence code present; fires only via the env gate
    assert eng.state["runs"]["last_run"]["kind"] == "hourly"


def test_weekly_verify_sha256_gate(tmp_path, clean_state):
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path, anchor=DAY)
    record = load_fixture("search_activities_page1.json")["activities"][0]
    aid = record["activityId"]
    store.upsert_activity_search(record, sync.utc_now_iso())
    store.set_activity_marker(aid, "detail_fetched_at", sync.utc_now_iso())
    store.set_activity_marker(aid, "workouts_fetched_at", sync.utc_now_iso())
    eng = engine(store, fake, clock=clock, max_calls=100)
    fake.zip_script = [b"SAMEBYTES"]
    eng.run_weekly_verify()
    first_mtime = (store.activity_dir(aid) / "file.zip").stat().st_mtime_ns
    assert (store.activity_dir(aid) / "file.zip").read_bytes() == b"SAMEBYTES"
    # re-verify with the SAME bytes: fetched, sha gate holds, file NOT rewritten
    clock.advance(10)
    fake.zip_script = [b"SAMEBYTES"]
    eng.run_weekly_verify()
    assert (store.activity_dir(aid) / "file.zip").read_bytes() == b"SAMEBYTES"
    # a different sha (an edit) rewrites the file (§4.5)
    fake.zip_script = [b"EDITEDBYTES"]
    eng.run_weekly_verify()
    assert (store.activity_dir(aid) / "file.zip").read_bytes() == b"EDITEDBYTES"


def test_crashing_sync_run_is_isolated_and_tools_keep_serving(tmp_path, clean_state,
                                                              monkeypatch):
    """§7.5 acceptance: a crashing sync task must leave all seven tools
    serving live."""
    fake = FakeClient()
    clock = FakeClock()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake, clock=clock, max_calls=10)

    def boom():
        raise RuntimeError("sync task exploded")

    fake.ranged_script["steps"] = [RuntimeError("boom"), boom]
    eng.run_sweep()  # the guard swallows; the run is recorded, never raised
    assert eng.state["last_error"] is not None

    # the seven tools keep serving from the live path: the module-level
    # client call sites are faked (house convention, AGENTS.md)
    monkeypatch.setattr(client, "search_activities", fake.search_activities)
    monkeypatch.setattr(client, "get_activity", fake.get_activity)
    monkeypatch.setattr(client, "download_activity", fake.download_activity)
    monkeypatch.setattr(client, "get_activity_workouts", fake.get_activity_workouts)
    monkeypatch.setattr(client, "fetch_ranged", fake.fetch_ranged)
    monkeypatch.setattr(client, "fetch_perday", fake.fetch_perday)
    monkeypatch.setattr(client, "obtain_bearer_token",
                        lambda: FakeToken(time.time() + 9999))
    monkeypatch.setenv("GARMIN_API_KEY", "test-key")
    fake.page_script = [[{"activityId": 9, "startTimeGMT": "2026-11-09 00:00:00"}]]
    assert tools.recent_activities(limit=5)["activities"][0]["activityId"] == 9
    fake.detail_script = [{"activityId": 9}]
    assert tools.activity("9")["activity"]["activityId"] == 9
    fake.zip_script = [b"Z"]
    assert tools.activity_file("9")["size_bytes"] == 1
    fake.ranged_script["steps"] = [[{"calendarDate": "2026-11-09", "totalSteps": 4}]]
    out = tools.daily("2026-11-09", "2026-11-09", families="steps")
    assert out["families"]["steps"]["present"] is True
    fake.ranged_script["steps"] = [[
        {"calendarDate": "2026-11-09", "totalSteps": 4},
        {"calendarDate": "2026-11-10", "totalSteps": 5},
    ]]
    assert tools.trend("steps", weeks=1)["buckets"]
    fake.workout_script = [[]]
    assert tools.workout_usage("9")["workouts"] == []
    status = tools.api_status()
    assert status["mode"] == "live-read-v1"
    assert status["token"]["valid"] is True


def test_cadence_task_gated_by_mode(clean_state, tmp_path):
    async def scenario():
        # unconfigured store -> mode off -> no task (the PR alone changes nothing)
        assert sync.start_cadence_task() is None
        store = make_store(tmp_path, anchor=DAY)
        readpath.reset_for_tests(store, "live_only")
        try:
            task = sync.start_cadence_task()
            assert task is not None
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        finally:
            readpath.reset_for_tests(None, "off")
            sync.reset_for_tests()

    import asyncio

    asyncio.run(scenario())
    sync.reset_for_tests()


def test_cadence_rearms_after_a_session_teardown(clean_state, tmp_path, monkeypatch):
    """The re-arm contract at the sync module level: whatever stopped the loop,
    a later start brings it back and the new loop actually runs. The lifespan
    that drives it in production is covered by
    test_session_lifespan_never_stops_the_loop and
    test_app_lifespan_starts_sync_without_a_session.
    """
    store = make_store(tmp_path, anchor=DAY)
    monkeypatch.setattr(sync, "SyncEngine",
                        lambda st: engine(st, FakeClient(), max_calls=2))

    def log_rows():
        return store._query("SELECT ts FROM sync_log")

    async def scenario():
        readpath.reset_for_tests(store, "live_only")
        first = sync.start_cadence_task()
        assert first is not None
        # a second session while the loop runs reuses it, never doubles it
        assert sync.start_cadence_task() is first

        # session teardown, exactly what the old lifespan did in its finally
        sync.request_stop()
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first
        assert first.done()
        assert sync.engine() is not None  # the engine outlives the session

        # the next session must bring the loop back, and it must ACT: the
        # re-armed loop runs its deploy backfill, which lands a sync_log row
        before = len(log_rows())
        second = sync.start_cadence_task()
        assert second is not None and second is not first and not second.done()
        status = sync.cadence_status()
        assert status["task_alive"] is True and status["stop_requested"] is False
        for _ in range(100):
            if len(log_rows()) > before:
                break
            await asyncio.sleep(0.05)
        assert len(log_rows()) > before, "the re-armed loop never ran"

        sync.request_stop()
        second.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await second

        # engine present, loop stopped: still unhealthy, and clearly so
        stopped = readpath.status_block()
        assert stopped["cadence"]["engine_present"] is True
        assert stopped["cadence"]["task_alive"] is False
        assert "sync cadence task not running" in stopped["degraded"]

    asyncio.run(scenario())
    sync.reset_for_tests()
    readpath.reset_for_tests(None, "off")


def test_cadence_task_bound_to_a_closed_loop_is_replaced(clean_state, tmp_path,
                                                         monkeypatch):
    """A task left pending in a loop that no longer exists is neither done nor
    cancelled: reusing it is the same silent death as the Nov 21 stall, so a
    new loop must get a new task."""
    store = make_store(tmp_path, anchor=DAY)
    monkeypatch.setattr(sync, "SyncEngine",
                        lambda st: engine(st, FakeClient(), max_calls=1))
    readpath.reset_for_tests(store, "live_only")

    def arm_on_a_fresh_loop():
        loop = asyncio.new_event_loop()
        try:
            task = loop.run_until_complete(_start())
        finally:
            loop.close()  # never cancelled, never finished: a dead owner
        # a task abandoned on a closed loop (the abnormal state under test):
        # asyncio would log "Task was destroyed but it is pending" for it
        task._log_destroy_pending = False
        return task

    async def _start():
        return sync.start_cadence_task()

    stale = arm_on_a_fresh_loop()
    assert stale is not None and not stale.done()

    async def on_the_current_loop():
        fresh = sync.start_cadence_task()
        assert fresh is not None and fresh is not stale
        assert sync.cadence_status()["task_alive"] is True
        sync.request_stop()
        fresh.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await fresh

    asyncio.run(on_the_current_loop())
    sync.reset_for_tests()
    readpath.reset_for_tests(None, "off")


def test_stop_is_logged_as_a_stop_not_a_spent_budget(tmp_path, clean_state):
    """A shutdown abort must not be recorded as "run budget spent": the
    indistinguishable pair is what made the Nov 21 stall unreadable."""
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake)
    eng.stop.set()
    eng.run_backfill()
    details = [row[1] for row in store._query(
        "SELECT kind, detail FROM sync_log ORDER BY ts")]
    assert any("stop requested" in detail for detail in details)
    assert not any("budget spent" in detail for detail in details)


def test_session_lifespan_never_stops_the_loop(clean_state, tmp_path, monkeypatch):
    """The FastMCP lifespan runs once per MCP session. Leaving it must not stop
    sync: the old finally block stopped the loop for good, which is the
    production bug. The tick is shortened so a stop would land inside the test.
    """
    import server

    store = make_store(tmp_path, anchor=DAY)
    monkeypatch.setenv("GARMIN_STORE_DIR", str(store.root))
    monkeypatch.setenv("GARMIN_STORE_MODE", "live_only")
    monkeypatch.setattr(sync, "CADENCE_TICK_S", 0.05)
    monkeypatch.setattr(sync, "SyncEngine",
                        lambda st: engine(st, FakeClient(), max_calls=1))

    async def scenario():
        readpath.reset_for_tests()
        async with server._lifespan(server.mcp):
            first = sync._TASK
            assert first is not None
        # several ticks after the session ended: a stop would have landed by now
        await asyncio.sleep(0.4)
        assert sync.cadence_status()["stop_requested"] is False
        assert sync.engine().stop.is_set() is False
        assert first.done() is False
        async with server._lifespan(server.mcp):
            assert sync._TASK is first               # no duplicate loop
        await asyncio.sleep(0.4)
        assert first.done() is False
        sync.request_stop()
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first

    asyncio.run(scenario())
    sync.reset_for_tests()
    readpath.reset_for_tests(None, "off")


def test_crashing_backfill_is_not_recorded_as_a_completed_run(tmp_path, clean_state):
    """A pass that crashed must not look like a finished run, or the staleness
    verdict flips to healthy on the strength of the crash itself."""
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, FakeClient(), max_calls=5)

    def boom():
        raise RuntimeError("stage exploded")

    eng._stage_activities = boom  # the crash lands inside the pass
    eng.run_backfill()
    assert eng.state["last_error"] is not None
    assert eng.state["runs"]["last_run"] is None  # no phantom completion


def test_app_lifespan_starts_sync_without_a_session(clean_state, tmp_path,
                                                    monkeypatch):
    """The deploy backfill must not wait for a client: the cadence starts at
    ASGI startup, and only a process-level teardown stops it."""
    import server

    store = make_store(tmp_path, anchor=DAY)
    monkeypatch.setenv("MCP_BEARER", "x")
    monkeypatch.setenv("MCP_PORT", "8017")
    monkeypatch.setenv("GARMIN_STORE_DIR", str(store.root))
    monkeypatch.setenv("GARMIN_STORE_MODE", "live_only")
    monkeypatch.setattr(sync, "SyncEngine",
                        lambda st: engine(st, FakeClient(), max_calls=1))
    monkeypatch.setattr(sync, "CADENCE_TICK_S", 0.05)
    app = server._http_app().app  # the inner Starlette app (auth is separate)

    async def scenario():
        readpath.reset_for_tests()
        assert sync._TASK is None
        async with app.router.lifespan_context(app):
            task = sync._TASK
            assert task is not None and not task.done()  # no session needed
            await asyncio.sleep(0.3)
            assert task.done() is False                  # and it keeps running
        sync.request_stop()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    sync.reset_for_tests()
    readpath.reset_for_tests(None, "off")


def test_heartbeat_is_written_and_persisted(tmp_path, clean_state):
    """Liveness must survive the process: the heartbeat lands in
    sync-state.json so a frozen file reads as unhealthy from outside."""
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake, max_calls=2)
    assert eng.state["heartbeat"]["tick_at"] is None
    eng.run_backfill()
    heartbeat = eng.state["heartbeat"]
    assert heartbeat["phase"] == "idle" and heartbeat["tick_at"] is not None
    on_disk = json.loads((store.root / "state" / "sync-state.json").read_text())
    assert on_disk["heartbeat"]["tick_at"] == heartbeat["tick_at"]


# ------------------------------------------------ ranged cap + grid hygiene

PINNED_TODAY = dt.date(2027, 1, 10)


def test_ranged_fetch_is_clipped_to_today(tmp_path, clean_state, monkeypatch):
    """A canonical chunk can end in the future; the upstream call may not."""
    monkeypatch.setattr(sync, "local_today", lambda: PINNED_TODAY)
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, fake)
    chunk_start = PINNED_TODAY - dt.timedelta(days=5)
    chunk_end = chunk_start + dt.timedelta(days=27)     # one 28-day chunk
    eng._fetch_ranged_unit("stress", chunk_start, chunk_end)
    assert fake.ranged_calls == [
        ("stress", chunk_start.isoformat(), PINNED_TODAY.isoformat())]
    # stored under the CANONICAL boundaries, so the grid stays intact
    assert store.coverage_row("stress", chunk_start, chunk_end) is not None


def test_historical_400_over_a_window_with_data_is_a_family_error(
        tmp_path, clean_state, monkeypatch):
    """The shipped bug's shape: a wide window 400s while the same days read
    fine in a narrow one. That rejection is a parameter fault, and the
    pre-era marker must not turn it into a coverage row claiming emptiness."""
    monkeypatch.setattr(sync, "local_today", lambda: PINNED_TODAY)
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    chunk_start = DAY
    chunk_end = DAY + dt.timedelta(days=27)

    def script(family, start, end):
        if (end - start).days > 6:
            raise FakeStatusException(400)          # too wide for the family
        return [{"calendarDate": start.isoformat(),
                 "values": {"overallStressLevel": 20}}]

    fake.ranged_script["stress"] = script
    eng = engine(store, fake)
    with pytest.raises(sync.UpstreamFailure):
        eng._fetch_ranged_unit("stress", chunk_start, chunk_end)
    assert store.coverage_row("stress", chunk_start, chunk_end) is None
    assert not store.raw_path("stress", chunk_start, chunk_end).exists()
    assert "stress" in fake.family_errors


def test_historical_400_with_an_empty_window_keeps_the_pre_era_marker(
        tmp_path, clean_state, monkeypatch):
    """The legit pre-era case: a wide window 400s and a narrow read of the
    same days succeeds with no records, so the chunk really is empty."""
    monkeypatch.setattr(sync, "local_today", lambda: PINNED_TODAY)
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    chunk_start = DAY
    chunk_end = DAY + dt.timedelta(days=27)

    def script(family, start, end):
        if (end - start).days > 6:
            raise FakeStatusException(400)
        return []

    fake.ranged_script["stress"] = script
    eng = engine(store, fake)
    eng._fetch_ranged_unit("stress", chunk_start, chunk_end)
    assert store.coverage_row("stress", chunk_start, chunk_end) is not None
    assert store.read_json(store.raw_path("stress", chunk_start, chunk_end)) == []
    assert "stress" not in fake.family_errors


def test_offgrid_chunks_are_dropped_on_a_cap_change(tmp_path, clean_state):
    """A cap change re-partitions the grid: the old rows can never be read
    again, so an EMPTY one goes. One that carries data stays, because a
    wrong cap must not be able to delete the archive."""
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    empty_old = (DAY, DAY + dt.timedelta(days=29))                  # 30-day grid
    data_old = (DAY + dt.timedelta(days=30), DAY + dt.timedelta(days=59))
    store.write_ranged_chunk("stress", empty_old[0], empty_old[1], [])
    store.write_ranged_chunk("stress", data_old[0], data_old[1],
                             [{"calendarDate": data_old[0].isoformat(), "v": 1}])
    eng = engine(store, fake)
    eng.state["ranged_grid"] = {"stress": {"cap": 30, "anchor": DAY.isoformat()}}
    eng._drop_offgrid_chunks()
    assert store.coverage_row("stress", *empty_old) is None
    assert not store.raw_path("stress", *empty_old).exists()
    assert store.coverage_row("stress", *data_old) is not None
    assert store.raw_path("stress", *data_old).exists()
    assert eng.state["ranged_grid"]["stress"] == {"cap": 28,
                                                  "anchor": DAY.isoformat()}


def test_offgrid_pass_runs_once_per_cap(tmp_path, clean_state):
    """Second nightly with the same caps must not re-scan (and must not
    re-delete the data-carrying off-grid chunk it deliberately kept)."""
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    data_old = (DAY, DAY + dt.timedelta(days=29))
    store.write_ranged_chunk("stress", *data_old,
                             [{"calendarDate": DAY.isoformat(), "v": 1}])
    eng = engine(store, fake)
    eng._drop_offgrid_chunks()
    calls = {"n": 0}
    original = store.drop_offgrid_chunks

    def counting(*a, **kw):
        calls["n"] += 1
        return original(*a, **kw)

    store.drop_offgrid_chunks = counting
    eng._drop_offgrid_chunks()
    assert calls["n"] == 0


def test_historical_400_with_data_later_in_the_window_is_a_family_error(
        tmp_path, clean_state, monkeypatch):
    """The era-edge shape: the head of the chunk is empty but a later slice
    carries data. The window is not empty, so the pre-era marker must not be
    written - a head-only probe would get this exactly wrong."""
    monkeypatch.setattr(sync, "local_today", lambda: PINNED_TODAY)
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    chunk_start = DAY
    chunk_end = DAY + dt.timedelta(days=27)
    era_start = DAY + dt.timedelta(days=14)

    def script(family, start, end):
        if (end - start).days > 6:
            raise FakeStatusException(400)       # too wide for the family
        if start < era_start:
            return []                            # pre-era: genuinely empty
        return [{"calendarDate": start.isoformat(),
                 "values": {"overallStressLevel": 25}}]

    fake.ranged_script["stress"] = script
    eng = engine(store, fake)
    with pytest.raises(sync.UpstreamFailure):
        eng._fetch_ranged_unit("stress", chunk_start, chunk_end)
    assert store.coverage_row("stress", chunk_start, chunk_end) is None


def test_probe_slices_cover_the_whole_window_including_the_tail():
    start, end = dt.date(2026, 11, 4), dt.date(2026, 12, 1)      # 28 days
    slices = sync._probe_slices(start, end)
    assert len(slices) == 4
    assert slices[0][0] == start and slices[-1][1] == end
    for one, two in zip(slices, slices[1:]):
        assert (two[0] - one[1]).days == 1                      # contiguous
    assert all(min((e - s).days + 1, sync.PRE_ERA_PROBE_DAYS) ==
               (e - s).days + 1 for s, e in slices)


def test_probe_slice_width_fits_every_family_cap():
    from garmin_mcp.ranges import RANGED_FAMILY_CAPS
    assert sync.PRE_ERA_PROBE_DAYS <= min(RANGED_FAMILY_CAPS.values())


# ------------------------------------------- failure isolation and the grid pass

def test_stage3_completes_when_a_chunk_is_refused(tmp_path, clean_state, monkeypatch):
    """One permanently refused chunk must not stall stage 3 for ever: the
    nightly's weekly verify and gap pass hang off it finishing."""
    monkeypatch.setattr(sync, "local_today", lambda: PINNED_TODAY)
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)

    def script(family, start, end):
        raise FakeStatusException(400)          # stress refuses every window

    fake.ranged_script["stress"] = script
    eng = engine(store, fake, max_calls=2000)
    eng._stage_ranged()
    assert 3 in eng.state["backfill"]["stages_complete"]
    assert "stress" in fake.family_errors


def test_one_refused_chunk_does_not_abandon_the_rest_of_the_family(
        tmp_path, clean_state, monkeypatch):
    monkeypatch.setattr(sync, "local_today", lambda: PINNED_TODAY)
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    first = DAY
    second_start, second_end = DAY + dt.timedelta(days=28), DAY + dt.timedelta(days=55)

    def script(family, start, end):
        if start == first:
            raise FakeStatusException(400)
        return []

    fake.ranged_script["stress"] = script
    eng = engine(store, fake, max_calls=2000)
    eng._stage_ranged()
    # the second chunk of the same family still landed
    assert store.coverage_row("stress", second_start, second_end) is not None


def test_a_refused_unit_does_not_absent_mark_the_family(tmp_path, clean_state):
    """One refused window is no evidence a family is gone: the rest of the
    grid must keep syncing (absent-marking silences the family for a week)."""
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, FakeClient())
    exc = FakeStatusException(400)
    for _ in range(4):
        eng._failed_families = set()
        eng._chunk_failure("stress", exc, DAY, DAY)
    assert "stress" not in eng.state["absent_families"]


def test_stage4_completes_with_one_refused_day(tmp_path, clean_state, monkeypatch):
    """A refused per-day unit must not freeze stage 4: weekly verify and the
    gap pass hang off the backfill finishing."""
    monkeypatch.setattr(sync, "local_today", lambda: PINNED_TODAY)
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    refused = DAY + dt.timedelta(days=1)

    def perday_script(family, day):
        if day == refused:
            raise FakeStatusException(400)
        return {"v": 1}

    for family in sync.families.PERDAY_FAMILIES_ARCHIVE:
        fake.perday_script[family] = perday_script
    eng = engine(store, fake, max_calls=4000)
    eng._stage_perday()
    assert 4 in eng.state["backfill"]["stages_complete"]
    # the refused day is left for the next fire, the rest landed
    assert store.has_daily_row("spo2", DAY)
    assert not store.has_daily_row("spo2", refused)


def test_stage_points_isolates_a_refused_point(tmp_path, clean_state):
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)
    fake.point_script["hr_zones"] = [FakeStatusException(404)]
    eng = engine(store, fake, max_calls=10)
    eng._stage_points()          # must not raise
    assert store.point_path("profile_settings").exists()
    assert "point:hr_zones" in fake.family_errors


def test_probe_control_flow_exceptions_are_not_swallowed(tmp_path, clean_state,
                                                         monkeypatch):
    """A probe that hits the budget or a shutdown must not be relabelled as a
    family error."""
    monkeypatch.setattr(sync, "local_today", lambda: PINNED_TODAY)
    fake = FakeClient()
    store = make_store(tmp_path, anchor=DAY)

    def script(family, start, end):
        if (end - start).days > 6:
            raise FakeStatusException(400)
        raise sync.BudgetExhausted("run budget spent")

    fake.ranged_script["stress"] = script
    eng = engine(store, fake)
    with pytest.raises(sync.BudgetExhausted):
        eng._fetch_ranged_unit("stress", DAY, DAY + dt.timedelta(days=27))


def test_grid_pass_reruns_when_the_anchor_changes(tmp_path, clean_state):
    """A re-probed anchor re-partitions the grid, so the marker carries it."""
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, FakeClient())
    eng.state["ranged_grid"] = {
        fs.name: {"cap": fs.cap_days, "anchor": DAY.isoformat()}
        for fs in sync.families.RANGED_FAMILIES
    }
    calls = {"n": 0}
    original = store.drop_offgrid_chunks

    def counting(family, cap, anchor):
        calls["n"] += 1
        return original(family, cap, anchor)

    store.drop_offgrid_chunks = counting
    eng._drop_offgrid_chunks()
    assert calls["n"] == 0                        # same caps, same anchor
    eng.state["ranged_grid"]["stress"] = {"cap": 28, "anchor": "2020-01-01"}
    eng._drop_offgrid_chunks()
    assert calls["n"] == 1                        # only the moved family


def test_a_drop_requeues_a_finished_stage3(tmp_path, clean_state):
    """If stage 3 had already completed, the grid it completed against is
    gone: without a requeue the family is never refetched."""
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, FakeClient())
    store.write_ranged_chunk("stress", DAY, DAY + dt.timedelta(days=29), [])
    eng.state["backfill"]["stages_complete"] = [1, 2, 3]
    eng.state["backfill"]["state"] = "complete"
    eng.state["ranged_grid"] = {"stress": {"cap": 30, "anchor": DAY.isoformat()}}
    eng._drop_offgrid_chunks()
    assert 3 not in eng.state["backfill"]["stages_complete"]
    assert eng.state["backfill"]["state"] == "running"


def test_legacy_integer_grid_marker_still_triggers_the_drop(tmp_path, clean_state):
    """The live box holds the pre-fix marker shape (a bare cap), so the first
    nightly after the upgrade must still re-partition."""
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, FakeClient())
    off_start, off_end = DAY, DAY + dt.timedelta(days=29)
    store.write_ranged_chunk("stress", off_start, off_end, [])
    eng.state["ranged_grid"] = {"stress": 30}          # legacy integer form
    eng._drop_offgrid_chunks()
    assert store.coverage_row("stress", off_start, off_end) is None
    assert eng.state["ranged_grid"]["stress"] == {"cap": 28,
                                                  "anchor": DAY.isoformat()}


def test_the_era_probe_never_asks_for_a_future_window(tmp_path, clean_state,
                                                      monkeypatch):
    """The probe tiles the CURRENT year; now that the client clips, an
    unbounded tile would raise and cost the family its whole era."""
    monkeypatch.setattr(sync, "local_today", lambda: PINNED_TODAY)
    fake = FakeClient()
    store = make_store(tmp_path, anchor=None)
    fake.ranged_script["steps"] = []
    eng = engine(store, fake, max_calls=800)
    fmt = dt.date.fromisoformat
    eng._probe_family_era("steps")             # must not raise
    assert fake.ranged_calls
    for _family, start, end in fake.ranged_calls:
        assert fmt(start) <= PINNED_TODAY
        assert fmt(end) <= PINNED_TODAY
    assert "steps" not in fake.family_errors


def test_a_new_run_resets_the_failure_note_dedupe(tmp_path, clean_state):
    """The dedupe is per run, so the guard must clear it: otherwise a family
    that fails every night stops being reported after the first one."""
    store = make_store(tmp_path, anchor=DAY)
    eng = engine(store, FakeClient())
    eng._chunk_failure("stress", FakeStatusException(400))
    assert eng._failed_families == {"stress"}
    with eng._guarded_run("sweep"):
        pass
    # assert OUTSIDE the guard: _Guard.__exit__ swallows exceptions raised in
    # its body, so an assertion in there can never fail the test
    assert eng._failed_families == set()


def test_probe_window_reads_a_local_value_error_as_no_data(tmp_path, clean_state,
                                                           monkeypatch):
    """A window that starts after today is refused by the client's own clip -
    a local validation error, not a family fault. It must not record a family
    error or raise UpstreamFailure (the sparse probe would lose the family)."""
    monkeypatch.setattr(sync, "local_today", lambda: PINNED_TODAY)
    fake = FakeClient()
    fake.ranged_script["steps"] = [
        ValueError("window starts in the future (2099-01-01 > today 2027-01-10)")]
    store = make_store(tmp_path, anchor=None)
    eng = engine(store, fake, max_calls=10)
    assert eng._probe_window("steps", PINNED_TODAY + dt.timedelta(days=1)) is False
    assert "steps" not in fake.family_errors
