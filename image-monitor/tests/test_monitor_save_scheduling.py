"""Exercise the real scan lease, queue and native worker with a deliberately slow save."""

import shutil
import sys
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Event, get_ident

import pytest
from test_monitor_auto_session_integration import listing, local_workers
from test_monitor_auto_session_integration import session_data as session_data
from test_monitor_gap_continuation import run_scan
from test_post_worker import pilot as pilot
from test_watch_runtime import FakeClock, ScriptedBrowser, http_failure, link, observed, snapshot
from test_watch_trial_browser import list_html

from image_monitor import monitor_collect, post_worker, watch_browser, watch_runtime
from image_monitor.monitor_auto_discovery import run_auto_discovery
from image_monitor.monitor_auto_session import run_auto_monitor
from image_monitor.queue import QueueStore
from image_monitor.watch_lock import WatchRunBusy, watch_run_lock
from image_monitor.watch_store import MONITOR_SCOPE, WatchStore


def routed_list_chrome(post_ids):
    class RoutedListChrome(watch_browser.HeadlessWatchBrowser):
        def __enter__(self):
            super().__enter__()
            documents = {
                link(1)["canonical_url"]: list_html(post_ids, link(2)["canonical_url"]),
                link(2)["canonical_url"]: list_html(
                    [int(post_ids[-1]) - 1], link(3)["canonical_url"]
                ),
            }

            def serve(route):
                request = route.request
                if request.is_navigation_request() and request.url in documents:
                    route.fulfill(
                        content_type="text/html; charset=utf-8", body=documents[request.url]
                    )
                else:
                    route.abort()

            self._page.context.route("**/*", serve)
            return self

    return RoutedListChrome


@pytest.mark.parametrize(
    ("http_status", "session_data", "held"),
    [
        (200, None, False),
        (429, None, False),
        (403, None, False),
        (200, "chromium_loopback", False),
        (200, None, True),
    ],
    indirect=["session_data"],
    ids=[
        "two_due_lists",
        "rate_limited",
        "access_blocked",
        "stop_after_chrome_list",
        "list_while_foreground_held",
    ],
)
def test_durable_list_work_while_writer_still_owns_its_post(
    monkeypatch, pilot, session_data, http_status, held
):
    stop_with_chrome = session_data.allow_loopback
    roots = session_data.watch, session_data.legacy, session_data.batch
    database = session_data.watch / "watch.sqlite"
    clock = FakeClock(datetime.now(UTC) + timedelta(seconds=62))
    assert (
        run_scan(roots[0], clock, observed(lambda t: snapshot([200], t, links=[link()])))["status"]
        == "watch_test_completed"
    )
    clock.wait(60)
    if stop_with_chrome:
        pytest.importorskip("playwright.sync_api")
        if sys.platform != "win32":
            executable = shutil.which("chromium") or shutil.which("google-chrome")
            if not executable:
                pytest.skip("Installed Chromium unavailable")
            monkeypatch.setattr(watch_browser, "require_windows", lambda: None)
            monkeypatch.setattr(watch_browser, "browser_executable", lambda _: Path(executable))

    stop = Event()
    rate_limited = Event()
    owner = get_ident()
    checks = [Event(), Event()]
    inside_first_save = Event()
    events, owned, starts = [], [], []
    detail, save = local_workers(monkeypatch, pilot, clock, events, owned)
    regular_save = post_worker.save_body_image

    def slow_image(*args, **kwargs):
        if not starts and not held:
            inside_first_save.set()
            for completed in checks[: 2 if http_status == 200 and not stop_with_chrome else 1]:
                # Simulate a busy disk/dialog at the point where the post worker owns the
                # image. There is no artificial delay in the monitor's scheduling code.
                clock.wait(61)
                if stop_with_chrome:
                    assert rate_limited.wait(8)
                    clock.wait(599)
                    assert not completed.wait(0.6)
                    clock.wait(1)
                assert completed.wait(35 if stop_with_chrome else 8), (
                    "A due list check did not finish during the save"
                )
            inside_first_save.clear()
        starts.append(kwargs["post_url"])
        return regular_save(*args, **kwargs)

    if held:
        from image_monitor.monitor_foreground import ForegroundControl

        pilot.focus_ready = False

        def manual_resume(control, page, ui, url, title):
            control.waited = True
            control.on_hold()
            inside_first_save.set()
            for checked in checks:
                clock.wait(61)
                assert checked.wait(8)
                assert not pilot.saves and not starts
            inside_first_save.clear()
            pilot.focus_ready = True
            ui.assert_target_ready()
            control.resumed = True
            control.on_resume()

        monkeypatch.setattr(ForegroundControl, "wait", manual_resume)
    monkeypatch.setattr(post_worker, "save_body_image", slow_image)
    outcomes = iter(
        [
            listing(201, 200),
            listing(202, 201, 200) if http_status == 200 else http_failure(http_status, "600"),
            listing(203, 202, 201),
        ]
    )
    threads, scans = [], []

    def backend(*_args, **_kwargs):
        threads.append(get_ident())
        if get_ident() != owner:
            assert inside_first_save.is_set()
            with pytest.raises(WatchRunBusy), watch_run_lock(database, watch_runtime.DEFAULT_SCOPE):
                pass
            if stop_with_chrome:
                if len(threads) == 2:
                    return ScriptedBrowser([http_failure(429, "600")])
                return routed_list_chrome([202, 201, 200])(*_args, **_kwargs)
        return ScriptedBrowser([next(outcomes)])

    def discover(*args, **kwargs):
        result = run_auto_discovery(
            *args,
            **kwargs,
            run_cycle=partial(watch_runtime.run_watch_trial, backend_factory=backend),
        )
        scans.append((result["status"], result["reason"], result["browser_closed"]))
        if stop_with_chrome and result["status"] == "waiting":
            rate_limited.set()
        if get_ident() != owner and http_status != 200:
            assert result["status"] == ("blocked" if http_status == 403 else "waiting"), result
            checks[0].set()
        return result

    def progress(summary):
        if summary["phase"] == "scanned_during_save":
            with QueueStore(database, read_only=True) as queue:
                posts = WatchStore(queue).list_candidates(MONITOR_SCOPE)
                assert any(
                    row["post_id"] == str(201 + summary["list_checks_during_save"]) for row in posts
                )
            if stop_with_chrome:
                stop.set()
            checks[summary["list_checks_during_save"] - 1].set()

    report = run_auto_monitor(
        *roots,
        max_cycles=None if stop_with_chrome else 3,
        should_stop=stop.is_set if stop_with_chrome else None,
        clock=clock,
        scan_runner=discover,
        on_progress=progress,
        collect_runner=partial(
            monitor_collect.collect_session_turn, detail_runner=detail, save_runner=save
        ),
    )
    assert [step for step, *_ in events].count("save") == len(starts), (
        scans,
        len(threads),
        rate_limited.is_set(),
        stop.is_set(),
        report["last_collection"],
    )
    assert all(thread != owner for thread in threads[1:]) and threads[0] == owner
    assert all(browser.browser_closed for browser in owned)
    if held:
        assert (
            report["foreground_resume_clicked"] is True
            and report["list_checks_during_foreground_hold"] == 2
        )
        assert all(c.get("during_foreground_hold") for c in report["recent_list_checks"])
    if stop_with_chrome:
        assert report["status"] == "auto_monitor_stopped", report
        assert report["list_checks"] == report["new_candidates"] == 2
        assert report["list_checks_during_save"] == report["posts_saved"] == len(starts) == 1
        assert len(threads) == 3
        with watch_run_lock(database, watch_runtime.DEFAULT_SCOPE):
            pass  # Both browser owners released the scope.
    elif http_status == 200:
        assert report["status"] == "auto_monitor_completed", report
        assert report["cycles_completed"] == report["new_candidates"] == report["list_checks"] == 3
        assert (
            report["list_checks_during_save"]
            == report["files_verified"]
            == report["posts_saved"]
            == 2
        )
        assert len(threads) == 3 and len(set(starts)) == 2
    else:
        assert report["status"] == (
            "auto_monitor_blocked" if http_status == 403 else "auto_monitor_waiting"
        ), report
        assert report["list_checks_during_save"] == 0 and report["list_checks"] == 1
        assert (
            report["native_save_tasks_started"] == report["newly_saved_files"] == len(starts) == 1
        )
        assert len(threads) == 2
        with QueueStore(database, read_only=True) as queue:
            state = WatchStore(queue).get_state(MONITOR_SCOPE)
            status, due = watch_runtime._eligibility(queue, state, clock.now())
            if http_status == 403:
                assert status == "blocked"
            else:
                assert status == "waiting" and due >= clock.now() + timedelta(seconds=599)


def test_list_only_depth_sixteen_continues_during_image_save(monkeypatch, pilot, session_data):
    from test_monitor_long_gap import SearchFeed, read_state

    from image_monitor.auto_monitor_cli import _describe_result

    data = session_data
    clock = FakeClock(datetime.now(UTC) + timedelta(seconds=62))
    feed = SearchFeed(list(range(50, 0, -1)), window_size=11)
    assert feed.run(data.watch, clock)["status"] == "baseline"
    checkpoint, _ = read_state(data.watch)
    feed.ids[:0] = range(249, 50, -1)

    def scan(root, *, clock, **kwargs):
        return feed.run(root, clock)

    def list_trial():
        return run_auto_monitor(
            data.watch, None, None, clock=clock, list_only=True, max_cycles=8, scan_runner=scan
        )

    for _ in range(20):
        if feed.run(data.watch, clock).get("recovery_depth") == 8:
            break
    trial = list_trial()
    assert trial["reason"] == "cycle_limit_reached" and trial["last_list"]["recovery_depth"] == 16
    assert trial["files_verified"] == 0
    _, known = read_state(data.watch)

    events, browsers = [], []
    detail, save = local_workers(monkeypatch, pilot, clock, events, browsers)
    write_image = post_worker.save_body_image
    saved = []
    concurrent_list = Event()

    def slow_first_image(*args, **kwargs):
        if not saved:
            feed.ids.insert(0, 250)
            clock.wait(61)
            assert concurrent_list.wait(45), "List recovery did not finish while saving the image"
        saved.append(kwargs["post_url"])
        return write_image(*args, **kwargs)

    def progress(report):
        if report["phase"] == "scanned_during_save":
            concurrent_list.set()

    monkeypatch.setattr(post_worker, "save_body_image", slow_first_image)
    result = run_auto_monitor(
        data.watch,
        data.legacy,
        data.batch,
        max_cycles=2,
        clock=clock,
        scan_runner=scan,
        on_progress=progress,
        collect_runner=partial(
            monitor_collect.collect_session_turn, detail_runner=detail, save_runner=save
        ),
    )
    assert result["status"] == "auto_monitor_completed", result
    assert result["list_checks_during_save"] == 1
    assert [c["recovery_depth"] for c in result["recent_list_checks"]] == [17, 18]
    assert result["newly_saved_files"] == result["posts_saved"] == len(set(saved)) == 2
    assert len(list(data.batch.glob("tasks/*/session-*/images/**/001.png"))) == 2
    assert all(browser.browser_closed for browser in browsers)
    current, found = read_state(data.watch)
    assert current == checkpoint and known.items() <= found.items() and "250" in found
    summary = _describe_result(result)["auto_test_summary_ko"]
    assert "이전 기록 복구 위치 16쪽" in summary and "17쪽 → 18쪽(이미지 저장 중)" in summary
    clock.wait(60)
    assert list_trial()["reason"] == "list_coverage_confirmed"
    current, final = read_state(data.watch)
    assert current != checkpoint and found.items() <= final.items()
    assert set(final) == {str(post) for post in feed.ids if post > 50}
