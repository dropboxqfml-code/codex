"""Interrupt a collector immediately after committing a document's HTTP cooldown."""

import json
import os
import subprocess
import sys
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from test_configured_search import Clock
from test_name_recovery import seed_name_holds
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor import configured_search, name_recovery
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles
from image_monitor.native_ui import WindowsUI

HOST = "https://gall.dcinside.com"
POST = HOST + "/board/view/?id=comic_new6&no="
EXIT_AFTER_COMMIT = 86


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
def test_document_wait_survives_process_exit(browser, tmp_path, monkeypatch, status, delay):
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

    assets = fixture_assets("Document cooldown")
    visits = []
    ui = MagicMock(spec=WindowsUI)
    ui.read_image_name.side_effect = ["first.png", "animation.gif"] * 2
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
        page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
        monkeypatch.setattr(
            name_recovery, "reference_browser", lambda *_: nullcontext((page, lambda: ui))
        )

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


if __name__ == "__main__":
    interrupt_after_response(Path(sys.argv[1]), int(sys.argv[2]))
