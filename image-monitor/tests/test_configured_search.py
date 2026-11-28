import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_search_list import browser as browser

from image_monitor.configured_search import (
    DEFAULTS,
    SearchProfile,
    classify,
    last_settings,
    open_profiles,
    preview,
)
from image_monitor.dcinside import DCSnapshotError
from image_monitor.list_links import SEARCH_TYPES, validate_list_url
from image_monitor.native_body import _IMAGE_JS
from image_monitor.search_setup_ui import choose_profile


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


def test_configured_form_in_a_real_browser(browser, monkeypatch):
    # Run the complete chooser, including the submitted form and validation loop, headlessly.
    context = browser.new_context()

    def make_page(**_):
        page = context.new_page()
        original = page.wait_for_function

        def submit(expr, **kwargs):
            assert page.locator("select[name=search] option").all_text_contents() == list(
                SEARCH_TYPES.values()
            )
            page.locator("[name=keyword]").fill("테스트")
            page.locator("[name=search]").select_option("search_name")
            page.locator("[name=mode]").select_option("period")
            page.locator("[name=start]").fill("2026-11-25")
            page.locator("[name=end]").fill("2026-11-29")
            page.get_by_role("button", name="첫 페이지 시험").click()
            return original(expr, **(kwargs | {"timeout": 5000}))

        monkeypatch.setattr(page, "wait_for_function", submit)
        return page

    owned = SimpleNamespace(new_page=make_page, is_connected=lambda: True, close=context.close)
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: owned))
    profile, accepted = choose_profile(driver, {"edge": "fixture"}, DEFAULTS)
    assert accepted.utcoffset() == timedelta(0)
    assert (profile.browser, profile.search, profile.start, profile.end) == (
        "edge",
        "search_name",
        "2026-11-25",
        "2026-11-29",
    )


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
    rows = f"""<table class="gall_list"><tr class="ub-content"><td class="gall_num">22</td>
      <td class="gall_tit"><a href="{post}">그림</a></td><td class="gall_writer">작성자</td>
      <td class="gall_date" title="{stamp}">09:00</td></tr></table>"""
    body = f"""<div class="gallview_head"><span class="gall_writer" data-nick="작성자"></span>
       <span class="gall_date" title="{stamp}">09:00</span><span class="title_subject">그림</span>
       </div><div class="write_div"><img id="photo" src="{picture}">
       <div data-ad><img src="{picture}"></div><span class="dccon"><img src="{picture}"></span>
       <a href="https://youtu.be/example"><img id="preview" src="{picture}"></a>
       <div class="comment_wrap"><img src="{picture}"></div></div>"""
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
            route.fulfill(status=200, content_type=content_type, body=payload)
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
            ) == (1, 1, 1, 4)
            assert out["saved_files"] == 0 and docs == [listing, post]
            root = page.query_selector(".write_div")
            assert page.query_selector("#photo").evaluate(_IMAGE_JS, root)["eligible"]
            assert not page.query_selector("#preview").evaluate(_IMAGE_JS, root)["eligible"]
        with closing(open_profiles(path)) as reopened:
            assert last_settings(reopened)["keyword"] == "그림"
            assert preview(reopened, profile, page, now=clock.now)["status"] == "waiting"
            clock.sleep(60)
            second = preview(reopened, profile, page, now=clock.now)
            assert second["detail_pages"] == 0 and docs == [listing, post, listing]
            assert "그림" not in json.dumps(second, ensure_ascii=False)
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
