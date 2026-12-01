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
from image_monitor.native_ui import NativeDesktopUnavailable, WindowsUI

LEAVES = ["render-first.png", "render-photo.jpg", "render-animation.gif"]


def wait_desktop(check, *, available, timeout):
    deadline = time.monotonic() + timeout
    while True:
        try:
            check()
            active = True
        except NativeDesktopUnavailable:
            active = False
        if active == available:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("Timed out waiting for " + ("unlock" if available else "lock"))
        time.sleep(0.25)


def exercise_lock_recovery(tmp_path, monkeypatch, open_browser, wait=wait_desktop):
    assets = fixture_assets("Windows 잠금 복구 시험")
    profile = SearchProfile.parse(DEFAULTS)
    clock = Clock()  # Advance only the collector's request interval on our loopback server.
    db_file = tmp_path / "db"
    folder = tmp_path / "saved-images" / "normal-comic_new6" / "post-17"
    url = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    click_orders = []
    desktop_check = None
    lock_observed = False

    def log(**fields):
        print(json.dumps(fields, ensure_ascii=False), flush=True)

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
                    nonlocal desktop_check
                    ui = bind()
                    desktop_check = ui.assert_input_desktop
                    ready = ui.assert_target_ready

                    def guarded():
                        nonlocal lock_observed
                        if not lock_observed and (folder / "image-1").is_dir():
                            ready()
                            page.evaluate("""() => {
                                const p = document.createElement('p');
                                p.textContent = '첫 장 저장 완료 · 지금 Win+L로 잠그세요. '
                                    + '10초 뒤 평소처럼 잠금을 해제하세요.';
                                p.style.cssText = 'position:fixed;inset:0 0 auto;background:white;'
                                    + 'color:black;padding:24px;font:24px sans-serif;z-index:99999';
                                document.body.append(p);
                            }""")
                            log(stage="waiting_for_user_lock", saved=1)
                            wait(desktop_check, available=False, timeout=120)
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
        wait(desktop_check, available=True, timeout=300)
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

    def check():
        if not available:
            raise NativeDesktopUnavailable("Simulated noninteractive desktop")

    @contextmanager
    def session(*_):
        with browser.new_context() as context:
            page = context.new_page()
            page.add_init_script(
                "document.addEventListener('contextmenu', e => e.preventDefault())"
            )
            ui = MagicMock(spec=WindowsUI)
            ui.assert_input_desktop.side_effect = ui.assert_target_ready.side_effect = check
            ui.read_image_name.side_effect = names
            yield page, lambda: ui

    def transition(check, **options):
        nonlocal available
        available = options["available"]
        wait_desktop(check, **options)

    exercise_lock_recovery(tmp_path, monkeypatch, session, transition)
