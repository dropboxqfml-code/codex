"""Prove the automatic reader can recover content focus inside its own Windows Chrome."""

import time
import uuid

import pytest
from test_windows_post_pipeline import (
    bind_and_foreground_ci_window,
    close_ci_browser,
)
from test_windows_post_pipeline import pytestmark as windows_ci_only

from image_monitor.browser_completion import BrowserCompletion
from image_monitor.post_worker import NativeRuntime

pytestmark = windows_ci_only


def focus_owned_omnibox(page, ui):
    """Move real keyboard focus to this fixture's toolbar, keeping its page visible."""
    window = ui.desktop.window(handle=ui.target_hwnd).wrapper_object()
    edits = [
        e for e in window.descendants(control_type="Edit") if e.is_visible() and e.is_enabled()
    ]
    assert len(edits) == 1
    ui.assert_control_ready(edits[0], window)
    edits[0].element_info.element.SetFocus()
    page.wait_for_function("document.visibilityState === 'visible' && !document.hasFocus()")
    ui.assert_target_ready()
    return window


def test_visible_page_behind_its_own_omnibox_accepts_one_focus_click(tmp_path, monkeypatch):
    from ctypes import wintypes

    import psutil

    runtime = NativeRuntime()
    profile = tmp_path / "profile"
    profile.mkdir()
    process = runtime.launch(profile, "chrome")
    owned = psutil.Process(process.pid)
    created = owned.create_time()
    ui = session = None
    try:
        page = runtime.attach(profile, process)
        session = runtime.browser.new_browser_cdp_session()
        title = f"Image Monitor content focus {uuid.uuid4().hex}"
        page.goto(f"data:text/html,<title>{title}</title><main>Owned fixture</main>")
        ui = bind_and_foreground_ci_window(process, page)
        window = focus_owned_omnibox(page, ui)

        original = page.evaluate_handle
        clicks = []

        def click_focus_hint(script):
            host = original(script)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                ui.assert_target_ready()
                controls = [
                    button
                    for button in window.descendants(control_type="Button")
                    if button.window_text() == "이 창에서 저장 계속" and button.is_visible()
                ]
                if len(controls) == 1:
                    button = controls[0]
                    assert button.is_enabled() and button.process_id() in ui.process_ids()
                    mid = button.rectangle().mid_point()
                    ui.user32.WindowFromPoint.argtypes = [wintypes.POINT]
                    ui.user32.WindowFromPoint.restype = wintypes.HWND
                    hwnd = ui.user32.WindowFromPoint(wintypes.POINT(mid.x, mid.y))
                    assert ui.belongs_to_target(hwnd)
                    ui.assert_target_ready()
                    button.click_input()
                    clicks.append(True)
                    return host
                page.wait_for_timeout(100)
            host.dispose()
            pytest.fail("The owned source focus control did not appear in the Chrome UI tree")

        monkeypatch.setattr(page, "evaluate_handle", click_focus_hint)
        # Exercise the user fallback when the automatic control cannot restore focus.
        monkeypatch.setattr(BrowserCompletion, "_click_focus_control", lambda self: None)
        original_html = page.content()
        with BrowserCompletion(
            runtime.browser, runtime.context, page, "chrome", ui=ui, allow_focus_prompt=True
        ) as reader:
            assert reader._read_model()["items_available"]
            assert page.evaluate("document.hasFocus()") is True
        assert clicks == [True]
        assert page.content() == original_html and page.title() == title
        assert runtime.context.pages == [page]
    finally:
        try:
            close_ci_browser(process, owned, created, session, ui)
        finally:
            runtime.disconnect()


def resume_name_prompt(page, monkeypatch):
    poll = page.wait_for_timeout

    def click_when_prompted(interval):
        button = page.get_by_role("button", name="파일명 비교 계속")
        if button.count():
            button.click(timeout=5_000)
        else:
            poll(interval)

    monkeypatch.setattr(page, "wait_for_timeout", click_when_prompted)


def test_name_trial_resumes_from_owned_omnibox_then_reads_and_cancels(tmp_path, monkeypatch):
    from contextlib import closing, contextmanager
    from datetime import UTC, datetime, timedelta

    from playwright.sync_api import sync_playwright
    from test_name_trial import LocalPage, exercise
    from test_windows_post_pipeline import foreground_ci_window

    from image_monitor import name_trial
    from image_monitor.configured_search import open_profiles
    from image_monitor.native_probe import browser_executable
    from image_monitor.recorded_save import run_recorded_save

    real_browser = name_trial.reference_browser
    with closing(open_profiles(tmp_path / "search.sqlite")) as db, sync_playwright() as driver:

        @contextmanager
        def session():
            with real_browser(driver, tmp_path, "chrome") as (page, bind):

                def bind_with_toolbar_focus():
                    ui = bind()
                    foreground_ci_window(page, ui)
                    focus_owned_omnibox(page, ui)
                    return ui

                resume_name_prompt(page, monkeypatch)
                yield page, bind_with_toolbar_focus

        def save_from_reference(origin, url, profile, assets):
            headless = driver.chromium.launch(
                executable_path=str(browser_executable("chrome")), headless=True
            )
            try:
                page = LocalPage(headless.new_page(accept_downloads=False), url, origin)
                later = datetime.now(UTC) + timedelta(minutes=2)
                saved = run_recorded_save(db, profile, page, tmp_path, now=lambda: later)
                assert saved["status"] == "body_saved", saved
                files = list((tmp_path / "saved-images").rglob("*.png"))
                assert len(files) == 1 and files[0].name == "render-first.png"
                assert files[0].read_bytes() == assets["/render-first.png"][1]
            finally:
                headless.close()

        result = exercise(
            db, tmp_path, monkeypatch, session(), after_comparison=save_from_reference
        )
        assert result["focus_resume"] == "resumed"


def test_recover_two_held_images_using_real_chrome_dialogs(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from playwright.sync_api import sync_playwright
    from test_name_recovery import exercise_recovery
    from test_windows_post_pipeline import foreground_ci_window

    from image_monitor.name_trial import reference_browser

    with sync_playwright() as driver:

        @contextmanager
        def session():
            with reference_browser(driver, tmp_path, "chrome") as (page, bind):

                def foreground():
                    ui = bind()
                    foreground_ci_window(page, ui)
                    return ui

                resume_name_prompt(page, monkeypatch)
                yield page, foreground

        exercise_recovery(
            tmp_path, monkeypatch, session(), ["render-first.png", "render-animation.gif"]
        )


@pytest.mark.parametrize("stored_name", ["render-first.png", "from-header.png"])
def test_compare_collected_filename_with_real_chrome_dialog(tmp_path, monkeypatch, stored_name):
    from contextlib import closing, contextmanager

    from playwright.sync_api import sync_playwright
    from test_saved_name import exercise_saved_name
    from test_windows_post_pipeline import foreground_ci_window

    from image_monitor.configured_search import open_profiles
    from image_monitor.name_trial import reference_browser

    with sync_playwright() as driver:

        @contextmanager
        def session():
            with reference_browser(driver, tmp_path, "chrome") as (page, bind):

                def foreground():
                    ui = bind()
                    foreground_ci_window(page, ui)
                    return ui

                resume_name_prompt(page, monkeypatch)
                yield page, foreground

        result = exercise_saved_name(tmp_path, monkeypatch, session(), stored_name=stored_name)
        if stored_name == "render-first.png":
            assert result in {"full_match", "stem_match"}
        else:
            assert result == "different"
            with closing(open_profiles(tmp_path / "db")) as db:
                assert db.execute(
                    "SELECT filename,relative_path,comparison_only FROM native_saved_files"
                ).fetchall() == [("render-first.png", None, 1)]
