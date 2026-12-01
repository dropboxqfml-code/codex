"""Traverse observed fixed-period pages and reopen the saved boundary in Chrome."""

import json
from collections import Counter
from contextlib import closing
from datetime import timedelta
from itertools import pairwise

import pytest
from test_configured_search import Clock
from test_search_backlog import Panel
from test_search_list import open_test_browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.list_links import build_list_url
from image_monitor.period_scan import _next_page, scan_period


@pytest.mark.parametrize("case", ["interrupted", "changed"])
def test_period_search_pages(tmp_path, case):
    clock = Clock()
    profile = SearchProfile.parse(
        DEFAULTS
        | {
            "mode": "period",
            "start": "2026-11-27",
            "end": "2026-11-28",
            "search": "search_name",
        }
    )
    scope = profile.identity()

    def url(number, position=None):
        return build_list_url(
            profile.kind,
            profile.gallery,
            profile.keyword,
            number,
            position,
            search_type=profile.search,
        )

    pages = [url(1), url(2), url(3), url(1, "-300"), url(2, "-300")]
    rows = [["110", "109"], ["103", "102"], ["99", "101", "100"], ["100", "98"], ["96", "97"]]
    links = [
        [(pages[1], "2"), (pages[3], "다음 검색")],
        [(pages[2], "3")],
        [(pages[3], "다음 검색")],
        [(pages[4], "2")],
        [(url(1, "-400"), "1"), (url(3, "-300").replace("id=comic_new6", "id=other"), "3")],
    ]
    in_range = "2026.11.28 23:59:59"
    before = "2026.11.26 23:59:59"
    after = "2026.11.29 00:00:00"
    list_dates = {
        "110": after,
        "109": after,
        "99": before,
        "96": before,
        "101": "11:12",
        "100": "2026.11.27 00:00:00",
    }
    documents = []
    requests = []
    visits = []
    png = fixture_assets("period scan")["/render-first.png"][1]
    prefix = "https://gall.dcinside.com/board/view/?id=comic_new6&no="
    picture = "https://images.example/period.png"

    def serve(route):
        target = route.request.url
        if target in pages:
            index = pages.index(target)
            documents.append(index + 1)
            requests.append(clock.now())
            content = "".join(
                f'<tr class="ub-content"><td class="gall_num">{n}</td>'
                f'<td class="gall_tit"><a href="{prefix}{n}">사진</a></td><td class="gall_writer">'
                f'닉</td><td class="gall_date" title="{list_dates.get(n, in_range)}">12시</td></tr>'
                for n in rows[index]
            )
            nav = "".join(f'<a href="{href}">{label}</a>' for href, label in links[index])
            html = (
                f'<table class="gall_list">{content}</table>'
                f'<div class="bottom_paging_box">{nav}</div>'
            )
        elif target.startswith(prefix):
            n = target.removeprefix(prefix)
            visits.append(n)
            requests.append(clock.now())
            stamp = after if n == "101" else list_dates.get(n, in_range)
            html = (
                f'<div class="gallview_head"><span class="gall_date" title="{stamp}">12:00</span>'
                '<span class="gall_writer" data-nick="닉"></span><span class="title_subject">'
                f'사진</span></div><div class="write_div"><img src="{picture}"></div>'
            )
        elif target == picture:
            route.fulfill(
                content_type="image/png",
                body=png,
                headers={"Content-Disposition": 'inline; filename="period.PNG"'},
            )
            return
        else:
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    path = tmp_path / "search.sqlite"

    def run(phase, *, stop=False):
        panel = Panel(clock)
        if stop:
            panel.stopped = lambda: len(documents) == 2
        with closing(open_profiles(path)) as db, open_test_browser() as browser:
            ctx = browser.new_context()
            ctx.route("**/*", serve)
            result = scan_period(
                db, profile, ctx.new_page(), tmp_path, clock.now(), panel, now=clock.now
            )
            assert summary_ko(result)
            print(
                json.dumps(
                    {
                        "phase": phase,
                        "case": case,
                        **{
                            k: result[k]
                            for k in (
                                "version",
                                "status",
                                "visited_pages",
                                "saved_files",
                                "pending_candidates",
                                "new_candidates",
                            )
                        },
                        "resumed": result.get("resumed", False),
                    }
                )
            )
            return result

    first = run("first", stop=case == "interrupted")
    if case == "interrupted":
        assert first["status"] == "cancelled" and documents == [1, 2]
        assert first["new_candidates"] == first["pending_candidates"] == 2 and not visits
        # Reopen a checkpoint written by alpha.104, which did not record outgoing
        # links for nonempty pages. Its saved rows and queued posts remain usable.
        with closing(open_profiles(path)) as db, db:
            db.execute(
                "UPDATE period_scan_progress SET boundary=? WHERE scope=?",
                (json.dumps({"scoped_boundary": sorted(rows[1])}), scope),
            )
        second = run("resume")
        assert second["resumed"] and documents[2:] == [2, 3, 4]
        assert second["status"] == "period_page_limit" and second["saved_files"] == 4
        assert second["pending_candidates"] == 0
    else:
        assert first["status"] == "period_page_limit" and documents == [1, 2, 3]
        assert first["saved_files"] == 3 and first["pending_candidates"] == 0
        rows[2] = ["101", "100", "94"]
        mismatch = run("changed_boundary")
        assert mismatch["status"] == "period_restart" and documents[3:] == [3]
        assert mismatch["pending_candidates"] == mismatch["new_candidates"] == 1
        with closing(open_profiles(path)) as db:
            assert (
                db.execute(
                    "SELECT page FROM period_scan_progress WHERE scope=?", (scope,)
                ).fetchone()
                is None
            )
        again = run("from_first")
        assert again["status"] == "period_page_limit" and documents[-3:] == [1, 2, 3]
        assert again["saved_files"] == 1 and again["new_candidates"] == 0

    previous = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("period.PNG")}
    assert previous
    final = run("last_link")
    assert final["status"] == "period_unconfirmed" and final["resumed"]
    assert documents[-final["list_pages"] :] == ([4, 5] if case == "interrupted" else [3, 4, 5])
    assert final["saved_files"] == final["new_candidates"] == (1 if case == "interrupted" else 2)
    assert final["pending_candidates"] == final["remaining_gaps"] == 0
    assert final["last_page_evidence"]["rows"] == 2
    assert final["last_page_evidence"]["before_start"] == 1
    assert "부분 확인" in summary_ko(final)
    kept = {"103", "102", "100", "98", "97"}
    if case == "changed":
        kept.add("94")
    assert Counter(visits) == Counter([*kept, "101"])
    assert all(b - a >= timedelta(seconds=60) for a, b in pairwise(requests))
    with closing(open_profiles(path)) as db:
        decisions = dict(
            db.execute("SELECT post,decision FROM inspected_posts WHERE scope=?", (scope,))
        )
        assert decisions == {n: "in_range" for n in kept} | {"101": "outside"}
    root = tmp_path / "saved-images"
    files = [p for p in root.rglob("*") if p.is_file()]
    assert {p.relative_to(root).as_posix() for p in files} == {
        f"normal-comic_new6/post-{n}/image-1/period.PNG" for n in kept
    }
    assert all(p.read_bytes() == png for p in files)
    preserved = all(p.stat().st_mtime_ns == mtime for p, mtime in previous.items())
    assert preserved
    print(
        json.dumps(
            {
                "version": final["version"],
                "case": case,
                "files": len(files),
                "pending": final["pending_candidates"],
                "previous_files_preserved": preserved,
                "coverage_status": final["status"],
            }
        )
    )


@pytest.mark.parametrize("case", ["backward", "unlabelled", "jump", "rejected"])
def test_no_unverified_window_jump(case):
    link = {"page": 1, "search_pos": "-20", "label_kind": "next_search"}
    listing = {
        "page": 2,
        "search_pos": "-10",
        "pagination_candidates": [link],
        "counts": {"pagination_excluded": {}},
    }
    previous = [None]
    if case == "backward":
        previous.append("-20")
    elif case == "unlabelled":
        del link["label_kind"]
    elif case == "jump":
        listing["pagination_candidates"].append({"page": 4, "search_pos": "-10"})
    else:
        listing["counts"]["pagination_excluded"]["invalid_url"] = 1
    assert _next_page(listing, previous) is None


@pytest.mark.parametrize("case", ["server_wait", "changed_link"])
def test_empty_window_resume_after_server_wait(tmp_path, case):
    clock = Clock()
    profile = SearchProfile.parse(
        DEFAULTS | {"mode": "period", "start": "2026-11-27", "end": "2026-11-28"}
    )
    first = profile.url()
    second = first + "&search_pos=-20"
    calls = []
    next_url = second

    def serve(route):
        target = route.request.url
        calls.append(target)
        if target == second and calls.count(second) == 1:
            route.fulfill(status=429, headers={"Retry-After": "600"}, body="wait")
            return
        assert target in {first, second}
        nav = f'<a href="{next_url}">다음 검색</a>' if target == first else ""
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=(
                '<table class="gall_list"><tr><td class="no_result">빈 목록</td></tr></table>'
                f'<div class="bottom_paging_box">{nav}</div>'
            ),
        )

    with open_test_browser() as browser:

        def run():
            with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as ctx:
                ctx.route("**/*", serve)
                return scan_period(
                    db, profile, ctx.new_page(), tmp_path, clock.now(), Panel(clock), now=clock.now
                )

        blocked = run()
        assert blocked["status"] == "server_wait" and blocked["list_pages"] == 1
        assert run()["status"] == "waiting" and calls == [first, second]
        assert "다음 요청 가능 시각" in summary_ko(blocked)
        clock.sleep(600)
        if case == "changed_link":
            next_url = first + "&search_pos=-40"
        resumed = run()
        if case == "changed_link":
            assert resumed["status"] == "period_restart" and calls == [first, second, first]
        else:
            assert resumed["resumed"] and resumed["status"] == "period_unconfirmed"
            assert calls == [first, second, first, second]
        assert resumed["pending_candidates"] == resumed["saved_files"] == 0


@pytest.mark.parametrize(
    "case", ["gallery", "invalid_link", "wrong_page", "two_pagers", "hidden_link"]
)
def test_period_gallery_pager(tmp_path, case):
    clock = Clock()
    profile = SearchProfile.parse(
        DEFAULTS | {"mode": "period", "start": "2026-11-27", "end": "2026-11-28"}
    )
    first = profile.url()
    second = first + "&search_pos=-20"
    unrelated = build_list_url(profile.kind, profile.gallery, profile.keyword, 2)
    requests = []

    def serve(route):
        target = route.request.url
        requests.append(target)
        assert target in {first, second}
        link = f'<a class="search_next" href="{second}">다음 검색</a>' if target == first else ""
        current = 9 if case == "wrong_page" else 1
        if case == "invalid_link":
            link += '<a href="javascript:void(0)">2</a>'
        if case == "hidden_link":
            link += f'<a hidden href="{unrelated}">2</a>'
        pager = (
            '<div class="bottom_paging_wrap re">'
            f'<div class="bottom_paging_box"><em>{current}</em>{link}</div></div>'
        )
        if case == "two_pagers":
            pager += pager
        n = 99 if target == first else 97
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=(
                '<article><div class="gall_listwrap list"><table class="gall_list">'
                f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
                f'<a href="/board/view/?id=comic_new6&no={n}">글</a></td>'
                '<td class="gall_writer">닉</td><td class="gall_date" '
                'title="2026.11.26 23:59:59">어제</td></tr></table></div>'
                f'{pager}<section id="kakao_search"><div class="gall_listwrap list">'
                '<table class="gall_list"><tr><td>다른 결과</td></tr></table></div>'
                '<div class="bottom_paging_wrap"><div class="bottom_paging_box">'
                f'<a href="{unrelated}">2</a><a href="javascript:void(0)">3</a>'
                "</div></div></section></article>"
            ),
        )

    with closing(open_profiles(tmp_path / "db")) as db, open_test_browser() as browser:
        scope = profile.identity()
        with db:
            if case == "gallery":
                db.execute(
                    "INSERT INTO period_scan_progress VALUES(?,?,?,?,?)",
                    (scope, 2, None, '["99"]', "[]"),
                )
            db.execute(
                "INSERT INTO search_unresolved_windows VALUES(?,?,?,?,?)",
                (scope, clock.now().isoformat(), '["101"]', '["100"]', "no_overlap"),
            )
            db.execute(
                "INSERT INTO search_candidates(scope,post,first_seen,uncertain,retry_after_utc) "
                "VALUES(?,?,?,?,?)",
                (
                    scope,
                    "100",
                    clock.now().isoformat(),
                    1,
                    (clock.now() + timedelta(hours=1)).isoformat(),
                ),
            )
        ctx = browser.new_context()
        ctx.route("**/*", serve)
        result = scan_period(
            db, profile, ctx.new_page(), tmp_path, clock.now(), Panel(clock), now=clock.now
        )
    assert requests == ([first, second] if case == "gallery" else [first])
    assert result["status"] == "period_unconfirmed"
    assert result.get("restarted_legacy_checkpoint", False) == (case == "gallery")
    assert result["remaining_gaps"] == result["pending_candidates"] == 1
    assert result["collection"]["status"] == "queue_deferred"
    assert result["detail_pages"] == result["saved_files"] == 0
    evidence = result["last_page_evidence"]
    assert evidence["rows"] == evidence["before_start"] == 1
    recognized = case in {"gallery", "invalid_link"}
    assert evidence["navigation"] == {
        "source": "gallery" if recognized else "unverified",
        "other_links": 2 if recognized else None,
    }
    assert evidence["rejected_links"] == int(case == "invalid_link")
    summary = summary_ko(result)
    assert "시작일 이전 1건" in summary and "미확인 구간 1개" in summary
    if case == "invalid_link":
        assert "목적지를 확인할 수 없는" in summary
    elif not recognized:
        assert "페이지 표시를 확인할 수 없습니다" in summary
    print(
        json.dumps(
            {
                "case": case,
                "visited_pages": result["visited_pages"],
                "last_page_evidence": evidence,
                "status": result["status"],
                "pending": result["pending_candidates"],
                "open_gaps": result["remaining_gaps"],
            }
        )
    )
