"""Collect a later keyword after another keyword has already recovered the same post."""

import hashlib
import json
import os
import sys
from contextlib import closing, contextmanager
from io import BytesIO
from unittest.mock import MagicMock

import pytest
from PIL import Image
from test_configured_search import Clock
from test_name_trial import LocalPage
from test_search_backlog import Panel, seed
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets, serve_fixtures

from image_monitor import PUBLIC_VERSION, name_recovery
from image_monitor.configured_search import (
    DEFAULTS,
    SearchProfile,
    collect_backlog,
    open_profiles,
    summary_ko,
)
from image_monitor.native_ui import NativeUIError, WindowsUI

POST = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
NAMES = ["render-first.png", "render-photo.jpg", "render-animation.gif"]


def exercise_late_discovery(tmp_path, monkeypatch, background, native, change):
    first, late = [
        SearchProfile.parse(DEFAULTS | {"keyword": word, "mode": "since", "start": "2026-11-01"})
        for word in ("첫 검색어", "나중 검색어")
    ]
    clock = Clock()
    assets = fixture_assets("나중에 발견한 글")
    db_path = tmp_path / "search.db"
    clicks = []
    with serve_fixtures(assets) as (origin, requests):

        def observe(page):
            page.expose_function("recordImageClick", lambda path: clicks.append(path))
            page.add_init_script("""document.addEventListener('contextmenu', e=>{
                if(e.isTrusted && e.target.matches('.write_div img'))
                    window.recordImageClick(new URL(e.target.currentSrc).pathname);
            }, true)""")

        @contextmanager
        def session(*args):
            with native(*args) as (page, bind):
                observe(page)
                yield LocalPage(page, POST, origin), bind

        monkeypatch.setattr(name_recovery, "reference_browser", session)

        def collect(profile):
            with closing(open_profiles(db_path)) as db, background.new_context() as ctx:
                seed(db, profile, clock.now(), ["17"])
                page = ctx.new_page()
                observe(page)
                if change == "disposition" and profile == late:
                    mime, body = assets["/" + NAMES[0]]
                    page.route(
                        origin + "/" + NAMES[0],
                        lambda r: r.fulfill(
                            content_type=mime, body=body, headers={"Content-Disposition": "inline"}
                        ),
                    )
                return collect_backlog(
                    db,
                    profile,
                    LocalPage(page, POST, origin),
                    tmp_path,
                    Panel(clock),
                    now=clock.now,
                )

        assert collect(first)["image_save_counts"] == {"name_unresolved": 3}
        with closing(open_profiles(db_path)) as db:
            recovered = name_recovery.recover_names(
                db, first, None, tmp_path, now=clock.now, sleep=clock.sleep
            )
            print(
                json.dumps(
                    {
                        "phase": "first_recovery",
                        "case": change,
                        "result": recovered,
                        "clicks": clicks,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            if change == "dialog_interruption":
                assert recovered["status"] == "recovery_failed"
                assert recovered["native_stage"] == "save_dialog_filename"
                assert recovered["native_stop_image_order"] == 3
                assert recovered["native_stop_post"] == "17"
                assert recovered["remaining_name_holds"] == 1 and recovered["saved_files"] == 2
                assert "test dialog" in recovered["native_error"]
                stored = [
                    (p, p.read_bytes(), p.stat().st_mtime_ns)
                    for p in (tmp_path / "saved-images").rglob("*")
                    if p.is_file()
                ]
                assert len(stored) == 2
                resumed = name_recovery.recover_names(
                    db, first, None, tmp_path, now=clock.now, sleep=clock.sleep
                )
                assert resumed["saved_files"] == 1 and resumed["remaining_name_holds"] == 0
                assert all(
                    p.read_bytes() == data and p.stat().st_mtime_ns == mtime
                    for p, data, mtime in stored
                )
            else:
                assert recovered["saved_files"] == 3, recovered
            assert db.execute("SELECT count(*) FROM native_saved_files").fetchone() == (3,)
            if change == "legacy":
                db.execute("DROP TABLE native_saved_files")
                db.commit()
            elif change == "browser_version":
                with db:
                    db.execute("UPDATE native_saved_files SET version='previous build'")

        def fingerprint():
            return {
                file.name: (hashlib.sha256(file.read_bytes()).hexdigest(), file.stat().st_mtime_ns)
                for file in (tmp_path / "saved-images").rglob("*")
                if file.is_file()
            }

        files = fingerprint()
        assert set(files) == set(NAMES)
        if change == "response":
            original_image = assets["/" + NAMES[0]]
            stream = BytesIO()
            Image.new("RGB", (4, 3), "green").save(stream, format="PNG")
            assets["/" + NAMES[0]] = ("image/png", stream.getvalue())
        if change in {"missing", "modified"}:
            file = next((tmp_path / "saved-images").rglob(NAMES[0]))
            if change == "missing":
                file.unlink()
            else:
                file.write_bytes(b"changed on disk")
            files = fingerprint()

        report = collect(late)
        print(
            json.dumps(
                {"phase": "later_collection", "case": change, "result": report}, ensure_ascii=False
            ),
            flush=True,
        )
        reused = {"none": 3, "dialog_interruption": 3, "legacy": 0, "browser_version": 0}.get(
            change, 2
        )
        expected = {}
        if reused:
            expected["already_saved"] = reused
        if reused < 3:
            expected["name_unresolved"] = 3 - reused
        assert report["image_save_counts"] == expected, report
        assert report.get("reused_native_files", 0) == reused and report["saved_files"] == 0
        reason = {
            "response": "response_changed",
            "missing": "saved_file_missing",
            "modified": "saved_file_unverified",
        }.get(change)
        expected_holds = {reason: 1} if reason else {}
        assert report.get("native_reuse_hold_reasons", {}) == expected_holds
        assert report["post_results"][0].get("native_reuse_hold_reasons", {}) == expected_holds
        if reason:
            assert "보류 사유" in summary_ko(report)
        assert fingerprint() == files
        assert clicks == ["/" + name for name in NAMES] + (
            ["/" + NAMES[2]] if change == "dialog_interruption" else []
        )
        with closing(open_profiles(db_path)) as db:
            rows = db.execute(
                "SELECT scope, outcome FROM image_collection_results ORDER BY scope, stable_key"
            ).fetchall()
            assert len(rows) == 6 and rows.count((first.identity(), "body_saved")) == 3
            assert rows.count((late.identity(), "already_saved")) == reused
            if reason:
                held_sources = db.execute(
                    """SELECT i.display_url FROM image_collection_results c
                       JOIN search_body_images i USING(scope,post,stable_key,browser)
                       WHERE c.scope=? AND c.outcome='name_unresolved'""",
                    (late.identity(),),
                ).fetchall()
                assert held_sources == [(origin + "/" + NAMES[0],)]
            if reused == 3:
                empty = name_recovery.recover_names(db, late, None, tmp_path)
                assert empty["status"] == "no_deferred_names"
        assert requests.count("/post") == 3 + int(change == "dialog_interruption")
        print(
            json.dumps(
                dict(
                    version=PUBLIC_VERSION,
                    case=change,
                    reused=reused,
                    new_files=report["saved_files"],
                    held=3 - reused,
                    hold_reasons=expected_holds,
                    discovery_records=len(rows),
                    native_clicks=clicks,
                    files_unchanged=fingerprint() == files,
                ),
                ensure_ascii=False,
            )
        )

        if change == "response":
            base = next((tmp_path / "saved-images").rglob(NAMES[0]))
            with closing(open_profiles(db_path)) as db:
                edited = name_recovery.recover_names(
                    db, late, None, tmp_path, now=clock.now, sleep=clock.sleep
                )
            assert edited["recovery_counts"] == {"body_saved": 1}, edited
            assert edited["saved_files"] == 1 and edited["remaining_name_holds"] == 0
            data = assets["/" + NAMES[0]][1]
            digest = hashlib.sha256(data).hexdigest()
            revision = base.parent / f"revision-{digest}" / NAMES[0]
            assert revision.read_bytes() == data
            timestamp = revision.stat().st_mtime_ns
            following = SearchProfile.parse(
                DEFAULTS | {"keyword": "세 번째 검색", "mode": "since", "start": "2026-11-01"}
            )
            replay = collect(following)
            assert replay["reused_native_files"] == 3 and replay["saved_files"] == 0
            assets["/" + NAMES[0]] = original_image
            restored = SearchProfile.parse(
                DEFAULTS | {"keyword": "원본 복귀", "mode": "since", "start": "2026-11-01"}
            )
            original_report = collect(restored)
            assert (
                original_report["reused_native_files"] == 3 and original_report["saved_files"] == 0
            )
            assert original_report.get("revision_files", 0) == 0
            assert revision.stat().st_mtime_ns == timestamp
            assert (
                hashlib.sha256(base.read_bytes()).hexdigest(),
                base.stat().st_mtime_ns,
            ) == files[NAMES[0]]
            assert clicks == ["/" + n for n in [*NAMES, NAMES[0]]]
            print(
                json.dumps(
                    dict(
                        phase="native_only_edit",
                        revision_sha256=digest,
                        saved=edited["saved_files"],
                        reused=replay["reused_native_files"],
                        restored_reused=original_report["reused_native_files"],
                        native_clicks=len(clicks),
                        original_preserved=True,
                    )
                )
            )


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "response",
        "missing",
        "modified",
        "legacy",
        "browser_version",
        "disposition",
        "dialog_interruption",
    ],
)
def test_late_discovery(browser, tmp_path, monkeypatch, change):
    answers = list(NAMES)
    if change == "dialog_interruption":
        answers.insert(2, NativeUIError("test dialog incomplete"))
    elif change == "response":
        answers.append(NAMES[0])
    names = iter(answers)

    @contextmanager
    def native(*_):
        with browser.new_context() as ctx:
            page = ctx.new_page()
            page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
            ui = MagicMock(spec=WindowsUI)

            def read():
                ui.stage = "save_dialog_filename"
                name = next(names)
                if isinstance(name, Exception):
                    raise name
                return name

            ui.read_image_name.side_effect = read
            yield page, lambda: ui

    exercise_late_discovery(tmp_path, monkeypatch, browser, native, change)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("IMAGE_MONITOR_BATCH_NAME_TRIAL") != "1",
    reason="Requires Windows Chrome and its native image menu",
)
@pytest.mark.parametrize("change", ["response", "missing"])
def test_windows_late_discovery(tmp_path, monkeypatch, change):
    from playwright.sync_api import sync_playwright

    from image_monitor.native_probe import browser_executable

    original = name_recovery.reference_browser
    with (
        sync_playwright() as driver,
        driver.chromium.launch(executable_path=str(browser_executable("chrome"))) as background,
    ):

        def native(_, root, kind):
            return original(driver, root, kind)

        exercise_late_discovery(tmp_path, monkeypatch, background, native, change)
