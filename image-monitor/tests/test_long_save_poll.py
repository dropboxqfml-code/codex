"""Recheck the head across multiple request intervals within a single post."""

import json
import os
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from test_configured_search import Clock
from test_search_backlog import Panel
from test_search_list import browser as browser
from test_search_list import open_test_browser
from test_since_history import HEAD, POST, PROFILE, listing
from test_windows_post_pipeline import fixture_assets

from image_monitor import configured_search, recorded_save
from image_monitor.configured_search import open_profiles, preview
from image_monitor.search_monitor import monitor


def long_save_site(clock, monkeypatch, second_status):
    png = fixture_assets("long save")["/render-first.png"][1]
    origin = "https://images.example/"
    reads = []
    published = []
    publish = recorded_save._publish_collected_file

    def timed_publish(*args):
        answer = publish(*args)
        if answer[0] == "body_saved":
            published.append(args[2])
            if len(published) <= 3:
                clock.sleep([65, 15, 50][len(published) - 1])
        return answer

    def serve(route):
        url = route.request.url
        if url == HEAD:
            if len(route.request.frame.page.context.pages) > 1:
                reads.append((len(published), clock.now()))
                if len(reads) == 2 and second_status in {429, 503}:
                    route.fulfill(status=second_status, headers={"Retry-After": "600"}, body="wait")
                    return
            ids = ["100", "101", "102"][: 1 + len(reads)]
            html = listing(reversed(ids), "")
        elif url.startswith(POST):
            photos = (
                "".join(f'<img src="{origin}{i}.png">' for i in range(4))
                if url == POST + "100"
                else ""
            )
            html = f"""<div class="gallview_head"><span class="gall_writer" data-nick="fx"></span>
            <span class="gall_date" title="2026.11.29 09:00:00"></span>
            <span class="title_subject">사진</span></div><div class="write_div">{photos}</div>"""
        elif url.startswith(origin):
            route.fulfill(
                content_type="image/png",
                body=png,
                headers={"Content-Disposition": f'inline; filename="{url.removeprefix(origin)}"'},
            )
            return
        else:
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    monkeypatch.setattr(recorded_save, "_publish_collected_file", timed_publish)
    return serve, reads


@pytest.mark.parametrize("second_status", [200, 429])
def test_long_save_polls_again(browser, tmp_path, monkeypatch, second_status):
    clock = Clock()
    start = clock.now()
    serve, reads = long_save_site(clock, monkeypatch, second_status)
    db_path = tmp_path / "db"
    with closing(open_profiles(db_path)) as db, browser.new_context() as ctx:
        ctx.route("**/*", serve)
        report = monitor(
            db, PROFILE, ctx.new_page(), tmp_path, start, Panel(clock), now=clock.now, cycle_limit=1
        )
    assert [n for n, _ in reads] == [1, 3]
    assert reads[1][1] - reads[0][1] >= timedelta(seconds=60)
    assert (
        report["during_save_new_candidates"]
        == report["discoveries_between_saved_files"]
        == (2 if second_status == 200 else 1)
    )
    last = report["last_during_save_list"]
    assert last["saved_before_check"] == 3 and last["saved_after_check"] == int(
        second_status == 200
    )
    assert report["status"] == ("monitor_completed" if second_status == 200 else "server_wait")
    assert report["saved_files"] == (4 if second_status == 200 else 3)
    if second_status == 429:
        due = datetime.fromisoformat(report["next_request_kst"])
        assert due >= reads[1][1] + timedelta(seconds=600)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.rglob("*.png")}
        assert len(before) == 3
        clock.sleep((due - clock.now()).total_seconds() + 1)
        with closing(open_profiles(db_path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            result = preview(
                db,
                PROFILE,
                ctx.new_page(),
                accepted_at=start,
                now=clock.now,
                sleep=clock.sleep,
                collect_root=tmp_path,
                batch=True,
                prefer_fresh=True,
                reserve_retry_turn=True,
            )
        assert result["post_results"][0]["image_save_counts"] == {
            "already_saved": 3,
            "body_saved": 1,
        }
        assert all(
            (p.read_bytes(), p.stat().st_mtime_ns) == fingerprint
            for p, fingerprint in before.items()
        )
    assert len(list(tmp_path.rglob("*.png"))) == 4
    print(
        json.dumps(
            dict(
                long_save_http=second_status,
                saved_before_checks=[n for n, _ in reads],
                discoveries=report["discoveries_between_saved_files"],
                final_files=4,
            )
        )
    )


def exit_after_list_wait(root, status):
    clock = Clock()
    respond = configured_search._response_ok

    def respond_then_exit(db, result, http_status, *args, **kwargs):
        ok = respond(db, result, http_status, *args, **kwargs)
        if result["stage"] == "save_list" and http_status == status:
            assert not ok and result["status"] == "server_wait"
            assert [n for n, _ in reads] == [1, 3]
            assert datetime.fromisoformat(result["next_request_kst"]) == reads[-1][1] + timedelta(
                seconds=600
            )
            os._exit(86)
        return ok

    with (
        pytest.MonkeyPatch.context() as patches,
        open_test_browser() as browser,
        browser.new_context() as ctx,
        closing(open_profiles(root / "db")) as db,
        patch.object(configured_search, "_response_ok", respond_then_exit),
    ):
        serve, reads = long_save_site(clock, patches, status)
        ctx.route("**/*", serve)
        monitor(
            db,
            PROFILE,
            ctx.new_page(),
            root,
            clock.now(),
            Panel(clock),
            now=clock.now,
            cycle_limit=1,
        )


@pytest.mark.parametrize("status", [429, 503])
def test_save_list_wait_survives_exit(browser, tmp_path, monkeypatch, status):
    child = subprocess.run([sys.executable, __file__, str(tmp_path), str(status)], timeout=90)
    assert child.returncode == 86
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.rglob("*.png")}
    assert len(before) == 3
    clock = Clock()
    start = clock.now()
    serve, _ = long_save_site(clock, monkeypatch, 200)
    with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as ctx:
        deadline = db.execute("SELECT value FROM preferences WHERE key='next_request'").fetchone()[
            0
        ]
        retry = db.execute(
            "SELECT retry_after_utc FROM search_candidates WHERE scope=? AND post='100'",
            (PROFILE.identity(),),
        ).fetchone()[0]
        assert retry and datetime.fromisoformat(retry) == datetime.fromisoformat(deadline)
        ctx.route("**/*", serve)
        page = ctx.new_page()

        def resume():
            return preview(
                db,
                PROFILE,
                page,
                accepted_at=start,
                now=clock.now,
                sleep=clock.sleep,
                collect_root=tmp_path,
                batch=True,
                prefer_fresh=True,
                reserve_retry_turn=True,
            )

        clock.sleep((datetime.fromisoformat(deadline) - clock.now()).total_seconds() - 120)
        assert resume()["status"] == "waiting" and page.url == "about:blank"
        clock.sleep(120)
        result = resume()
    first = result["post_results"][0]
    assert first["selection_reason"] == "due_retry" and first["image_save_counts"] == {
        "already_saved": 3,
        "body_saved": 1,
    }
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == value for p, value in before.items())
    assert len(list(tmp_path.rglob("*.png"))) == 4
    print(json.dumps(dict(exit_after_save_list=status, preserved=3, added=1, final_files=4)))


if __name__ == "__main__":
    exit_after_list_wait(Path(sys.argv[1]), int(sys.argv[2]))
