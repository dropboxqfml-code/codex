"""User-operated Windows lock/unlock trial with the production image name recovery path."""

import ctypes
import hashlib
import json
import os
import sys
import time
from contextlib import closing, contextmanager
from unittest.mock import MagicMock

import pytest
from test_configured_search import Clock
from test_name_recovery import seed_name_holds
from test_name_trial import LocalPage
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets, serve_fixtures

from image_monitor import PUBLIC_VERSION, name_recovery
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles
from image_monitor.native_ui import WindowsUI
from image_monitor.session_events import LOCK, UNLOCK, SessionEvents, watch_session_changes

LEAVES = ["render-first.png", "render-photo.jpg", "render-animation.gif"]


def log(**fields):
    print(json.dumps(fields, ensure_ascii=False), flush=True)


def wait_desktop(probe, *, available, timeout, events=None, prior_unlocks=0):
    phase = "unlock" if available else "lock"
    start = time.monotonic()
    previous = None
    next_report = start
    try:
        while True:
            desktop, session = probe()
            now = time.monotonic()
            state = {"input_desktop": desktop, "session_state": session}
            notice = events.poll() if events is not None else "none"
            if events is not None:
                state.update(
                    last_notification=notice,
                    lock_count=events.lock_count,
                    unlock_count=events.unlock_count,
                    registration=events.registration,
                )
            if state != previous or now >= next_report:
                log(stage="waiting_for_" + phase, elapsed_seconds=int(now - start), **state)
                previous, next_report = state, now + 15
            if available:
                if (
                    desktop == "default"
                    and "locked" not in (notice, session)
                    and (
                        session == "unlocked"
                        or (notice == "unlocked" and events.unlock_count > prior_unlocks)
                    )
                ):
                    return
            elif "locked" in (notice, session):
                return events.unlock_count if events is not None else 0
            if now - start >= timeout:
                log(stage=phase + "_not_observed", **state)
                raise TimeoutError("Timed out waiting for " + phase)
            time.sleep(0.25)
    except KeyboardInterrupt:
        log(stage=phase + "_wait_interrupted")
        raise


def offer_lock_request(ui):
    # This native prompt exists only in the interactive Windows acceptance test.
    import win32api
    import win32con

    choice = win32api.MessageBox(
        ui.target_hwnd,
        "첫 장을 저장했습니다. 지금 이 Windows 세션을 잠그시겠습니까?\n"
        "예: Windows에 잠금을 요청합니다.\n아니요: 직접 Win+L을 누릅니다.\n"
        "잠긴 뒤 약 10초 후 평소처럼 잠금을 해제하세요.",
        "이미지 복구 잠금 시험",
        win32con.MB_YESNOCANCEL | win32con.MB_ICONQUESTION | win32con.MB_DEFBUTTON2,
    )
    if choice == win32con.IDNO:
        log(stage="manual_lock_selected")
        return
    if choice != win32con.IDYES:
        log(stage="user_cancelled")
        raise RuntimeError("User cancelled lock trial")
    ui.user32.LockWorkStation.argtypes = []
    ui.user32.LockWorkStation.restype = ctypes.c_int
    accepted = bool(ui.user32.LockWorkStation())
    error = None if accepted else ctypes.get_last_error()
    log(stage="lock_request", accepted=accepted, error_code=error)


def exercise_lock_recovery(
    tmp_path, monkeypatch, open_browser, wait=wait_desktop, *, events=None, offer_lock=None
):
    assets = fixture_assets("Windows 잠금 복구 시험")
    profile = SearchProfile.parse(DEFAULTS)
    clock = Clock()  # Advance only the collector's request interval on our loopback server.
    db_file = tmp_path / "db"
    folder = tmp_path / "saved-images" / "normal-comic_new6" / "post-17"
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    click_orders = []
    desktop_probe = None
    lock_observed = False
    prior_unlocks = 0

    def fingerprint(order):
        (photo,) = (folder / f"image-{order}").iterdir()
        digest = hashlib.sha256(photo.read_bytes()).hexdigest()
        assert digest == hashlib.sha256(assets["/" + LEAVES[order - 1]][1]).hexdigest()
        return photo.name, digest, photo.stat().st_mtime_ns

    with serve_fixtures(assets) as (origin, hits):
        with closing(open_profiles(db_file)) as db, db:
            seed_name_holds(db, origin, profile.identity(), url, clock, "name_unresolved")

        @contextmanager
        def session(*args):
            with open_browser(*args) as (page, bind):
                page.expose_function("recordImageClick", lambda order: click_orders.append(order))
                page.add_init_script("""document.addEventListener('contextmenu', e => {
                    const images = [...document.querySelectorAll('.write_div img')];
                    const order = images.indexOf(e.target);
                    if (e.isTrusted && order >= 0) window.recordImageClick(order + 1);
                }, true)""")

                def bind_with_lock_prompt():
                    nonlocal desktop_probe
                    ui = bind()
                    desktop_probe = ui.input_desktop_state
                    ready = ui.assert_target_ready

                    def guarded():
                        nonlocal lock_observed, prior_unlocks
                        if not lock_observed and (folder / "image-1").is_dir():
                            ready()
                            page.evaluate("""() => {
                                const prompt = document.createElement('dialog');
                                prompt.lang = 'ko';
                                prompt.textContent = '첫 장 저장 완료 · 직접 잠그기를 선택하면 '
                                    + 'Win+L을 누르세요. 잠금 10초 후 해제하세요.';
                                prompt.style.cssText = 'max-width:32em;padding:2em;'
                                    + 'color:black;background:white;font:24px sans-serif';
                                document.body.append(prompt);
                                prompt.showModal();
                            }""")
                            log(stage="waiting_for_user_lock", saved=1)
                            if offer_lock is not None:
                                offer_lock(ui)
                            prior_unlocks = wait(
                                desktop_probe, available=False, timeout=120, events=events
                            )
                            lock_observed = True
                        # An independent production guard must itself stop the next input.
                        ready()

                    ui.assert_target_ready = guarded
                    return ui

                yield LocalPage(page, url, origin), bind_with_lock_prompt

        monkeypatch.setattr(name_recovery, "reference_browser", session)

        def run():
            with closing(open_profiles(db_file)) as db:
                return name_recovery.recover_names(
                    db, profile, None, tmp_path, now=clock.now, sleep=clock.sleep
                )

        first = run()
        log(stage="first_recovery", result=first, right_clicks=click_orders)
        assert lock_observed and first["status"] == "recovery_focus_interrupted", first
        assert first["focus_stop_reason"] == "desktop_unavailable"
        assert first["focus_stop_image_order"] == 2 and first["focus_unattempted_images"] == 1
        assert first["saved_files"] == 1 and first["remaining_name_holds"] == 2
        assert click_orders == [1] and sorted(p.name for p in folder.iterdir()) == ["image-1"]
        before = fingerprint(1)
        wait(desktop_probe, available=True, timeout=300, events=events, prior_unlocks=prior_unlocks)
        log(stage="interactive_desktop_returned")
        after = run()
        log(stage="second_recovery", result=after, right_clicks=click_orders)
        assert after["status"] == "recovery_checked" and after["saved_files"] == 2, after
        assert after["remaining_name_holds"] == 0 and click_orders == [1, 2, 3]
        assert fingerprint(1) == before
        fingerprints = [fingerprint(order) for order in (1, 2, 3)]
        assert run()["status"] == "no_deferred_names" and hits.count("/post") == 2
        log(
            version=PUBLIC_VERSION,
            saved_before_lock=1,
            added_after_unlock=2,
            first_file_unchanged=True,
            final_files=[name for name, _, _ in fingerprints],
        )


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("IMAGE_MONITOR_LOCK_TRIAL") != "1",
    reason="Requires the user-operated Windows lock trial launcher",
)
def test_windows_user_lock_unlock(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    with watch_session_changes() as events, sync_playwright() as driver:
        log(
            stage="notification_setup",
            registration=events.registration,
            session_id=events.own_session,
        )
        real_browser = name_recovery.reference_browser

        def open_browser(_, root, kind):
            return real_browser(driver, root, kind, session_events=events)

        exercise_lock_recovery(
            tmp_path, monkeypatch, open_browser, events=events, offer_lock=offer_lock_request
        )


@pytest.mark.parametrize("stale_query", [False, True])
def test_lock_trial_replay(browser, tmp_path, monkeypatch, stale_query):
    events = SessionEvents(123)
    available = True
    names = iter(LEAVES)

    def probe():
        # Regression: OpenInputDesktop can still identify Default during the lock.
        return "default", "unlocked" if available or stale_query else "locked"

    @contextmanager
    def session(*_):
        with browser.new_context() as context:
            page = context.new_page()
            page.add_init_script(
                "document.addEventListener('contextmenu', e => e.preventDefault())"
            )
            ui = MagicMock(spec=WindowsUI)
            ui.session_events = events
            ui.input_desktop_state.side_effect = probe
            ui.assert_target_ready.side_effect = lambda: WindowsUI.assert_input_desktop(ui)
            ui.read_image_name.side_effect = names
            yield page, lambda: ui

    def transition(check, **options):
        nonlocal available
        available = options["available"]
        if stale_query:
            events.receive(UNLOCK if available else LOCK, 123)
        return wait_desktop(check, **options)

    exercise_lock_recovery(tmp_path, monkeypatch, session, transition, events=events)


@pytest.mark.parametrize(
    "desktop,session,available",
    [
        ("other", "unlocked", False),
        ("unavailable", "unknown_flags", False),
        ("default", "locked", True),
        ("other", "unlocked", True),
        ("default", "query_error_5", True),
    ],
)
def test_missing_session_transition_reports_observations(desktop, session, available, capsys):
    with pytest.raises(TimeoutError):
        wait_desktop(lambda: (desktop, session), available=available, timeout=0)
    report = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert report == {
        "stage": "unlock_not_observed" if available else "lock_not_observed",
        "input_desktop": desktop,
        "session_state": session,
    }


@pytest.mark.parametrize("answer,requested", [(6, True), (7, False), (2, False)])
def test_only_explicit_yes_requests_workstation_lock(monkeypatch, answer, requested):
    from types import SimpleNamespace

    ui = MagicMock()
    ui.user32.LockWorkStation.return_value = 1
    api = SimpleNamespace(MessageBox=lambda *_: answer)
    flags = SimpleNamespace(
        IDYES=6, IDNO=7, MB_YESNOCANCEL=3, MB_ICONQUESTION=32, MB_DEFBUTTON2=256
    )
    monkeypatch.setitem(sys.modules, "win32api", api)
    monkeypatch.setitem(sys.modules, "win32con", flags)
    if answer == 2:
        with pytest.raises(RuntimeError, match="cancelled"):
            offer_lock_request(ui)
    else:
        offer_lock_request(ui)
    assert ui.user32.LockWorkStation.call_count == int(requested)


def test_notification_window_filters_session_and_cleans_up(monkeypatch):
    from types import SimpleNamespace

    from image_monitor import session_events

    window = SimpleNamespace()
    gui = MagicMock()
    ts = MagicMock()
    gui.WNDCLASS.return_value = window
    gui.RegisterClass.return_value = 30
    gui.CreateWindow.return_value = 99
    msg = session_events.WM_WTSSESSION_CHANGE
    messages = [(99, msg, LOCK, 321), (99, msg, LOCK, 123), (99, msg, UNLOCK, 123)]
    gui.PeekMessage.side_effect = [(1, m) for m in messages] + [(0, None)]
    gui.DispatchMessage.side_effect = lambda m: window.lpfnWndProc(*m)
    monkeypatch.setitem(sys.modules, "win32api", MagicMock())
    monkeypatch.setitem(sys.modules, "win32gui", gui)
    monkeypatch.setitem(sys.modules, "win32ts", ts)
    monkeypatch.setattr(session_events, "session_id", lambda: 123)
    with watch_session_changes() as events:
        assert events.registration == "registered"
        ts.WTSRegisterSessionNotification.assert_called_once_with(99, 0)
        assert events.poll() == "unlocked" and (events.lock_count, events.unlock_count) == (1, 1)
    ts.WTSUnRegisterSessionNotification.assert_called_once_with(99)
    gui.DestroyWindow.assert_called_once_with(99)
    gui.UnregisterClass.assert_called_once_with(30, window.hInstance)
    assert events.pump is None
