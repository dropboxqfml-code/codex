"""Retry a partially collected post rediscovered in two dated search windows."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from test_configured_search import Clock
from test_date_alternating_positions import A, B
from test_date_position import LOOKUP
from test_date_position_days import next_window, row, url
from test_date_position_resume import PREFIX, PROFILE
from test_date_position_unlisted import NEWER, OLDER, head
from test_period_empty import gallery
from test_search_backlog import Panel
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor import recorded_save
from image_monitor.configured_search import _queued_candidates, open_profiles, summary_ko
from image_monitor.date_position import scan_date_position


@pytest.mark.parametrize("case", ["resume", "defer_again", "server_wait"])
def test_shared_partial_post(browser, tmp_path, monkeypatch, case):
    clock = Clock()
    path = tmp_path / "db"
    assets = fixture_assets("shared")
    images = ["https://images.example/part-1.png", "https://images.example/part-2.jpg"]
    payloads = dict(
        zip(images, [assets["/render-first.png"], assets["/render-photo.jpg"]], strict=True)
    )
    png = payloads[images[0]][1]
    original = recorded_save.displayed_responses
    bodies = []
    visits = []

    @contextmanager
    def responses(page):
        with original(page) as read:
            yield (
                lambda target: None if target == images[1] and fault == "missing" else read(target)
            )

    monkeypatch.setattr(recorded_save, "displayed_responses", responses)

    def serve(route):
        target = route.request.url
        if target == LOOKUP:
            route.fulfill(json={"result": "success", "data": position})
            return
        if target in images:
            if target == images[1] and fault == "server_wait":
                route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            else:
                name = target.rsplit("/", 1)[1]
                route.fulfill(
                    content_type=payloads[target][0],
                    body=payloads[target][1],
                    headers={"Content-Disposition": f'inline; filename="{name}"'},
                )
            return
        if target == PROFILE.url():
            html = head(NEWER + OLDER)
        elif target.startswith(PREFIX):
            post = int(target.removeprefix(PREFIX))
            bodies.append(post)
            photos = "".join(f'<img src="{src}">' for src in images) if post == 90 else ""
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.28 12:00:00">날짜</span>'
                f'<span class="title_subject">글</span></div><div class="write_div">{photos}</div>'
            )
        else:
            n = int(parse_qs(urlsplit(target).query)["page"][0])
            assert target == url(n, position)
            visits.append(n)
            rows = row(90, PROFILE.end)
            if position == A and n == 4:
                rows += "".join(row(p, PROFILE.end) for p in range(101, 113))
            nav = "".join(
                f'<a href="{url(i, position)}">{i}</a>' if i != n else f"<em>{n}</em>"
                for i in range(1, 8)
            )
            html = gallery(rows, nav + next_window(), empty=False)
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run(cursor, pages, issue=None):
        nonlocal position, fault
        position, fault = cursor, issue
        bodies.clear()
        visits.clear()
        with closing(open_profiles(path)) as db, browser.new_context() as ctx:
            ctx.route("**/*", serve)
            result = scan_date_position(
                db,
                PROFILE,
                ctx.new_page(),
                tmp_path,
                clock.now(),
                Panel(clock),
                continue_pages=True,
                now=clock.now,
            )
        assert visits == pages
        return result

    def candidate():
        with closing(open_profiles(path)) as db:
            return db.execute(
                "SELECT first_seen,attempts,retry_after_utc FROM search_candidates"
                " WHERE scope=? AND post='90' AND date_position_candidate=1",
                (PROFILE.identity(),),
            ).fetchone()

    position = fault = None
    first = run(A, [1, 2, 3], "missing")
    assert bodies == [90] and first["collection"]["response_deferred_posts"] == 1
    assert first["collection"]["image_save_counts"] == {
        "body_saved": 1,
        "body_response_unavailable": 1,
    }
    [saved] = tmp_path.rglob("part-1.png")
    before = saved.stat().st_mtime_ns
    initial = candidate()
    assert initial[1] == 1
    due = datetime.fromisoformat(initial[2])
    held = run(B, [1, 2, 3])
    assert held["status"] == "queue_deferred" and not bodies
    assert datetime.fromisoformat(held["collection"]["next_candidate_kst"]) == due
    assert candidate() == initial
    assert saved.read_bytes() == png and saved.stat().st_mtime_ns == before

    clock.sleep((due - clock.now()).total_seconds())
    issue = {"server_wait": "server_wait", "defer_again": "missing"}.get(case)
    result = run(A, [3, 4, 5], issue)
    assert result["new_candidates"] == 12
    assert bodies[0] == 90, bodies
    batch = result["collection"]
    retry = batch["post_results"][0]
    assert retry["selection_reason"] == "due_retry"
    assert saved.read_bytes() == png and saved.stat().st_mtime_ns == before
    if case == "server_wait":
        assert result["status"] == "server_wait" and bodies == [90]
        assert run(B, [])["status"] == "waiting" and not bodies
    else:
        assert bodies == [90, *range(101, 110)] and batch["pending_candidates"] == (
            4 if issue else 3
        )
    if issue:
        first_seen, attempts, next_due = candidate()
        assert (
            first_seen == initial[0]
            and attempts == 2
            and datetime.fromisoformat(next_due) > clock.now()
        )
        if case == "defer_again":
            assert batch["response_deferred_posts"] == 1
            assert retry["image_save_counts"] == {
                "already_saved": 1,
                "body_response_unavailable": 1,
            }
        clock.sleep((datetime.fromisoformat(next_due) - clock.now()).total_seconds())
        result = run(B, [3, 4, 5])
        assert bodies[0] == 90
        retry = result["collection"]["post_results"][0]

    assert retry["image_save_counts"] == {"already_saved": 1, "body_saved": 1}
    assert "이 글에서 기존 파일 1장 확인, 새 파일 1장 저장" in summary_ko(result)
    assert candidate() is None and saved.stat().st_mtime_ns == before
    files = {
        p.relative_to(saved.parents[1]).as_posix(): p.read_bytes()
        for p in saved.parents[1].rglob("*")
        if p.is_file()
    }
    assert files == {"image-1/part-1.png": png, "image-2/part-2.jpg": payloads[images[1]][1]}
    run(A, [5, 6, 7])
    assert 90 not in bodies
    with closing(open_profiles(path)) as db:
        assert db.execute(
            "SELECT image_count FROM inspected_posts WHERE scope=? AND post='90'",
            (PROFILE.identity(),),
        ).fetchone() == (2,)


@pytest.mark.parametrize("limit", [0, 1, 3, 10])
def test_oldest_due_retry_shares_the_date_batch(tmp_path, limit):
    at = Clock().now()
    past = (at - timedelta(hours=1)).isoformat()
    future = (at + timedelta(hours=1)).isoformat()
    older = (at - timedelta(hours=2)).isoformat()
    key = PROFILE.identity()
    with closing(open_profiles(tmp_path / "db")) as db, db:
        jobs = [(key, str(n), 0, "", 1, 0) for n in range(101, 113)]
        jobs += [
            (key, "20", 2, at.isoformat(), 1, 0),
            (key, "21", 2, past, 1, 0),
            (key, "22", 2, past, 1, 0),
            (key, "23", 2, future, 1, 0),
            (key, "24", 1, older, 0, 0),
            (key, "25", 1, older, 1, 1),
            ("other", "26", 1, older, 1, 0),
        ]
        db.executemany(
            "INSERT INTO search_candidates(scope,post,attempts,retry_after_utc,"
            "date_position_candidate,unavailable,first_seen,uncertain) VALUES(?,?,?,?,?,?,?,0)",
            [(*job, at.isoformat()) for job in jobs],
        )
        picks = _queued_candidates(db, key, at.isoformat(), limit, date_position_only=True)
        assert list(picks) == (["21", *map(str, range(101, 100 + limit))] if limit else [])
        if limit:
            assert picks["21"] == "due_retry"
        filtered = _queued_candidates(
            db, key, at.isoformat(), limit, date_position_only=True, page_posts=["20", "101", "23"]
        )
        assert list(filtered) == ["20", "101"][:limit]
        normal = _queued_candidates(db, key, at.isoformat(), limit)
        assert list(normal) == list(map(str, range(101, 101 + limit)))
