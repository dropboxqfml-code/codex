"""Fixed-period collection across empty DCInside gallery search windows."""

import json
from contextlib import closing

import pytest
from test_configured_search import Clock
from test_search_backlog import Panel
from test_search_list import open_test_browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.period_scan import scan_period

PROFILE = SearchProfile.parse(
    DEFAULTS | {"mode": "period", "start": "2026-11-27", "end": "2026-11-28"}
)
FIRST = PROFILE.url()
SECOND = FIRST + "&search_pos=-30000"
LAST = FIRST + "&search_pos=-20000"
POST = "https://gall.dcinside.com/board/view/?id=comic_new6&no=81"
PICTURE = "https://images.example/empty-follow.png"
SURVEY = (
    '<tr class="ub-content empty_list"><td class="gall_num">설문</td>'
    '<td class="gall_tit"><a href="javascript:;">설문</a></td>'
    '<td class="gall_writer">운영자</td><td class="gall_date">어제</td></tr>'
)
ORDINARY = (
    '<tr class="ub-content empty_list"><td class="gall_num">81</td>'
    f'<td class="gall_tit"><a href="{POST}">사진</a></td><td class="gall_writer">닉</td>'
    '<td class="gall_date" title="2026.11.27 00:00:00">어제</td></tr>'
)


def next_search(url):
    return f'<a class="search_next" href="{url}">다음 검색</a>'


def gallery(rows, pager, *, empty=True):
    css = "gall_list empty" if empty else "gall_list"
    return (
        f'<article><div class="gall_listwrap list"><table class="{css}">'
        f'<thead><tr><th>글</th></tr></thead><tbody class="listwrap2">{rows}</tbody></table></div>'
        f'<div class="bottom_paging_wrap re"><div class="bottom_paging_box">{pager}</div></div>'
        '<section><div class="gall_listwrap list"><table class="gall_list empty">'
        '<tr><td>별도 검색</td></tr></table></div><div class="bottom_paging_box">'
        f"{next_search(FIRST + '&search_pos=-900')}</div></section></article>"
    )


@pytest.mark.parametrize("case", ["resume", "changed_link", "new_post"])
def test_empty_search_resume(tmp_path, case):
    clock = Clock()
    requests = []
    cursor = SECOND
    first_rows = SURVEY
    png = fixture_assets("after empty window")["/render-first.png"][1]

    def serve(route):
        url = route.request.url
        requests.append(url)
        if url == FIRST:
            empty = first_rows == SURVEY
            marker = "" if empty else "<em>1</em>"
            html = gallery(first_rows, marker + next_search(cursor), empty=empty)
        elif url == cursor:
            back = f'<a class="search_prev" href="{FIRST}">이전 검색</a>'
            html = gallery("", back + next_search(LAST))
        elif url == LAST:
            html = gallery(ORDINARY, "<em>1</em>", empty=False)
        elif url == POST:
            html = (
                '<div class="gallview_head"><span class="gall_date" title="2026.11.27 00:00:00">'
                '어제</span><span class="gall_writer" data-nick="닉"></span>'
                '<span class="title_subject">사진</span></div>'
                f'<div class="write_div"><img src="{PICTURE}"></div>'
            )
        elif url == PICTURE:
            route.fulfill(
                body=png,
                content_type="image/png",
                headers={"Content-Disposition": "inline; filename=after.PNG"},
            )
            return
        else:
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run(*, stop=False):
        panel = Panel(clock)
        if stop:
            panel.stopped = lambda: bool(requests)
        with closing(open_profiles(tmp_path / "db")) as db, open_test_browser() as browser:
            ctx = browser.new_context()
            ctx.route("**/*", serve)
            return scan_period(
                db, PROFILE, ctx.new_page(), tmp_path, clock.now(), panel, now=clock.now
            )

    stopped = run(stop=True)
    assert stopped["status"] == "cancelled" and requests == [FIRST]
    assert stopped["empty_pages"] == 1 and stopped["pending_candidates"] == 0
    if case != "resume":
        if case == "changed_link":
            cursor = FIRST + "&search_pos=-31000"
        else:
            first_rows = ORDINARY
        restart = run()
        assert restart["status"] == "period_restart" and requests == [FIRST, FIRST]
        assert restart["pending_candidates"] == int(case == "new_post")
    start = len(requests)
    final = run()
    assert final.get("resumed", False) == (case == "resume")
    assert requests[start:] == [FIRST, cursor, LAST, POST, PICTURE]
    empty_pages = 1 if case == "new_post" else 2
    assert final["list_pages"] == 3 and final["empty_pages"] == empty_pages
    assert final["new_candidates"] == int(case != "new_post")
    assert final["saved_files"] == final["detail_pages"] == 1
    assert final["pending_candidates"] == 0 and final["status"] == "period_unconfirmed"
    assert f"일반 글이 없는 검색 목록 {empty_pages}쪽" in summary_ko(final)
    saved = list(tmp_path.rglob("after.PNG"))
    assert len(saved) == 1 and saved[0].read_bytes() == png
    print(
        json.dumps(
            {
                "case": case,
                "empty_pages": final["empty_pages"],
                "visited_pages": final["visited_pages"],
                "saved": final["saved_files"],
                "pending": final["pending_candidates"],
                "resumed": final.get("resumed", False),
                "status": final["status"],
            }
        )
    )


HOLD_CASES = [
    ("ordinary_row", ORDINARY, next_search(SECOND), True, "list_requires_review"),
    (
        "unexpected_row",
        SURVEY + "<tr><td>?</td></tr>",
        next_search(SECOND),
        True,
        "list_requires_review",
    ),
    ("missing_marker", SURVEY, next_search(SECOND), False, "period_unconfirmed"),
    ("other_widget_only", SURVEY, "", True, "period_unconfirmed"),
    (
        "unknown_control",
        SURVEY,
        "<strong>2</strong>" + next_search(SECOND),
        True,
        "period_unconfirmed",
    ),
    ("wrong_page", SURVEY, next_search(SECOND) + "<em>2</em>", True, "period_unconfirmed"),
    (
        "numbered_url",
        SURVEY,
        next_search(FIRST.replace("page=1", "page=2")),
        True,
        "period_unconfirmed",
    ),
    (
        "foreign_url",
        SURVEY,
        next_search(SECOND.replace("id=comic_new6", "id=other")),
        True,
        "period_unconfirmed",
    ),
    ("duplicate_next", SURVEY, next_search(SECOND) * 2, True, "period_unconfirmed"),
    (
        "previous_only",
        SURVEY,
        f'<a class="search_prev" href="{SECOND}">이전 검색</a>',
        True,
        "period_unconfirmed",
    ),
]


@pytest.mark.parametrize(
    ("case", "rows", "pager", "empty", "status"), HOLD_CASES, ids=[row[0] for row in HOLD_CASES]
)
def test_empty_search_holds(tmp_path, case, rows, pager, empty, status):
    clock = Clock()
    requests = []

    def serve(route):
        requests.append(route.request.url)
        route.fulfill(
            content_type="text/html; charset=utf-8", body=gallery(rows, pager, empty=empty)
        )

    with closing(open_profiles(tmp_path / "db")) as db, open_test_browser() as browser:
        ctx = browser.new_context()
        ctx.route("**/*", serve)
        result = scan_period(
            db, PROFILE, ctx.new_page(), tmp_path, clock.now(), Panel(clock), now=clock.now
        )
        assert not db.execute("SELECT 1 FROM period_scan_progress").fetchone()
    assert requests == [FIRST] and result["status"] == status
    assert result["new_candidates"] == result["saved_files"] == result["pending_candidates"] == 0
    print(json.dumps({"case": case, "list_pages": result["list_pages"], "status": status}))
