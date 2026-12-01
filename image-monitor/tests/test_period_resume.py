"""Resume discovered posts for a closed KST period through the settings actions."""

import json
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from test_configured_search import Clock
from test_search_backlog import Panel
from test_search_list import open_test_browser
from test_windows_post_pipeline import fixture_assets

from image_monitor import PUBLIC_VERSION
from image_monitor.configured_search import (
    DEFAULTS,
    SearchProfile,
    collect_backlog,
    last_settings,
    open_profiles,
    summary_ko,
)
from image_monitor.search_monitor import monitor


@pytest.mark.parametrize("action", ["monitor", "backlog"])
def test_resume_period_boundary(tmp_path, action):
    clock = Clock()
    started = clock.now()
    path = tmp_path / "search.sqlite"
    profile = SearchProfile.parse(
        DEFAULTS
        | {"gallery": "fixture", "mode": "period", "start": "2026-11-27", "end": "2026-11-28"}
    )
    dates = {
        "105": "2026.11.28 23:59:59",
        "104": "2026.11.29 00:00:00",
        "103": "2026.11.28 12:00:00",
        "102": "2026.11.27 00:00:00",
        "101": "2026.11.26 23:59:59",
    }
    visits = []
    lists = []
    date_attempts = []
    prefix = "https://gall.dcinside.com/board/view/?id=fixture&no="
    picture = "https://images.example/boundary.png"
    png = fixture_assets("period")["/render-first.png"][1]

    def serve(route):
        url = route.request.url
        if url == profile.url():
            # On restart only the completed post is still visible on the first page.
            posts = ["105"] if lists else dates
            lists.append(url)
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{post}</td><td class="gall_tit">'
                f'<a href="{prefix}{post}">사진</a></td><td class="gall_writer">닉</td>'
                f'<td class="gall_date" title="{dates["103"]}">12:00</td></tr>'
                for post in posts
            )
            body = f'<table class="gall_list">{rows}</table>'
        elif url.startswith(prefix):
            post = url.removeprefix(prefix)
            visits.append(post)
            if post == "103":
                date_attempts.append(clock.now())
            stamp = "12:00" if post == "103" and len(date_attempts) == 1 else dates[post]
            body = (
                f'<div class="gallview_head"><span class="gall_date" title="{stamp}"></span>'
                '<span class="gall_writer" data-nick="닉"></span><span class="title_subject">사진'
                f'</span></div><div class="write_div"><img src="{picture}"></div>'
            )
        elif url == picture:
            route.fulfill(
                content_type="image/png",
                body=png,
                headers={"Content-Disposition": 'inline; filename="period.PNG"'},
            )
            return
        else:
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=body)

    def run(phase):
        with closing(open_profiles(path)) as db, open_test_browser() as browser:
            ctx = browser.new_context()
            ctx.route("**/*", serve)
            page = ctx.new_page()
            panel = Panel(clock)
            if phase == "stop":
                panel.stopped = lambda: bool(visits)
            selected = profile if phase == "stop" else SearchProfile.parse(last_settings(db))
            assert selected == profile
            if phase == "stop" or (action == "monitor" and phase in {"resume", "retry"}):
                result = monitor(
                    db, selected, page, tmp_path, clock.now(), panel, now=clock.now, cycle_limit=2
                )
            else:
                result = collect_backlog(db, selected, page, tmp_path, panel, now=clock.now)
            assert db.execute(
                "SELECT started FROM search_profiles WHERE scope=?", (profile.identity(),)
            ).fetchone() == (started.isoformat(),)
            print(
                json.dumps(
                    {
                        "phase": phase,
                        "action": action,
                        "version": PUBLIC_VERSION,
                        "status": result["status"],
                        "saved_files": result["saved_files"],
                        "pending": result["pending_candidates"],
                        "date_deferred_posts": result.get("date_deferred_posts", 0),
                        "visits": visits,
                    }
                )
            )
            return result

    first = run("stop")
    assert first["status"] == "cancelled" and visits == ["105"]
    assert first["saved_files"] == 1 and first["pending_candidates"] == 4
    (original,) = tmp_path.rglob("period.PNG")
    assert original.read_bytes() == png
    modified = original.stat().st_mtime_ns

    resumed = run("resume")
    assert resumed["status"] == ("monitor_completed" if action == "monitor" else "page_checked")
    assert resumed["saved_files"] == resumed["pending_candidates"] == 1
    assert resumed["date_deferred_posts"] == 1 and "작성 시각" in summary_ko(resumed)
    assert not (tmp_path / "saved-images/normal-fixture/post-103").exists()
    assert Counter(visits) == Counter(dates.keys())
    early = run("early")
    assert early["status"] == "queue_deferred" and early["detail_pages"] == 0
    deadline = datetime.fromisoformat(early["next_candidate_kst"])
    assert deadline == date_attempts[0] + timedelta(hours=1)
    assert deadline > clock.now()
    clock.sleep((deadline - clock.now()).total_seconds())
    retried = run("retry")
    assert retried["saved_files"] == 1 and retried["pending_candidates"] == 0
    empty = run("empty")
    assert empty["status"] == "queue_empty"
    assert len(lists) == (5 if action == "monitor" else 1)
    assert Counter(visits) == Counter([*dates, "103"])
    with closing(open_profiles(path)) as db:
        decisions = dict(db.execute("SELECT post,decision FROM inspected_posts"))
        assert decisions == {
            "105": "in_range",
            "104": "outside",
            "103": "in_range",
            "102": "in_range",
            "101": "outside",
        }
    files = sorted((tmp_path / "saved-images").rglob("*"))
    assert {p.relative_to(tmp_path / "saved-images").as_posix() for p in files if p.is_file()} == {
        f"normal-fixture/post-{p}/image-1/period.PNG" for p in ("105", "103", "102")
    }
    assert all(p.read_bytes() == png for p in files if p.is_file())
    assert original.stat().st_mtime_ns == modified
    print(
        json.dumps(
            {
                "version": PUBLIC_VERSION,
                "action": action,
                "decisions": decisions,
                "pending": empty["pending_candidates"],
                "saved_files": sum(p.is_file() for p in files),
                "first_file_preserved": original.stat().st_mtime_ns == modified,
            }
        )
    )
