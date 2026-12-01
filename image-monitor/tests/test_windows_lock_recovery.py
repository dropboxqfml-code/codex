"""User-operated Windows lock/unlock trial with the production image name recovery path."""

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

LEAVES = ["render-first.png", "render-photo.jpg", "render-animation.gif"]


def log(**fields):
    print(json.dumps(fields, ensure_ascii=False), flush=True)


def wait_desktop(probe, *, available, timeout):
    phase = "unlock" if available else "lock"
    start = time.monotonic()
    previous = None
    next_report = start
    try:
        while True:
            desktop, session = probe()
            now = time.monotonic()
            state = {"input_desktop": desktop, "session_state": session}
            if state != previous or now >= next_report:
                log(stage="waiting_for_" + phase, elapsed_seconds=int(now - start), **state)
                previous, next_report = state, now + 15
            if available and (desktop, session) == ("default", "unlocked"):
                return
            if not available and session == "locked":
                return
            if now - start >= timeout:
                log(stage=phase + "_not_observed", **state)
                raise TimeoutError("Timed out waiting for " + phase)
            time.sleep(0.25)
    except KeyboardInterrupt:
        log(stage=phase + "_wait_interrupted")
        raise


def exercise_lock_recovery(tmp_path, monkeypatch, open_browser, wait=wait_desktop):
    assets = fixture_assets("Windows 잠금 복구 시험")
    profile = SearchProfile.parse(DEFAULTS)
    clock = Clock()  # Advance only the collector's request interval on our loopback server.
    db_file = tmp_path / "db"
    folder = tmp_path / "saved-images" / "normal-comic_new6" / "post-17"
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    click_orders = []
    desktop_probe = None
    lock_observed = False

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
                        nonlocal lock_observed
                        if not lock_observed and (folder / "image-1").is_dir():
                            ready()
                            page.evaluate("""() => {
                                const prompt = document.createElement('dialog');
                                prompt.lang = 'ko';
                                prompt.textContent = '첫 장 저장 완료 · 지금 Win+L로 잠그세요. '
                                    + '10초 뒤 평소처럼 Windows 잠금을 해제하세요.';
                                prompt.style.cssText = 'max-width:32em;padding:2em;'
                                    + 'color:black;background:white;font:24px sans-serif';
                                document.body.append(prompt);
                                prompt.showModal();
                            }""")
                            log(stage="waiting_for_user_lock", saved=1)
                            wait(desktop_probe, available=False, timeout=120)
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
        wait(desktop_probe, available=True, timeout=300)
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

    with sync_playwright() as driver:
        real_browser = name_recovery.reference_browser

        def open_browser(_, root, kind):
            return real_browser(driver, root, kind)

        exercise_lock_recovery(tmp_path, monkeypatch, open_browser)


def test_lock_trial_replay(browser, tmp_path, monkeypatch):
    available = True
    names = iter(LEAVES)

    def probe():
        # Regression: OpenInputDesktop can still identify Default during the lock.
        return "default", "unlocked" if available else "locked"

    @contextmanager
    def session(*_):
        with browser.new_context() as context:
            page = context.new_page()
            page.add_init_script(
                "document.addEventListener('contextmenu', e => e.preventDefault())"
            )
            ui = MagicMock(spec=WindowsUI)
            ui.input_desktop_state.side_effect = probe
            ui.assert_target_ready.side_effect = lambda: WindowsUI.assert_input_desktop(ui)
            ui.read_image_name.side_effect = names
            yield page, lambda: ui

    def transition(check, **options):
        nonlocal available
        available = options["available"]
        wait_desktop(check, **options)

    exercise_lock_recovery(tmp_path, monkeypatch, session, transition)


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
