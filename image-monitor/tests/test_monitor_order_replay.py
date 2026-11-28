"""Exercise offline projection and an already-inspected save across a persistent list gap."""

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from functools import partial

from test_monitor_auto_session import collection
from test_monitor_auto_session_integration import local_workers
from test_monitor_auto_session_integration import session_data as session_data
from test_monitor_frontier_relocation_integration import bookmark, seed_fifth_page
from test_monitor_gap_followup_integration import listing
from test_monitor_long_gap import read_state
from test_monitor_recent_tail_integration import due_clock
from test_post_worker import pilot as pilot
from test_watch_runtime import FakeClock

from image_monitor import watch_runtime
from image_monitor.monitor_auto_selection import search_monitor_candidates
from image_monitor.monitor_auto_session import run_auto_monitor
from image_monitor.monitor_collect import collect_session_turn
from image_monitor.monitor_list_review import previous_list_review
from image_monitor.watch_planner import page_order_issue


def replay_issue(pages):
    seen, previous = {}, None
    for page in pages:
        rows = [
            {"post_id": str(rank), "canonical_url": str(rank)}
            for rank in page["rows"]
            if type(rank) is int
        ]
        issue, previous = page_order_issue(rows, seen, previous)
        if issue:
            return page["page"], issue
        seen.update((row["post_id"], row["canonical_url"]) for row in rows)
    return None


def test_consecutive_generations_export_one_rank_space_and_count_only_new_rows(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(watch_runtime, "require_windows", lambda: None)
    watch = tmp_path / "w"
    seed_fifth_page(watch)
    checkpoint, before = read_state(watch)
    old_bookmark = bookmark(watch)
    clock = due_clock(watch)
    head = list(range(975120, 975100, -1))
    tail = list(range(975100, 975080, -1))
    tail[6], tail[7] = tail[7], tail[6]
    changed = [975121, *head[:-1]]
    feeds = iter([[head, tail], [changed, tail]])

    def stored_queue(*roots, stored_only, **options):
        assert stored_only
        return collection()

    def scan(root, **options):
        return listing(next(feeds), [])(root, **options)

    report = run_auto_monitor(
        watch,
        tmp_path / "l",
        tmp_path / "b",
        max_cycles=2,
        clock=clock,
        scan_runner=scan,
        collect_runner=stored_queue,
    )
    assert report["order_retries_scheduled"] == 1
    assert report["new_candidates"] == 41
    assert report["last_order_retry"]["committed_new_candidates"] == 40
    assert report["last_list"]["review"]["committed_new_candidates"] == 1
    after, registered = read_state(watch)
    assert checkpoint == after and bookmark(watch) == old_bookmark
    assert registered.keys() - before.keys() == {str(n) for n in [*head, *tail, 975121]}
    assert report["list_checks"] == report["new_details_checked"] == 0

    files = {p: p.read_bytes() for p in watch.rglob("*") if p.is_file()}
    output = subprocess.check_output(
        [sys.executable, "-m", "image_monitor", "monitor-diagnosis", "--work-root", str(watch)],
        encoding="utf-8",
        timeout=15,
    )
    assert files == {p: p.read_bytes() for p in watch.rglob("*") if p.is_file()}
    assert all(secret not in output for secret in ("975120", "https://", str(watch), "comic_new6"))
    replay = json.loads(output)["order_replay"]
    assert replay["distinct_posts"] == 41
    first, second = replay["observations"]
    assert first["committed_new_candidates"] == 40 and second["committed_new_candidates"] == 1
    a, b = first["pages"]
    c, d = second["pages"]
    assert a["rows"][:-1] == c["rows"][1:] and b == d
    assert a["adjacent_page_link"] and not a["other_search_window_link"]
    for observation in (first, second):
        assert replay_issue(observation["pages"]) == (2, observation["issue"])
    assert "order_replay" not in previous_list_review(watch)

    # The final receipt remains usable when the preceding one is no longer present.
    receipts = list((watch / "runs").glob("*/report.json"))
    first_receipt = next(
        path
        for path in receipts
        if (body := json.loads(path.read_bytes())).get("reason") == "order_unverified"
        and body.get("new_candidates") == 40
    )
    first_receipt.rename(first_receipt.with_suffix(".unavailable"))
    single = previous_list_review(watch, include_order_replay=True)["order_replay"]
    assert len(single["observations"]) == 1 and single["distinct_posts"] == 40


def test_verified_body_saves_once_while_list_coverage_stays_open(monkeypatch, pilot, session_data):
    data = session_data
    roots = data.watch, data.legacy, data.batch
    clock = FakeClock(datetime.now(UTC) + timedelta(seconds=62))
    events = []
    detail, save = local_workers(monkeypatch, pilot, clock, events, [])
    assert (
        listing([[200]], [])(data.watch, interval_seconds=60, clock=clock)["status"] == "baseline"
    )
    clock.wait(60)
    assert (
        listing([[203, 200], [199]], [])(data.watch, interval_seconds=60, clock=clock)[
            "new_candidates"
        ]
        == 1
    )
    ready, _ = search_monitor_candidates(*roots, clock=clock, detail_runner=detail)
    assert ready["status"] == "ready"
    checkpoint, _ = read_state(data.watch)
    for expected_files in (1, 0):
        clock.wait(60)
        result = run_auto_monitor(
            *roots,
            max_cycles=2,
            clock=clock,
            scan_runner=lambda root, **opts: listing([[207, 206], [204, 205]], [])(root, **opts),
            collect_runner=partial(collect_session_turn, detail_runner=detail, save_runner=save),
        )
        assert result["stored_save_check_after_order_review"]
        assert result["reason"] == "list_scan_requires_review", result
        assert (
            result["list_checks"]
            == result["cycles_completed"]
            == result["new_details_checked"]
            == 0
        )
        assert result["files_verified"] == result["posts_saved"] == expected_files, result
        assert result["new_candidates"] == 4 * expected_files
        assert read_state(data.watch)[0] == checkpoint
    assert [event[:2] for event in events] == [("detail", "203"), ("save", "203")]


def test_rate_limited_recheck_defers_even_an_existing_save(tmp_path, monkeypatch):
    monkeypatch.setattr(watch_runtime, "require_windows", lambda: None)
    watch = tmp_path / "w"
    seed_fifth_page(watch)
    checkpoint, _ = read_state(watch)
    clock = due_clock(watch)
    turns = iter([None, 1])

    def scan(root, **options):
        return listing([[2070, 2060], [2040, 2050]], [], rate_limited_page=next(turns))(
            root, **options
        )

    def unexpected_collection(*args, **kwargs):
        raise AssertionError("A rate-limited recheck must not start collection")

    result = run_auto_monitor(
        watch,
        tmp_path / "l",
        tmp_path / "b",
        clock=clock,
        max_cycles=2,
        scan_runner=scan,
        collect_runner=unexpected_collection,
    )
    assert result["status"] == "auto_monitor_waiting" and result["reason"] == "service_wait"
    assert result["new_candidates"] == 4 and result["order_retries_scheduled"] == 1
    assert result["native_save_tasks_started"] == 0 and read_state(watch)[0] == checkpoint
    assert "stored_save_check_after_order_review" not in result


def test_post_first_seen_on_order_gap_can_be_saved_after_a_clean_scan(
    monkeypatch, pilot, session_data
):
    data = session_data
    roots = data.watch, data.legacy, data.batch
    clock = FakeClock(datetime.now(UTC) + timedelta(seconds=62))
    events = []
    detail, save = local_workers(monkeypatch, pilot, clock, events, [])
    collect = partial(collect_session_turn, detail_runner=detail, save_runner=save)
    listing([[200]], [])(data.watch, interval_seconds=60, clock=clock)
    clock.wait(60)
    gap = run_auto_monitor(
        *roots,
        max_cycles=1,
        clock=clock,
        scan_runner=lambda root, **opts: listing([[200], [200, 203]], [])(root, **opts),
        collect_runner=collect,
    )
    assert (
        gap["new_candidates"] == 1 and gap["last_order_retry"]["order_page_discovery"]["new"] == 1
    )
    assert gap["reason"] == "list_scan_requires_review" and not events
    clock.wait(60)
    clean = run_auto_monitor(
        *roots,
        max_cycles=1,
        clock=clock,
        scan_runner=listing([[200], [199]], []),
        collect_runner=collect,
    )
    assert clean["new_candidates"] == 0 and clean["files_verified"] == 1, clean
    assert [event[:2] for event in events] == [("detail", "203"), ("save", "203")]
