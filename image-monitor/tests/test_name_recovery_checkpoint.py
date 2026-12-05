"""Reopen a name-recovery database across document waits and interrupted file writes."""

import errno
import hashlib
import json
import os
import subprocess
import sys
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from test_configured_search import Clock
from test_name_recovery import seed_name_holds
from test_search_list import browser as browser
from test_search_list import open_test_browser
from test_windows_post_pipeline import fixture_assets

from image_monitor import configured_search, name_recovery
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.native_ui import NativeDesktopUnavailable, NativeFocusError, WindowsUI

HOST = "https://gall.dcinside.com"
POST = HOST + "/board/view/?id=comic_new6&no="
EXIT_AFTER_COMMIT = 86


@contextmanager
def fixture_page(browser, clock, visits):
    assets = fixture_assets("Document cooldown")
    ui = MagicMock(spec=WindowsUI)
    with browser.new_context() as context:

        def serve(route):
            url = route.request.url
            if url.startswith(POST):
                visits.append((url.removeprefix(POST), clock.now()))
                leaf = "/post"
            else:
                leaf = url.removeprefix(HOST)
            if leaf in assets:
                mime, body = assets[leaf]
                route.fulfill(content_type=mime, body=body)
            else:
                route.abort()

        context.route("**/*", serve)
        page = context.new_page()
        page.add_init_script("""document.addEventListener('contextmenu', event => {
            event.preventDefault();
            window.fixtureName = new URL(event.target.src).pathname.slice(1);
        })""")
        ui.read_image_name.side_effect = lambda: page.evaluate("window.fixtureName")
        yield page, lambda: ui


def interrupt_after_response(root, status):
    profile = SearchProfile.parse(DEFAULTS)
    clock = Clock()
    page = MagicMock()
    response = page.goto.return_value
    response.status = status
    response.header_value.return_value = "600" if status == 429 else None
    persist = configured_search.set_due

    def persist_then_exit(*args, **kwargs):
        persist(*args, **kwargs)
        if response.header_value.called:
            assert page.goto.call_args.args[0] == POST + "17"
            os._exit(EXIT_AFTER_COMMIT)

    with (
        closing(open_profiles(root / "db")) as db,
        patch.object(name_recovery, "reference_browser", return_value=nullcontext((page, None))),
        patch.object(configured_search, "set_due", persist_then_exit),
    ):
        name_recovery.recover_names(db, profile, None, root, now=clock.now, sleep=clock.sleep)


@pytest.mark.parametrize(("status", "delay"), [(429, 600), (503, 60)])
def test_document_wait_survives_process_exit(browser, tmp_path, status, delay):
    profile = SearchProfile.parse(DEFAULTS)
    scope = profile.identity()
    clock = Clock()
    path = tmp_path / "db"
    with closing(open_profiles(path)) as db, db:
        seed_name_holds(db, HOST, scope, POST + "17", clock, "body_saved")
    child = subprocess.run([sys.executable, __file__, str(tmp_path), str(status)], timeout=60)
    assert child.returncode == EXIT_AFTER_COMMIT

    # A newer hold normally has priority over the earlier, unvisited post.
    clock.sleep(1)
    with closing(open_profiles(path)) as db, db:
        seed_name_holds(db, HOST, scope, POST + "18", clock, "body_saved", post="18")
        (stored,) = db.execute("SELECT value FROM preferences WHERE key='next_request'").fetchone()
    due = datetime.fromisoformat(stored)
    assert due == Clock().now() + timedelta(seconds=delay)

    visits = []
    with patch.object(
        name_recovery, "reference_browser", lambda *_: fixture_page(browser, clock, visits)
    ):

        def run():
            with closing(open_profiles(path)) as db:
                return name_recovery.recover_names(
                    db, profile, None, tmp_path, batch=True, now=clock.now, sleep=clock.sleep
                )

        if delay > 60:
            assert run()["status"] == "waiting" and not visits
        clock.sleep(delay - 2)
        result = run()
    assert visits == [("17", due), ("18", due + timedelta(seconds=60))]
    assert result["status"] == "recovery_batch_checked" and result["remaining_name_holds"] == 0
    assert result["saved_files"] == 4
    with closing(open_profiles(path)) as db:
        assert not db.execute("SELECT post FROM name_recovery_probes").fetchall()
    print(
        json.dumps(
            {
                "exit_after_http": status,
                "cooldown_seconds": delay,
                "resumed_posts": [p for p, _ in visits],
                "saved": result["saved_files"],
            }
        )
    )


def interrupt_after_publication(root):
    clock = Clock()
    publish = name_recovery.publish_response

    def publish_then_exit(*args):
        assert publish(*args) == "body_saved"
        os._exit(EXIT_AFTER_COMMIT)

    with (
        open_test_browser() as browser,
        closing(open_profiles(root / "db")) as db,
        patch.object(
            name_recovery, "reference_browser", lambda *_: fixture_page(browser, clock, [])
        ),
        patch.object(name_recovery, "publish_response", publish_then_exit),
    ):
        name_recovery.recover_names(
            db,
            SearchProfile.parse(DEFAULTS),
            None,
            root,
            batch=True,
            now=clock.now,
            sleep=clock.sleep,
        )


@pytest.mark.parametrize("fault", ["published_exit", "repeated_full", "sqlite_full"])
def test_resume_interrupted_post_before_new_hold(browser, tmp_path, fault):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    path = tmp_path / "db"
    visits = []

    def run(db):
        with patch.object(
            name_recovery, "reference_browser", lambda *_: fixture_page(browser, clock, visits)
        ):
            return name_recovery.recover_names(
                db, profile, None, tmp_path, batch=True, now=clock.now, sleep=clock.sleep
            )

    publish = name_recovery.publish_response

    def full_on_gif(root, folder, name, *args):
        if name.endswith(".gif"):
            raise OSError(errno.ENOSPC, "fixture disk full")
        return publish(root, folder, name, *args)

    with closing(open_profiles(path)) as db, db:
        seed_name_holds(db, HOST, profile.identity(), POST + "17", clock, "body_saved")
    if fault == "published_exit":
        child = subprocess.run([sys.executable, __file__, str(tmp_path), fault], timeout=90)
        assert child.returncode == EXIT_AFTER_COMMIT
    else:
        with closing(open_profiles(path)) as db:
            if fault == "sqlite_full":
                db.executescript("""
                    CREATE TABLE padding (data BLOB);
                    CREATE TRIGGER no_space BEFORE UPDATE ON image_collection_results
                    WHEN NEW.outcome='body_saved' AND OLD.outcome='name_format_mismatch'
                    BEGIN INSERT INTO padding VALUES(zeroblob(2097152)); END;
                """)
                pages = db.execute("PRAGMA page_count").fetchone()[0]
                db.execute(f"PRAGMA max_page_count={pages + 2}")
            with (
                patch.object(name_recovery, "publish_response", full_on_gif)
                if fault == "repeated_full"
                else nullcontext()
            ):
                stopped = run(db)
            assert stopped["status"] == "disk_full" and stopped["remaining_name_holds"] == 1
            if fault == "sqlite_full":
                assert stopped["storage_checkpoint_error"] == "SQLITE_FULL"
                db.execute("DROP TRIGGER no_space")

    def files():
        return {
            p: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in (tmp_path / "saved-images").rglob("*")
            if p.is_file()
        }

    before = files()
    assert len(before) == (2 if fault == "sqlite_full" else 1)
    clock.sleep(1)
    with closing(open_profiles(path)) as db, db:
        seed_name_holds(db, HOST, profile.identity(), POST + "18", clock, "body_saved", post="18")
    if fault == "repeated_full":
        with (
            closing(open_profiles(path)) as db,
            patch.object(name_recovery, "publish_response", full_on_gif),
        ):
            stopped = run(db)
        assert [turn["post"] for turn in stopped["batch_posts"]] == ["17"]
        assert stopped["status"] == "disk_full" and stopped["saved_files"] == 0
        assert files() == before

    with closing(open_profiles(path)) as db:
        result = run(db)
        resumed = [turn["post"] for turn in result["batch_posts"]]
        assert resumed == ["17", "18"]
        assert result["remaining_name_holds"] == 0 and result["status"] == "recovery_batch_checked"
        assert result["saved_files"] == 4 - len(before)
        assert result["recovery_counts"].get("already_saved", 0) == int(fault != "repeated_full")
        assert db.execute("SELECT count(*) FROM name_recovery_probes").fetchone() == (0,)
    after = files()
    assert len(after) == 4 and all(after[p] == value for p, value in before.items())
    print(
        json.dumps(
            dict(
                storage_recovery=fault,
                resumed_posts=resumed,
                preserved=len(before),
                added=result["saved_files"],
                final_files=len(after),
            )
        )
    )


@pytest.mark.parametrize("reason", ["native_input_started", "desktop_unavailable"])
def test_focus_stop_resumes_same_post(browser, tmp_path, reason):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    path = tmp_path / "db"
    visits = []
    interrupted = True

    @contextmanager
    def session(*_):
        with fixture_page(browser, clock, visits) as (page, bind):
            ui = bind()

            def menu():
                ui.stage = "context_menu"
                if interrupted and page.evaluate("window.fixtureName") == "render-animation.gif":
                    if reason == "desktop_unavailable":
                        raise NativeDesktopUnavailable("test desktop unavailable")
                    raise NativeFocusError("test foreground changed during menu input")

            ui.click_save_image_menu.side_effect = menu
            yield page, bind

    def run():
        with (
            closing(open_profiles(path)) as db,
            patch.object(name_recovery, "reference_browser", session),
        ):
            return name_recovery.recover_names(
                db, profile, None, tmp_path, batch=True, now=clock.now, sleep=clock.sleep
            )

    def add_post(post):
        with closing(open_profiles(path)) as db, db:
            seed_name_holds(
                db, HOST, profile.identity(), POST + post, clock, "body_saved", post=post
            )

    add_post("17")
    stopped = run()
    assert stopped["status"] == "recovery_focus_interrupted"
    assert stopped["focus_stop_reason"] == reason and stopped["saved_files"] == 1
    folder = tmp_path / "saved-images"
    (first,) = [p for p in folder.rglob("*") if p.is_file()]
    stamp, digest = first.stat().st_mtime_ns, hashlib.sha256(first.read_bytes()).digest()

    clock.sleep(1)
    add_post("18")
    stopped_again = run()
    assert [post for post, _ in visits] == ["17", "17"]
    assert (
        stopped_again["status"] == "recovery_focus_interrupted"
        and stopped_again["saved_files"] == 0
    )

    interrupted = False
    result = run()
    resumed = [turn["post"] for turn in result["batch_posts"]]
    assert resumed == ["17", "18"] and [post for post, _ in visits] == ["17", "17", "17", "18"]
    assert result["remaining_name_holds"] == 0 and result["saved_files"] == 3
    assert (
        first.stat().st_mtime_ns == stamp and hashlib.sha256(first.read_bytes()).digest() == digest
    )
    assert len([p for p in folder.rglob("*") if p.is_file()]) == 4
    with closing(open_profiles(path)) as db:
        assert db.execute("SELECT count(*) FROM name_recovery_probes").fetchone() == (0,)
    print(
        json.dumps(
            dict(focus_recovery=reason, resumed_posts=resumed, preserved=1, added=3, final_files=4)
        )
    )


@pytest.mark.parametrize(
    "fault", ["blocked_folder", "permission_denied", "staged_read_denied", "staged_wrong_bytes"]
)
def test_write_failure_stops_and_resumes(browser, tmp_path, fault):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    path = tmp_path / "db"
    visits = []
    root = tmp_path / "saved-images"
    slot = root / name_recovery.image_folder(profile, "17", 2)
    blocked = True
    publish = name_recovery.publish_response

    def publish_image(root, folder, name, *args):
        if fault == "permission_denied" and blocked and root / folder == slot:
            raise PermissionError(errno.EACCES, "fixture write denied")
        if fault == "staged_wrong_bytes" and blocked and root / folder == slot:
            write_bytes = Path.write_bytes

            def corrupt_write(path, data):
                return write_bytes(path, bytes(len(data)) if path.name == "body-image" else data)

            with patch.object(Path, "write_bytes", corrupt_write):
                return publish(root, folder, name, *args)
        if fault == "staged_read_denied" and blocked and root / folder == slot:
            original_open = Path.open

            def open_file(path, mode="r", *options, **kwargs):
                if path.name == "body-image" and mode == "rb":
                    raise PermissionError(errno.EACCES, "fixture read denied")
                return original_open(path, mode, *options, **kwargs)

            with patch.object(Path, "open", open_file):
                return publish(root, folder, name, *args)
        return publish(root, folder, name, *args)

    def run():
        with (
            closing(open_profiles(path)) as db,
            patch.object(
                name_recovery, "reference_browser", lambda *_: fixture_page(browser, clock, visits)
            ),
            patch.object(name_recovery, "publish_response", publish_image),
        ):
            return name_recovery.recover_names(
                db, profile, None, tmp_path, batch=True, now=clock.now, sleep=clock.sleep
            )

    def add_post(post, middle):
        with closing(open_profiles(path)) as db, db:
            seed_name_holds(db, HOST, profile.identity(), POST + post, clock, middle, post=post)

    add_post("17", "name_unresolved")
    if fault == "blocked_folder":
        slot.parent.mkdir(parents=True)
        slot.write_bytes(b"existing user file")
    stopped = run()
    expected = {
        "staged_wrong_bytes": "staged_file_mismatch",
        "staged_read_denied": "file_read_denied",
    }.get(fault, "file_write_failed")
    assert stopped["status"] == expected, stopped
    assert stopped["saved_files"] == 1 and stopped["remaining_name_holds"] == 2
    assert stopped["storage_stop_image_order"] == 2 and stopped["storage_unattempted_images"] == 1
    assert "글 17" in summary_ko(stopped) and "이후 1장" in summary_ko(stopped)
    first = root / name_recovery.image_folder(profile, "17", 1) / "render-first.png"
    initial = first.read_bytes(), first.stat().st_mtime_ns
    clock.sleep(1)
    add_post("18", "body_saved")
    again = run()
    assert again["status"] == expected and again["saved_files"] == 0
    assert [post for post, _ in visits] == ["17", "17"]
    assert not (root / name_recovery.image_folder(profile, "17", 3)).exists()
    if fault == "blocked_folder":
        assert slot.read_bytes() == b"existing user file"
        slot.rename(tmp_path / "original-slot-file")
    blocked = False
    result = run()
    assert result["status"] == "recovery_batch_checked" and result["remaining_name_holds"] == 0
    resumed = [turn["post"] for turn in result["batch_posts"]]
    assert resumed == ["17", "18"]
    assert result["saved_files"] == 4 and sum(p.is_file() for p in root.rglob("*")) == 5
    assert (first.read_bytes(), first.stat().st_mtime_ns) == initial
    print(
        json.dumps(
            dict(write_failure=fault, resumed_posts=resumed, preserved=1, added=4, final_files=5)
        )
    )


if __name__ == "__main__":
    root = Path(sys.argv[1])
    if sys.argv[2] == "published_exit":
        interrupt_after_publication(root)
    else:
        interrupt_after_response(root, int(sys.argv[2]))
