"""Compare a site-selected date page with the same gallery's latest single page."""

import json
from contextlib import closing
from datetime import timedelta
from urllib.parse import parse_qs

import pytest
from test_configured_search import Clock
from test_date_position import IMAGE, LOOKUP, date_form
from test_date_position_days import row, url
from test_date_position_resume import PREFIX, PROFILE
from test_date_position_single import LANDING, MARKER, run
from test_period_empty import SURVEY, gallery
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor.configured_search import open_profiles, summary_ko

LATER = row(105, "2026-11-29").replace("12:00:00", "00:00:00")
END = row(104, PROFILE.end).replace("12:00:00", "23:59:59")
START = row(103, PROFILE.start).replace("12:00:00", "00:00:00")
OLDER = row(102, "2026-11-26")


@pytest.mark.parametrize("initially_missing", [False, True], ids=["walk", "restored_row"])
def test_subset_walk_reopens_on_previous_date(browser, tmp_path, initially_missing):
    clock = Clock()
    png = fixture_assets("date subset")["/render-first.png"][1]
    dates, bodies = [], []
    current = date_form(
        PROFILE, "G", gallery(END + LATER + SURVEY + OLDER + START, MARKER, empty=False)
    )

    def serve(route):
        target = route.request.url
        if target == LOOKUP:
            dates.append(parse_qs(route.request.post_data)["date"][0])
            route.fulfill(json={"result": "success", "data": "-455"})
            return
        if target == IMAGE:
            route.fulfill(
                content_type="image/png",
                body=png,
                headers={"Content-Disposition": "inline; filename=subset.PNG"},
            )
            return
        if target == PROFILE.url():
            html = current
        elif target == LANDING:
            include_end = dates[-1] == PROFILE.end and not (initially_missing and len(dates) == 1)
            rows = START + OLDER + (END if include_end else "")
            html = gallery(rows.replace("2026.11.", "2026-11-"), MARKER, empty=False)
        else:
            assert target in {PREFIX + "103", PREFIX + "104"}
            bodies.append(target)
            day = PROFILE.start if target.endswith("103") else PROFILE.end
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                f'<span class="gall_date" title="{day} 12:00:00">날짜</span>'
                '<span class="title_subject">사진</span></div>'
                f'<div class="write_div"><img src="{IMAGE}"></div>'
            )
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    if initially_missing:
        held = run(browser, tmp_path, clock, serve)
        assert "next_lookup_date" not in held["progress"] and held["saved_files"] == 1
        [existing] = tmp_path.rglob("subset.PNG")
        before_retry = existing.stat().st_mtime_ns
    first = run(browser, tmp_path, clock, serve)
    assert first["progress"]["date_window_end"] == "dated_subset"
    assert first["progress"]["next_lookup_date"] == PROFILE.start
    expected_new = 1 if initially_missing else 2
    assert (
        first["saved_files"] == first["new_candidates"] == expected_new
        and first["before_start"] == 1
    )
    if initially_missing:
        assert existing.stat().st_mtime_ns == before_retry
    assert "번호와 작성 시각" in summary_ko(first) and "부분 확인" in summary_ko(first)
    files = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("subset.PNG")}
    assert len(files) == 2
    single = run(browser, tmp_path, clock, serve, continue_pages=False)
    assert single["target_date"] == PROFILE.end and "progress" not in single
    earlier = run(browser, tmp_path, clock, serve)
    assert earlier["target_date"] == PROFILE.start and earlier["progress"]["date_round_finished"]
    assert earlier["progress"]["date_window_end"] == "dated_subset"
    assert earlier["progress"]["next_lookup_date"] == PROFILE.end and earlier["saved_files"] == 0
    assert run(browser, tmp_path, clock, serve)["new_candidates"] == 0
    expected_dates = [PROFILE.end, PROFILE.end, PROFILE.start, PROFILE.end]
    assert dates == ([PROFILE.end] + expected_dates if initially_missing else expected_dates)
    assert sorted(bodies) == [PREFIX + "103", PREFIX + "104"]
    assert all(
        p.read_bytes() == png and p.stat().st_mtime_ns == mtime for p, mtime in files.items()
    )
    print(json.dumps({"lookup_dates": dates, "detail_pages": len(bodies), "saved": len(files)}))


THROUGH_END = END + START + OLDER
LATEST = LATER + THROUGH_END


@pytest.mark.parametrize(
    ("current", "rows", "pager", "landed_marker"),
    [
        pytest.param(
            LATEST + row(101, PROFILE.end), THROUGH_END, MARKER, MARKER, id="missing_same_day"
        ),
        pytest.param(LATEST, END + START, MARKER, MARKER, id="missing_older"),
        pytest.param(
            LATEST, THROUGH_END + row(101, PROFILE.start), MARKER, MARKER, id="unexpected_post"
        ),
        pytest.param(
            LATEST + row(106, "2026-11-29"),
            THROUGH_END + LATER,
            MARKER,
            MARKER,
            id="future_on_landing",
        ),
        pytest.param(
            LATEST, THROUGH_END.replace("23:59:59", "23:59:58"), MARKER, MARKER, id="changed_second"
        ),
        pytest.param(
            LATEST,
            THROUGH_END.replace("2026.11.27", "2026.11.26"),
            MARKER,
            MARKER,
            id="changed_day",
        ),
        pytest.param(
            LATEST.replace("2026.11.29", "2026.13.29"),
            THROUGH_END,
            MARKER,
            MARKER,
            id="unreadable_latest",
        ),
        pytest.param(
            LATEST,
            THROUGH_END.replace("2026.11.26", "2026.02.30"),
            MARKER,
            MARKER,
            id="unreadable_landing",
        ),
        pytest.param(LATER + START + OLDER, START + OLDER, MARKER, MARKER, id="no_target_date"),
        pytest.param(
            LATEST,
            THROUGH_END,
            MARKER + f'<a href="{url(2, None)}">2</a>',
            MARKER,
            id="latest_has_next",
        ),
        pytest.param(
            LATEST,
            THROUGH_END,
            MARKER,
            MARKER + "<button hidden>다음</button>",
            id="landing_unverified",
        ),
    ],
)
def test_subset_must_match_every_post_through_lookup_day(
    browser, tmp_path, current, rows, pager, landed_marker
):
    clock = Clock()
    head = date_form(PROFILE, "G", gallery(current, pager, empty=False))
    landed = gallery(rows, landed_marker, empty=False)
    path = tmp_path / "store"
    with closing(open_profiles(path)) as db, db:
        db.executemany(
            "INSERT INTO search_candidates(scope,post,first_seen,uncertain,retry_after_utc) "
            "VALUES(?,?,?,1,?)",
            [
                (
                    PROFILE.identity(),
                    str(n),
                    clock.now().isoformat(),
                    (clock.now() + timedelta(days=1)).isoformat(),
                )
                for n in range(101, 107)
            ],
        )
    visits = []

    def serve(route):
        target = route.request.url
        visits.append(target)
        if target == LOOKUP:
            route.fulfill(json={"result": "success", "data": "-455"})
        else:
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body={PROFILE.url(): head, LANDING: landed}[target],
            )

    result = run(browser, tmp_path, clock, serve)
    assert visits == [PROFILE.url(), LOOKUP, LANDING]
    assert "next_lookup_date" not in result["progress"] and "부분 확인" in summary_ko(result)
    with closing(open_profiles(path)) as db:
        assert db.execute(
            "SELECT lookup_day FROM period_lookup_days WHERE scope=?", (PROFILE.identity(),)
        ).fetchone() == (PROFILE.end,)
