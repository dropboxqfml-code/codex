import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from types import SimpleNamespace

import pytest
from test_search_list import browser as browser

from image_monitor.configured_search import (
    DEFAULTS,
    PairedSearchTrial,
    SearchProfile,
    _shared_ready_post,
    classify,
    last_settings,
    open_profiles,
    preview,
    recent_galleries,
    remember_gallery,
    search_trial,
    start_search,
    summary_ko,
)
from image_monitor.dcinside import DCSnapshotError
from image_monitor.gallery_storage import GalleryStorageAlert
from image_monitor.list_links import SEARCH_TYPES, validate_list_url
from image_monitor.native_body import _IMAGE_JS
from image_monitor.paths import SEOUL
from image_monitor.search_setup_ui import choose_profile, selection_summary
from image_monitor.shared_save_history import SharedSaveHistory


@pytest.mark.parametrize("search", list(SEARCH_TYPES))
def test_selected_scope_is_explicit_and_legacy_reader_stays_scoped(search):
    p = SearchProfile.parse(
        DEFAULTS
        | {
            "gallery": "https://gall.dcinside.com/mini/board/lists/?id=abc",
            "search": search,
            "keyword": "한글 & +",
        }
    )
    assert p.kind == "mini" and p.gallery == "abc"
    assert validate_list_url(p.url(), search_type=search)["keyword"] == "한글 & +"
    if search != DEFAULTS["search"]:
        with pytest.raises(DCSnapshotError):
            validate_list_url(p.url())


@pytest.mark.parametrize(
    "bad",
    [
        {"search": "search_comment"},
        {"keyword": "  "},
        {"gallery": "https://other.example/board/lists/?id=abc"},
        {"gallery": "https://gall.dcinside.com/board/lists/?id=a&id=b"},
        {"mode": "period", "start": "2026-11-29", "end": "2026-11-28"},
        {"mode": "since", "start": "2026-02-30"},
    ],
)
def test_invalid_profiles(bad):
    with pytest.raises(ValueError):
        SearchProfile.parse(DEFAULTS | bad)


def test_publication_date_bounds_are_seoul_midnights():
    p = SearchProfile.parse(
        DEFAULTS | {"mode": "period", "start": "2026-11-29", "end": "2026-11-29"}
    )
    bounds = p.bounds(datetime.now(UTC))
    assert classify("2026-11-28T14:59:59+00:00", bounds) == "outside"
    assert classify("2026-11-28T15:00:00+00:00", bounds) == "in_range"
    assert classify("2026-11-29T15:00:00+00:00", bounds) == "outside"
    assert classify(None, bounds) == "unknown"


class Clock:
    def __init__(self):
        self.value = datetime(2026, 11, 29, tzinfo=UTC)

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += timedelta(seconds=seconds)


@pytest.mark.parametrize(
    ("button", "count"),
    [
        ("첫 페이지 시험", 1),
        ("두 주기 시험", 2),
        ("우클릭 저장명 비교", "compare_name"),
        ("확인한 이름으로 한 장 저장", "save_recorded"),
        ("다음 글 이미지 수집", "collect_post"),
        ("대기 글 최대 3건 수집", "collect_batch"),
        ("연속 감시 시작", "monitor"),
        ("실사이트 운용 점검 (5회 + 재시작 + 5회)", "beta_monitor"),
        ("실사이트 부하 점검 (대기 1,001건 준비 · 저장 사이 65초 대기)", "beta_load"),
        ("연속 감시 시작", "monitor_twice"),
        ("연속 감시 시작", "monitor_ten"),
        ("연속 감시 시작", "monitor_session_ten"),
        ("연속 감시 시작", "monitor_session"),
        ("연속 감시 시작", "monitor_session_twice"),
        ("연속 감시 시작", "monitor_until_save"),
        ("미확인 구간 재확인", "recover_gap"),
        ("최근 저장 파일명 대조", "check_saved_name"),
        ("저장된 대기 글만 최대 10건 수집", "collect_backlog"),
        ("저장된 대기 글만 최대 10건 수집", "collect_gap_backlog"),
        ("저장된 대기 글만 최대 10건 수집", "collect_gap_retries"),
        ("보류 이미지 저장명 복구", "recover_names"),
        ("최대 3개 글의 저장명 복구", "recover_names_batch"),
        ("지정 기간 목록 이어서 수집", "scan_period"),
        pytest.param(
            "종료일 위치부터 이어서 수집", "resume_date_position", id="date-resume-action"
        ),
        pytest.param(
            "종료일 빠른 이동으로 한 쪽 수집", "scan_date_position", id="date-position-action"
        ),
    ],
)
def test_configured_form_in_a_real_browser(browser, monkeypatch, tmp_path, button, count):
    # Run the complete chooser, including the submitted form and validation loop, headlessly.
    context = browser.new_context()

    def make_page(**_):
        page = context.new_page()
        original = page.wait_for_selector

        def submit(expr, **kwargs):
            from playwright.sync_api import expect

            summary = page.get_by_label("시작 전 확인")
            expect(summary).to_contain_text("Edge · 일반 갤러리 comic_new6")
            expect(summary).to_contain_text(str(tmp_path / "saved-images"))
            if button == "첫 페이지 시험":
                page.get_by_label("최근 사용한 갤러리").select_option(
                    label="최근 시험 갤러리 (미니 · fixture)"
                )
                expect(summary).to_contain_text("최근 시험 갤러리 (미니 · fixture)")
                assert page.get_by_label("갤러리 종류").input_value() == "mini"
                assert page.locator("[name=keyword]").input_value() == DEFAULTS["keyword"]
                page.get_by_label("갤러리 종류").select_option("normal")
                assert page.get_by_label("최근 사용한 갤러리").input_value() == ""
                page.locator("[name=keyword]").fill("")
                expect(summary).to_have_text("키워드를 입력하세요.")
                page.locator("[name=gallery]").fill(
                    "https://gall.dcinside.com/mgallery/board/lists/?id=preview"
                )
                page.locator("[name=keyword]").fill("이름")
                expect(summary).to_contain_text("마이너 갤러리 preview")
                page.locator("[name=gallery]").fill(DEFAULTS["gallery"])
            assert page.locator("select[name=search] option").all_text_contents() == list(
                SEARCH_TYPES.values()
            )
            page.locator("[name=keyword]").fill("테스트")
            page.locator("[name=search]").select_option("search_name")
            if count in {"scan_period", "scan_date_position", "resume_date_position"}:
                expect(page.get_by_role("button", name=button, include_hidden=True)).to_be_hidden()
            page.locator("[name=mode]").select_option("period")
            page.locator("[name=start]").fill("2026-11-25")
            page.locator("[name=end]").fill("2026-11-29")
            if count in {"monitor_session", "monitor_session_twice", "monitor_session_ten", 2}:
                page.get_by_label("이번 실행 후 작성된 글만 수집").check()
            if count in {"monitor_twice", "monitor_session_twice", 2}:
                page.get_by_label("감시 종료").select_option("monitor_twice")
            if count in {"monitor_ten", "monitor_session_ten"}:
                page.get_by_label("감시 종료").select_option("monitor_ten")
            if count in {"monitor_until_save", "monitor", "monitor_session", 2}:
                end = page.get_by_label("감시 종료")
                only = page.get_by_label("이번 실행 후 작성된 글만 수집")
                before = only.is_checked()
                end.select_option("monitor_until_save")
                assert only.is_disabled() and only.is_checked()
                if count in {"monitor", "monitor_session"}:
                    end.select_option("monitor")
                    assert only.is_enabled() and only.is_checked() == before
            if count in {"collect_gap_backlog", "collect_gap_retries", "monitor"}:
                value = "collect_gap_retries" if count == "monitor" else count
                page.get_by_label("대기 글 수집 범위").select_option(value)
            expect(summary).to_contain_text("글쓴이 ‘테스트’ · 2026-11-25 ~ 2026-11-29")
            if page.get_by_label("이번 실행 후 작성된 글만 수집").is_checked():
                expect(summary).to_contain_text("이번 실행 후 작성된 글만 수집")
            if count in {"beta_monitor", "beta_load"}:
                trial_button = page.locator(f"button[value={count}]")
                expect(trial_button).to_be_hidden()
                page.locator("[name=mode]").select_option("since")
                page.get_by_label("이번 실행 후 작성된 글만 수집").check()
                expect(trial_button).to_be_hidden()
                page.get_by_label("이번 실행 후 작성된 글만 수집").uncheck()
                expect(summary).to_contain_text("2026-11-25부터 계속")
            page.get_by_role("button", name=button).click()
            return original(expr, **(kwargs | {"timeout": 5000}))

        monkeypatch.setattr(page, "wait_for_selector", submit)
        return page

    owned = SimpleNamespace(new_page=make_page, is_connected=lambda: True, close=context.close)
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: owned))
    with closing(open_profiles(tmp_path / "db")) as db:
        if button == "첫 페이지 시험":
            with db:
                db.execute("INSERT INTO gallery_names VALUES ('mini','fixture','최근 시험 갤러리')")
            remember_gallery(
                db, SearchProfile.parse(DEFAULTS | {"kind": "mini", "gallery": "fixture"})
            )
        profile, accepted, cycles, restored = choose_profile(
            driver, {"edge": "fixture"}, DEFAULTS, db, tmp_path / "saved-images"
        )
    assert not restored
    assert cycles == count
    assert accepted.utcoffset() == timedelta(0)
    assert (profile.browser, profile.search, profile.start, profile.end) == (
        "edge",
        "search_name",
        "2026-11-25",
        "" if count in {"beta_monitor", "beta_load"} else "2026-11-29",
    )


@pytest.mark.parametrize(
    ("retype_keyword", "pair"),
    [
        (False, None),
        (True, None),
        (False, "trial"),
        (False, "collect"),
        (False, "shared"),
        (False, "history"),
        (False, "recent"),
        (False, "storage"),
        (False, "queue_export"),
        (False, "alert"),
    ],
)
def test_restore_saved_search_and_resume_legacy_queue(
    browser, monkeypatch, tmp_path, retype_keyword, pair
):
    from playwright.sync_api import expect

    path = tmp_path / "profiles.sqlite"
    started = datetime(2026, 11, 29, tzinfo=UTC)
    period = SearchProfile.parse(
        DEFAULTS
        | {
            "gallery": "fixture",
            "kind": "mini",
            "search": "search_subject",
            "keyword": "그림 & <사진>",
            "mode": "period",
            "start": "2026-11-25",
            "end": "2026-11-29",
        }
    )
    other = SearchProfile.parse(DEFAULTS | {"gallery": "fixture", "kind": "minor"})
    # Use the persisted 0.5.0 scope layout, including its exact JSON serialization.
    rows = [
        (
            [
                "mini",
                "fixture",
                "search_subject",
                "그림 & <사진>",
                "period",
                "2026-11-25",
                "2026-11-29",
            ],
            "22",
        ),
        (["minor", "fixture", "search_subject_memo", "ai", "new", "", ""], "21"),
    ]
    with closing(open_profiles(path)) as db, db:
        for fields, post in rows:
            scope = json.dumps(fields, ensure_ascii=False)
            db.execute("INSERT INTO search_profiles VALUES (?,?)", (scope, started.isoformat()))
            db.execute(
                "INSERT INTO search_candidates(scope,post,first_seen,uncertain) VALUES(?,?,?,0)",
                (scope, post, started.isoformat()),
            )
        db.execute("INSERT INTO gallery_storage_alerts VALUES(?,?,?)", ("mini", "fixture", 190))
        db.execute("UPDATE search_candidates SET unavailable=1 WHERE post='21'")
        db.execute("INSERT INTO preferences VALUES ('last',?)", (json.dumps(vars(other)),))

    page = browser.new_page()
    wait_for_selector = page.wait_for_selector

    def exercise(expr, **kwargs):
        picker = page.get_by_label("저장된 검색 조건")
        options = picker.locator("option").all_text_contents()
        assert len(options) == 3
        assert next(label for label in options if period.keyword in label).endswith("대기 1건")
        assert next(label for label in options if "마이너" in label).endswith("대기 0건")
        picker.select_option(label=next(label for label in options if period.keyword in label))
        expect(page.get_by_label("시작 전 확인")).to_contain_text("미니 갤러리 fixture")
        expect(page.get_by_label("시작 전 확인")).to_contain_text(period.keyword)
        expect(page.get_by_role("button", name="지정 기간 목록 이어서 수집")).to_be_visible()
        picker.select_option(label=next(label for label in options if "마이너" in label))
        expect(page.get_by_label("시작 전 확인")).to_contain_text("기존 감시")
        expect(page.locator("[name=end]")).to_be_disabled()
        page.get_by_label("키워드", exact=True).fill("수정")
        expect(picker).to_have_value("")
        picker.select_option(label=next(label for label in options if period.keyword in label))
        expect(page.get_by_label("시작 전 확인")).to_contain_text(period.keyword)
        if retype_keyword:
            keyword = page.get_by_label("키워드", exact=True)
            keyword.fill("수동 입력")
            keyword.fill(period.keyword)
            expect(picker).to_have_value("")
            expect(page.get_by_label("시작 전 확인")).to_contain_text(period.keyword)
        second = page.get_by_label("두 번째 저장 검색")
        if pair == "alert":
            field = page.get_by_label("조회 시 용량 알림 기준", exact=False)
            expect(field).to_have_value("190")
            field.fill("200")
            page.get_by_role("button", name="용량 알림 기준 저장 및 확인").click()
        elif pair == "queue_export":
            page.get_by_role("button", name="재시도·열람 불가 글 내보내기", exact=True).click()
        elif pair == "storage":
            page.get_by_role("button", name="갤러리 저장 용량 확인").click()
        elif pair:
            expect(second.locator("option:disabled")).to_have_text(
                picker.locator("option:checked").inner_text()
            )
            second.select_option(label=next(label for label in options if "마이너" in label))
            if pair == "shared":
                page.get_by_label("수집 시 공통 대기 글 우선").check()
            label = {
                "trial": "두 검색 첫 페이지 시험",
                "collect": "두 검색에서 다음 글 1건씩 수집",
                "shared": "두 검색에서 다음 글 1건씩 수집",
                "history": "공통 저장 파일 확인",
                "recent": "최근 공통 글 5건 확인",
            }[pair]
            page.get_by_role("button", name=label).click()
        else:
            if retype_keyword:
                expect(second).to_be_hidden()
            page.get_by_role("button", name="첫 페이지 시험").click()
        return wait_for_selector(expr, **(kwargs | {"timeout": 5000}))

    monkeypatch.setattr(page, "wait_for_selector", exercise)
    owned = SimpleNamespace(new_page=lambda **_: page, is_connected=lambda: True, close=page.close)
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: owned))
    with closing(open_profiles(path)) as db:
        chosen, accepted, action, restored = choose_profile(
            driver, {"edge": "fixture"}, last_settings(db), db, tmp_path
        )
        assert chosen == SearchProfile.parse({**vars(period), "browser": "edge"})
        assert restored is (not retype_keyword)
        second = SearchProfile.parse({**vars(other), "browser": "edge"})
        if pair == "alert":
            assert action == GalleryStorageAlert(200)
        elif pair == "queue_export":
            assert action == "export_queue_issues"
        elif pair == "storage":
            assert action == "gallery_storage"
        elif pair in {"history", "recent"}:
            assert action == SharedSaveHistory(second, recent=pair == "recent")
        elif pair:
            assert action == PairedSearchTrial(
                second, collect=pair != "trial", prefer_shared=pair == "shared"
            )
        else:
            assert action == 1
        assert start_search(db, chosen, accepted) == started
        assert db.execute("SELECT count(*) FROM search_profiles").fetchone() == (2,)
        assert db.execute(
            "SELECT post FROM search_candidates WHERE scope=?", (chosen.identity(),)
        ).fetchall() == [("22",)]
        assert db.execute("SELECT count(*) FROM search_candidates").fetchone() == (2,)


@pytest.mark.parametrize("other", [{"kind": "minor"}, {"gallery": "other"}])
def test_same_number_in_distinct_galleries_is_not_a_shared_candidate(tmp_path, other):
    now = Clock().now()
    first = SearchProfile.parse(DEFAULTS)
    second = SearchProfile.parse(DEFAULTS | other)
    with closing(open_profiles(tmp_path / "db")) as db, db:
        for profile in (first, second):
            db.execute(
                "INSERT INTO search_candidates(scope,post,first_seen,uncertain) VALUES(?,?,?,0)",
                (profile.identity(), "22", now.isoformat()),
            )
        assert _shared_ready_post(db, first, second, now) is None


@pytest.mark.parametrize("blocked", [None, "first", "second"])
def test_paired_search_respects_queues_and_shared_request_deadline(browser, tmp_path, blocked):
    clock = Clock()
    fields = DEFAULTS | {"mode": "period", "start": "2026-11-29", "end": "2026-11-29"}
    first, second = (SearchProfile.parse(fields | {"gallery": g}) for g in ("first", "second"))
    stamp = "2026.11.29 09:00:00"
    requests = []

    def serve(route):
        url = route.request.url
        requests.append((url, clock.now()))
        for profile in (first, second):
            base = f"https://gall.dcinside.com/board/view/?id={profile.gallery}&no="
            if url == profile.url():
                if profile.gallery == blocked:
                    route.fulfill(
                        status=429,
                        content_type="text/html",
                        headers={"Retry-After": "600"},
                        body="<p>Wait</p>",
                    )
                    return
                rows = "".join(
                    f'<tr class="ub-content"><td class="gall_num">{n}</td>'
                    f'<td class="gall_tit"><a href="{base}{n}">글</a></td>'
                    '<td class="gall_writer">닉</td>'
                    f'<td class="gall_date" title="{stamp}">09:00</td></tr>'
                    for n in (22, 21)
                )
                route.fulfill(
                    content_type="text/html; charset=utf-8",
                    body=f'<table class="gall_list">{rows}</table>',
                )
                return
            if url in (base + "21", base + "22"):
                route.fulfill(
                    content_type="text/html; charset=utf-8",
                    body=(
                        '<div class="gallview_head">'
                        '<span class="gall_writer" data-nick="닉"></span>'
                        f'<span class="gall_date" title="{stamp}"></span>'
                        '<span class="title_subject">글</span>'
                        '</div><div class="write_div">본문</div>'
                    ),
                )
                return
        route.abort()

    with browser.new_context() as ctx, closing(open_profiles(tmp_path / "db")) as db:
        ctx.route("**/*", serve)
        since = clock.now()
        for profile in (second, first):
            start_search(db, profile, since)
        with db:
            db.execute(
                "INSERT INTO search_candidates(scope,post,first_seen,uncertain) VALUES(?,?,?,0)",
                (second.identity(), "22", since.isoformat()),
            )
        result = PairedSearchTrial(second).run(
            db, first, ctx.new_page(), now=clock.now, sleep=clock.sleep
        )
        completed = {None: 2, "first": 0, "second": 1}[blocked]
        assert result["searches_completed"] == completed, result
        assert result["status"] == ("server_wait" if blocked else "page_checked")
        assert all(t["saved_search_restored"] and t["saved_files"] == 0 for t in result["searches"])
        assert [(t["pending_at_start"], t["pending_at_end"]) for t in result["searches"]] == (
            [(0, 0)] if blocked == "first" else [(0, 1), (1, 1)]
        )
        assert [url for url, _ in requests if "/lists/" in url] == (
            [first.url()] if blocked == "first" else [first.url(), second.url()]
        )
        assert all(b[1] - a[1] >= timedelta(seconds=60) for a, b in pairwise(requests))
        assert (
            db.execute("SELECT count(DISTINCT scope) FROM inspected_posts").fetchone()[0]
            == completed
        )
        assert f"2개 중 {completed}개" in summary_ko(result)


def test_recent_galleries_seed_old_db_and_reopen_after_repeated_use(tmp_path):
    path = tmp_path / "db"

    def profile(kind, gallery, keyword="ai"):
        return SearchProfile.parse(DEFAULTS | dict(kind=kind, gallery=gallery, keyword=keyword))

    with closing(open_profiles(path)) as db:
        assert recent_galleries(db) == []
        with db:
            for day, item in enumerate(
                [
                    profile("normal", "first"),
                    profile("mini", "same"),
                    profile("minor", "same"),
                    profile("mini", "same", "abc"),
                ],
                start=1,
            ):
                db.execute(
                    "INSERT INTO search_profiles VALUES (?,?)",
                    (item.identity(), f"2026-11-0{day}T00:00:00+00:00"),
                )
            db.execute(
                "INSERT INTO preferences VALUES ('last', ?)",
                (json.dumps(DEFAULTS | {"gallery": "first"}),),
            )
        assert recent_galleries(db) == [("normal", "first"), ("mini", "same"), ("minor", "same")]
        remember_gallery(db, profile("minor", "same", "찾기"))
    with closing(open_profiles(path)) as db:
        assert recent_galleries(db) == [("minor", "same"), ("normal", "first"), ("mini", "same")]
        for n in range(9):
            remember_gallery(db, profile("normal", f"g{n}"))
        assert recent_galleries(db) == [("normal", f"g{n}") for n in range(8, 0, -1)]
        assert db.execute("SELECT count(*) FROM search_profiles").fetchone() == (4,)


def test_selection_summary_uses_persisted_start_and_keeps_preview_read_only(tmp_path):
    with closing(open_profiles(tmp_path / "db")) as db:
        folder = tmp_path / "saved-images"

        def describe(**changes):
            return selection_summary(DEFAULTS | changes, False, db, folder)

        assert "시작 시각 기준" in describe()
        assert db.execute("SELECT count(*) FROM search_profiles").fetchone() == (0,)
        profile = SearchProfile.parse(DEFAULTS)
        with db:
            db.execute(
                "INSERT INTO search_profiles VALUES (?,?)",
                (profile.identity(), "2026-11-30T16:02:03+00:00"),
            )
        assert "2026-12-01 01:02:03부터 재개" in describe()
        assert "시작 시각 기준" in describe(keyword="다른 검색어")
        assert "2026-11-25부터 계속" in describe(mode="since", start="2026-11-25")
        assert "날짜" in describe(mode="period", start="2026-12-01", end="2026-11-25")
        assert str(folder) not in describe(gallery="https://example.invalid/?id=wrong")
        assert db.execute("SELECT count(*) FROM search_profiles").fetchone() == (1,)
        assert not folder.exists()


def test_selected_search_first_page_body_exclusions_and_reopen(browser, tmp_path):
    clock = Clock()
    profile = SearchProfile.parse(
        DEFAULTS
        | {
            "search": "search_subject",
            "gallery": "fixture",
            "keyword": "그림",
            "mode": "period",
            "start": "2026-11-29",
            "end": "2026-11-29",
        }
    )
    listing = profile.url()
    post = "https://gall.dcinside.com/board/view/?id=fixture&no=22"
    picture = "https://images.example/photo.png"
    stamp = "2026.11.29 09:00:00"
    rows = f"""<header><div class="page_head"><h2>
      <a href="/board/lists/?id=fixture">시험 갤러리</a></h2></div></header>
      <table class="gall_list"><tr class="ub-content"><td class="gall_num">22</td>
      <td class="gall_tit"><a href="{post}">그림</a></td><td class="gall_writer">작성자</td>
      <td class="gall_date" title="{stamp}">09:00</td></tr></table>"""
    body = f"""<div class="gallview_head"><span class="gall_writer" data-nick="작성자"></span>
       <span class="gall_date" title="{stamp}">09:00</span><span class="title_subject">그림</span>
       </div><div class="write_div"><img id="photo" src="{picture}">
       <div data-ad><img src="{picture}"></div><span class="dccon"><img src="{picture}"></span>
       <a href="https://youtu.be/example"><img id="preview" src="{picture}"></a>
       <div class="comment_wrap"><img src="{picture}"></div>
       <div class="og-div"><a class="og-wrap" href="/board/view/?id=fixture&no=18">
       <div class="og-img"><img id="internal-card" src="{picture}"></div>
       <div class="og-info">다른 글</div></a></div>
       <a href="/board/view/?id=fixture&no=19"><img id="linked-photo" src="{picture}"></a></div>"""
    from io import BytesIO

    from PIL import Image

    data = BytesIO()
    Image.new("RGB", (4, 3)).save(data, "PNG")
    routes = {
        listing: ("text/html; charset=utf-8", rows),
        post: ("text/html; charset=utf-8", body),
        picture: ("image/png", data.getvalue()),
    }
    docs = []
    context = browser.new_context()
    page = context.new_page()

    def serve(route):
        if route.request.resource_type == "document":
            docs.append(route.request.url)
        if route.request.url in routes:
            content_type, payload = routes[route.request.url]
            headers = (
                {"Content-Disposition": "inline; filename*=UTF-8''%EA%B7%B8%EB%A6%BC.png"}
                if route.request.url == picture
                else {}
            )
            route.fulfill(status=200, content_type=content_type, body=payload, headers=headers)
        else:
            route.abort()

    context.route("**/*", serve)
    try:
        path = tmp_path / "search.sqlite"
        with closing(open_profiles(path)) as db:
            out = preview(db, profile, page, now=clock.now, sleep=clock.sleep)
            assert out["status"] == "page_checked", out
            assert (
                out["in_range"],
                out["detail_pages"],
                out["body_images"],
                out["excluded_images"],
            ) == (1, 1, 1, 5)
            assert out["excluded_image_reasons"] == {
                "irrelevant_body_content": 1,
                "body_dccon": 1,
                "external_link_preview": 1,
                "comment_content": 1,
                "post_link_preview": 1,
            }
            assert out["saved_files"] == 0 and docs == [listing, post]
            assert (
                out["recorded_images"],
                out["observed_image_responses"],
                out["response_filename_hints"],
            ) == (1, 1, 1)
            root = page.query_selector(".write_div")
            assert page.query_selector("#linked-photo").evaluate(_IMAGE_JS, root)["eligible"]
            assert not page.query_selector("#internal-card").evaluate(_IMAGE_JS, root)["eligible"]
            assert page.query_selector("#photo").evaluate(_IMAGE_JS, root)["eligible"]
            assert not page.query_selector("#preview").evaluate(_IMAGE_JS, root)["eligible"]
        with closing(open_profiles(path)) as reopened:
            assert reopened.execute(
                "SELECT post_url,body_order,display_url,width,height,header_name "
                "FROM search_body_images"
            ).fetchall() == [(post, 1, picture, 4, 3, "그림.png")]
            assert out["gallery_name_observed"]
            assert reopened.execute("SELECT * FROM gallery_names").fetchall() == [
                ("normal", "fixture", "시험 갤러리")
            ]
            assert last_settings(reopened)["keyword"] == "그림"
            second = preview(reopened, profile, page, now=clock.now, sleep=clock.sleep)
            assert second["startup_wait_seconds"] == 60 and second["status"] == "page_checked"
            assert second["detail_pages"] == 0 and docs == [listing, post, listing]
            assert "그림" not in json.dumps(second, ensure_ascii=False)
            new_profile = SearchProfile.parse(
                DEFAULTS
                | {"search": profile.search, "gallery": profile.gallery, "keyword": profile.keyword}
            )
            submitted = clock.now()
            first_new = preview(
                reopened, new_profile, page, accepted_at=submitted, now=clock.now, sleep=clock.sleep
            )
            assert first_new["status"] == "page_checked" and first_new["startup_wait_seconds"] == 60
            assert first_new["outside"] == first_new["list_pages"] == 1
            assert first_new["in_range"] == first_new["detail_pages"] == 0
            assert docs == [listing, post, listing, listing]
            assert (
                reopened.execute(
                    "SELECT started FROM search_profiles WHERE scope=?", (new_profile.identity(),)
                ).fetchone()[0]
                == submitted.isoformat()
            )
            # A post published between submission and the very first allowed list request
            # belongs to this new scope, even though its list could not open immediately.
            fresh = SearchProfile.parse(
                DEFAULTS | {"keyword": "새 그림", "gallery": profile.gallery}
            )
            submitted = clock.now()
            fresh_stamp = (
                (submitted + timedelta(seconds=10)).astimezone(SEOUL).strftime("%Y.%m.%d %H:%M:%S")
            )
            routes[fresh.url()] = (routes[listing][0], rows.replace(stamp, fresh_stamp))
            routes[post] = (routes[post][0], body.replace(stamp, fresh_stamp))
            reopened.execute("""CREATE TRIGGER reject_completion BEFORE INSERT ON inspected_posts
                              BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
            with pytest.raises(sqlite3.IntegrityError):
                preview(
                    reopened, fresh, page, accepted_at=submitted, now=clock.now, sleep=clock.sleep
                )
            assert reopened.execute(
                "SELECT count(*) FROM search_body_images WHERE scope=?", (fresh.identity(),)
            ).fetchone() == (0,)
            assert reopened.execute(
                "SELECT count(*) FROM search_candidates WHERE scope=?", (fresh.identity(),)
            ).fetchone() == (1,)
            reopened.execute("DROP TRIGGER reject_completion")
            found = preview(
                reopened, fresh, page, accepted_at=submitted, now=clock.now, sleep=clock.sleep
            )
            assert found["startup_wait_seconds"] == 60 and found["status"] == "page_checked"
            assert found["in_range"] == found["detail_pages"] == found["body_images"] == 1
    finally:
        context.close()


def test_rate_limited_trial_keeps_deadline_and_original_start_after_restart(tmp_path):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    visits = []

    def navigate(url, **kwargs):
        visits.append(url)
        return SimpleNamespace(status=429, header_value=lambda name: "600")

    page = SimpleNamespace(goto=navigate)
    path = tmp_path / "state.sqlite"
    with closing(open_profiles(path)) as db:
        first = preview(db, profile, page, now=clock.now)
        assert first["status"] == "server_wait"
    clock.sleep(61)
    with closing(open_profiles(path)) as db:
        result = preview(db, profile, page, now=clock.now)
        assert result["status"] == "waiting" and len(visits) == 1
        assert db.execute("SELECT started FROM search_profiles").fetchone()[0] == (
            "2026-11-29T00:00:00+00:00"
        )


def test_startup_wait_cannot_navigate_before_deadline(tmp_path):
    clock = Clock()
    sleeps = []
    with closing(open_profiles(tmp_path / "profiles.sqlite")) as db:
        due = clock.now() + timedelta(seconds=3)
        with db:
            db.execute("INSERT INTO preferences VALUES ('next_request',?)", (due.isoformat(),))
        result = preview(
            db, SearchProfile.parse(DEFAULTS), None, now=clock.now, sleep=sleeps.append
        )
        assert result["status"] == "waiting" and result["list_pages"] == 0
        assert sleeps == [3] and datetime.fromisoformat(result["next_request_kst"]) == due


def test_queue_survives_restart_changed_front_page_and_gone_post(tmp_path, monkeypatch):
    from image_monitor import configured_search as search

    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS | {"mode": "since", "start": "2026-11-28"})
    stamp = "2026.11.29 09:00:00"
    generations = iter([[str(i) for i in range(7, 0, -1)], ["8", "7"], ["8"]])

    def listing(*args, **kwargs):
        return dict(
            status="observed",
            layout_status="unverified",
            counts={"list_containers": 1},
            rows_complete=True,
            excluded_rows=[],
            rows=[{"post_id": i, "published_at_raw": stamp} for i in next(generations)],
        )

    monkeypatch.setattr(search, "inspect_list", listing)
    monkeypatch.setattr(search, "_has_deleted_notice", lambda *args: False)
    monkeypatch.setattr(
        search,
        "inspect_post",
        lambda *args, **kwargs: {
            "published_at": "2026-11-29T09:00:00+09:00",
            "images": [
                {
                    "stable_key": str(n),
                    "body_order": n,
                    "display_url": f"https://example.test/{n}",
                    "natural_width": 4,
                    "natural_height": 3,
                }
                for n in range(1, 5)
            ],
            "image_counts": {"included_unique": 4, "excluded": 0, "pending": 0},
        },
    )
    docs = []

    class Page:
        def on(self, event, callback):
            self.binding = (event, callback)

        def remove_listener(self, event, callback):
            assert self.binding == (event, callback)
            self.binding = None

        def goto(self, url, **kwargs):
            self.url = url
            docs.append(url)
            return SimpleNamespace(
                url=url, status=404 if url.endswith("&no=6") else 200, header_value=lambda _: None
            )

        def locator(self, _):
            return SimpleNamespace(evaluate=lambda *a, **kw: stamp)

    page = Page()
    path = tmp_path / "search.sqlite"
    with closing(open_profiles(path)) as db:
        first = search_trial(db, profile, page, 1, now=clock.now, sleep=clock.sleep)
        assert "시작 0건, 종료 6건" in summary_ko(first)
        assert first["saved_search_restored"] is False
        assert (first["pending_at_start"], first["pending_at_end"]) == (0, 6)
        assert (first["new_candidates"], first["pending_candidates"]) == (7, 6)
    with closing(open_profiles(path)) as db:
        two = search_trial(
            db, profile, page, 2, saved_search_restored=True, now=clock.now, sleep=clock.sleep
        )
        assert "저장된 검색을 선택했습니다." in summary_ko(two)
        assert "시작 6건, 종료 5건" in summary_ko(two)
        assert two["saved_search_restored"] is True
        assert (two["pending_at_start"], two["pending_at_end"]) == (6, 5)
        a, b = two["cycles"]
        assert a["post_date_decision"] == "unavailable" and a["new_candidates"] == 1
        assert b["recorded_images"] == 4 and b["response_filename_hints"] == 0
        assert db.execute("SELECT count(*) FROM search_body_images").fetchone()[0] == 8
        assert not b["candidate_on_current_page"] and b["body_images"] == 4
        assert b["pending_candidates"] == 5 and two["list_pages"] == 2
        assert [url.split("&no=")[1] for url in docs if "&no=" in url] == ["7", "6", "5"]


def test_upgrade_requeues_only_pre_inventory_positive_posts_once(tmp_path):
    path = tmp_path / "old.sqlite"
    with closing(sqlite3.connect(path)) as old, old:
        old.executescript("""
            CREATE TABLE inspected_posts(scope TEXT,post TEXT,published TEXT,decision TEXT,
                image_count INTEGER, PRIMARY KEY(scope,post));
            INSERT INTO inspected_posts VALUES ('a','1','then','in_range',2),
                ('a','2','then','in_range',0), ('b','3','then','outside',0);
        """)
    with closing(open_profiles(path)) as db, db:
        assert db.execute("SELECT scope,post FROM search_candidates").fetchall() == [("a", "1")]
        db.execute("DELETE FROM search_candidates")
    with closing(open_profiles(path)) as db:
        assert db.execute("SELECT count(*) FROM search_candidates").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"status": "saved_name_checked", "saved_name_comparison": comparison}, 0)
        for comparison in ("full_match", "stem_match", "different")
    ]
    + [
        ({"status": "no_saved_reference"}, 0),
        ({"status": "saved_references_deferred"}, 0),
        ({"status": "saved_reference_limit"}, 0),
        ({"status": "queue_empty"}, 0),
        ({"status": "monitor_completed"}, 0),
        ({"status": "queue_deferred"}, 0),
        ({"status": "no_connected_gap"}, 0),
        ({"status": "saved_bytes_changed"}, 2),
        ({"status": "saved_file_missing"}, 2),
        ({"status": "setup_failed"}, 2),
    ]
    + [
        (
            dict(
                status=status,
                stage="period_list",
                visited_pages=[{"window": 1, "page": 2}],
                new_candidates=1,
                pending_candidates=1,
            ),
            0,
        )
        for status in ("period_page_limit", "period_restart", "period_unconfirmed")
    ],
)
def test_search_setup_exit_code_matches_report(result, expected, tmp_path, monkeypatch, capsys):
    from image_monitor import configured_search
    from image_monitor.__main__ import main

    monkeypatch.setattr(
        sys, "argv", ["image-monitor", "search-setup", "--work-root", str(tmp_path)]
    )
    monkeypatch.setattr(configured_search, "run_setup", lambda _: result.copy())
    assert main() == expected
    report = json.loads(capsys.readouterr().out)
    assert report == result | {"summary_ko": configured_search.summary_ko(result)}


@pytest.mark.parametrize(
    "header",
    [
        '<a href="/board/lists/?id=other">다른 갤러리</a>',
        '<a href="/mini/board/lists/?id=comic_new6">다른 종류</a>',
        '<a href="/board/lists/?id=comic_new6" hidden>숨김</a>',
        '<a href="/board/lists/?id=comic_new6">첫째</a>'
        '<a href="/board/lists/?id=comic_new6">둘째</a>',
    ],
)
def test_gallery_name_requires_one_visible_heading_for_the_selected_gallery(
    tmp_path, browser, header
):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    with browser.new_context() as context, closing(open_profiles(tmp_path / "db")) as db:
        page = context.new_page()
        context.route(
            profile.url(),
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f'<header><div class="page_head"><h2>{header}</h2></div></header>'
                '<table class="gall_list"><tbody><tr>'
                '<td class="no_data">없음</td></tr></tbody></table>',
            ),
        )
        with db:
            db.execute("INSERT INTO gallery_names VALUES ('normal','comic_new6','기존 이름')")
        result = preview(db, profile, page, now=clock.now, sleep=clock.sleep)
        assert result["list_pages"] == 1 and not result["gallery_name_observed"]
        assert db.execute("SELECT name FROM gallery_names").fetchone() == ("기존 이름",)


def test_overview_from_setup_displays_local_gallery_and_returns_anonymous_report(
    browser, monkeypatch, tmp_path
):
    from contextlib import nullcontext

    from playwright import sync_api

    from image_monitor import configured_search

    profile = SearchProfile.parse(DEFAULTS | {"gallery": "overview_test"})
    with closing(open_profiles(tmp_path / "search-profiles.sqlite")) as db, db:
        db.execute("INSERT INTO search_profiles VALUES(?,?)", (profile.identity(), "2026"))
        db.execute(
            "INSERT INTO gallery_names(kind,gallery,name) VALUES(?,?,?)",
            (profile.kind, profile.gallery, "현황 <갤러리>"),
        )
    pages = []
    actual_wait = sync_api.Page.wait_for_selector

    def wait(page, selector, **kwargs):
        if len(pages) == 1:
            page.locator("[name=keyword]").fill("")
            page.get_by_role("button", name="전체 갤러리 용량 현황").click()
        else:
            assert (
                page.get_by_role("rowheader").inner_text() == "현황 <갤러리> (일반 · overview_test)"
            )
            assert page.get_by_role("row").nth(1).get_by_role("cell").all_inner_texts() == [
                "0",
                "0",
                "—",
                "꺼짐",
                "0",
                "0",
            ]
            page.get_by_role("button", name="결과 저장 및 종료").click()
        return actual_wait(page, selector, **(kwargs | {"timeout": 5000}))

    def new_page(**kwargs):
        page = browser.new_page(**kwargs)
        pages.append(page)
        return page

    owned = SimpleNamespace(
        new_page=new_page, close=lambda: pages[-1].close(), is_connected=lambda: True
    )
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: owned))
    monkeypatch.setattr(sync_api, "sync_playwright", lambda: nullcontext(driver))
    monkeypatch.setattr(sync_api.Page, "wait_for_selector", wait)
    monkeypatch.setattr(configured_search, "browser_executable", lambda _: "fixture")
    report = configured_search.run_setup(tmp_path)
    assert report["mode"] == "gallery_storage_overview" and report["galleries_checked"] == 1
    assert "알림 꺼짐 1곳" in configured_search.summary_ko(report)
    assert profile.gallery not in str(report) and len(pages) == 2


@pytest.mark.parametrize("all_galleries", [False, True])
def test_saved_path_search_from_setup_pages_filters_and_redacts(
    browser, monkeypatch, tmp_path, all_galleries
):
    from contextlib import nullcontext

    from playwright import sync_api

    from image_monitor import configured_search

    profile = SearchProfile.parse(DEFAULTS | {"gallery": "history_private"})
    second = SearchProfile.parse(DEFAULTS | {"gallery": profile.gallery, "keyword": "second"})
    other = SearchProfile.parse(DEFAULTS | {"gallery": profile.gallery, "kind": "minor"})
    with closing(open_profiles(tmp_path / "search-profiles.sqlite")) as db, db:
        for p in (profile, second, other):
            db.execute("INSERT INTO search_profiles VALUES(?,?)", (p.identity(), "2026"))
        for idx in range(55):
            db.execute(
                "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
                (
                    profile.identity(),
                    str(100 + idx),
                    "key",
                    "chrome",
                    1,
                    f"photo-{idx}.png",
                    "0" * 64,
                ),
            )
        for p, engine in (
            (profile, "chrome"),
            (profile, "edge"),
            (second, "chrome"),
            (other, "edge"),
        ):
            db.execute(
                "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
                (
                    p.identity(),
                    "123",
                    "extra",
                    engine,
                    2,
                    "revision-abc/Private_%<사진>.png",
                    "0" * 64,
                ),
            )
        db.execute(
            "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
            (other.identity(), "900", "excluded", "chrome", 1, "foreign.png", "0" * 64),
        )

    pages = []
    actual_wait = sync_api.Page.wait_for_selector

    def wait(page, selector, **kwargs):
        if len(pages) == 1:
            if all_galleries:
                page.get_by_label("키워드").fill("")
                page.get_by_role("button", name="전체 갤러리 저장 기록 검색", exact=True).click()
            else:
                page.get_by_label("저장된 검색 조건").select_option(profile.identity())
                page.get_by_role("button", name="갤러리 저장 기록 검색", exact=True).click()
        else:
            rows = page.locator("tbody tr")
            assert rows.count() == 50
            page.get_by_role("button", name="다음", exact=True).click()
            assert rows.count() == (8 if all_galleries else 6)
            page.get_by_role("button", name="이전", exact=True).click()
            box = page.get_by_label("검색어", exact=True)
            box.fill("revision-abc")
            assert rows.count() == 0
            box.fill("private_%")
            expected = [
                "123",
                "2",
                "revision-abc/Private_%<사진>.png",
                "2",
            ]
            if all_galleries:
                assert rows.count() == 2
                assert rows.nth(0).locator("td").all_text_contents() == [
                    "마이너 갤러리 history_private",
                    *expected[:-1],
                    "1",
                ]
                assert rows.nth(1).locator("td").all_text_contents() == [
                    "일반 갤러리 history_private",
                    *expected,
                ]
            else:
                assert (
                    rows.count() == 1 and rows.first.locator("td").all_text_contents() == expected
                )
            page.get_by_label("검색 기준").select_option("post")
            box.fill("12")
            assert rows.count() == 0
            box.fill("123")
            assert rows.count() == (3 if all_galleries else 2)
            page.get_by_role("button", name="결과 저장 및 종료").click()
        return actual_wait(page, selector, **(kwargs | {"timeout": 5000}))

    def new_page(**kwargs):
        page = browser.new_page(**kwargs)
        pages.append(page)
        return page

    owned = SimpleNamespace(
        new_page=new_page, close=lambda: pages[-1].close(), is_connected=lambda: True
    )
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: owned))
    monkeypatch.setattr(sync_api, "sync_playwright", lambda: nullcontext(driver))
    monkeypatch.setattr(sync_api.Page, "wait_for_selector", wait)
    monkeypatch.setattr(configured_search, "browser_executable", lambda _: "fixture")
    report = configured_search.run_setup(tmp_path)
    assert report == {
        "version": configured_search.PUBLIC_VERSION,
        "status": "gallery_history_checked",
        "mode": "all_gallery_save_history" if all_galleries else "gallery_save_history",
        **({"galleries_with_paths": 2} if all_galleries else {}),
        "recorded_paths": 58 if all_galleries else 56,
        "filter_mode": "post",
        "matching_paths": 3 if all_galleries else 2,
        "displayed_paths": 3 if all_galleries else 2,
        "page_number": 1,
        "list_pages": 0,
        "detail_pages": 0,
        "saved_files": 0,
    }


def test_all_queue_export_from_setup_without_selection(browser, monkeypatch, tmp_path):
    from contextlib import nullcontext

    from playwright import sync_api

    from image_monitor import configured_search

    page = browser.new_page()
    original_wait = page.wait_for_selector

    def submit(selector, **kwargs):
        page.locator("[name=keyword]").fill("")
        page.get_by_role("button", name="전체 검색의 재시도·열람 불가 글 내보내기").click()
        return original_wait(selector, **(kwargs | {"timeout": 5000}))

    monkeypatch.setattr(page, "wait_for_selector", submit)
    owned = SimpleNamespace(new_page=lambda **_: page, close=page.close, is_connected=lambda: True)
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: owned))
    monkeypatch.setattr(sync_api, "sync_playwright", lambda: nullcontext(driver))
    monkeypatch.setattr(configured_search, "browser_executable", lambda _: "fixture")
    report = configured_search.run_setup(tmp_path)
    assert (
        report["mode"] == "all_queue_issue_export" and report["status"] == "queue_issues_exported"
    )
    assert report["searches_checked"] == report["exported_posts"] == report["distinct_posts"] == 0
    assert "검색별 기록 0건, 고유 글 0건" in configured_search.summary_ko(report)
    assert json.loads((tmp_path / "exports" / report["export_file"]).read_bytes())["searches"] == []
    with closing(open_profiles(tmp_path / "search-profiles.sqlite")) as db:
        assert db.execute("SELECT COUNT(*) FROM search_profiles").fetchone() == (0,)
