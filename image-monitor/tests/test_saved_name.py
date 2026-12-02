import hashlib
import json
from contextlib import closing, contextmanager, nullcontext
from unittest.mock import MagicMock

import pytest
from test_configured_search import Clock
from test_name_trial import LocalPage
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets, serve_fixtures

from image_monitor import name_trial
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.native_ui import WindowsUI
from image_monitor.recorded_save import collect_images, compare_saved_file


def add_saved_reference(db, scope, post_id, observed, *, order=1):
    key = f"image-{post_id}-{order}"
    url = f"https://gall.dcinside.com/board/view/?id=comic_new6&no={post_id}"
    with db:
        db.execute(
            "INSERT OR IGNORE INTO inspected_posts VALUES (?,?,?,?,?)",
            (scope, post_id, observed, "in_range", 2),
        )
        db.execute(
            "INSERT INTO search_body_images VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                scope,
                post_id,
                key,
                url,
                order,
                "https://fixture.test/image.png",
                4,
                3,
                observed,
                "chrome",
                "header_name",
                "image.png",
            ),
        )
        db.execute(
            "INSERT INTO image_collection_results VALUES (?,?,?,?,?,NULL)",
            (scope, post_id, key, "chrome", "body_saved"),
        )
    return url


def exercise_saved_name(
    tmp_path,
    monkeypatch,
    session,
    *,
    current_header=None,
    fallback=False,
    revision=False,
    stored_name="render-first.png",
):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    scope = profile.identity()
    post = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    assets = fixture_assets("Image Monitor test")
    data = assets["/render-first.png"][1]
    leaf = stored_name
    with serve_fixtures(assets) as (origin, hits), closing(open_profiles(tmp_path / "db")) as db:
        source = origin + "/render-first.png"
        key = "urlsha256:" + hashlib.sha256(source.encode()).hexdigest()
        image = dict(
            body_order=1, display_url=source, stable_key=key, natural_width=4, natural_height=3
        )
        records = {}
        if revision:
            slot = tmp_path / "saved-images" / "normal-comic_new6" / "post-17" / "image-1"
            slot.mkdir(parents=True)
            (slot / leaf).write_bytes(data + b"old")
        outcomes = collect_images(
            profile,
            "17",
            [image],
            lambda _: (data, leaf),
            tmp_path,
            {"saved_files": 0},
            file_records=records,
        )
        assert outcomes == {key: "body_saved"}
        with db:
            if revision:
                db.execute(
                    "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
                    (scope, "17", key, "chrome", *records[key]),
                )
            db.execute(
                "INSERT INTO inspected_posts VALUES (?,?,?,?,?)",
                (scope, "17", "2026-11-14T10:20:30+09:00", "in_range", 1),
            )
            db.execute(
                "INSERT INTO search_body_images VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    scope,
                    "17",
                    key,
                    post,
                    1,
                    source,
                    4,
                    3,
                    clock.now().isoformat(),
                    "chrome",
                    "header_name",
                    leaf,
                ),
            )
        assert name_trial.run_name_trial(db, profile, None, tmp_path, saved_file=True)[
            "status"
        ] == ("no_saved_reference")
        with db:
            db.execute(
                "INSERT INTO image_collection_results VALUES (?,?,?,?,?,NULL)",
                (scope, "17", key, "chrome", outcomes[key]),
            )

        class ReferencePage(LocalPage):
            def goto(self, url, **kwargs):
                if url == post:
                    return super().goto(url, **kwargs)
                return self._page.goto(url, **kwargs)

        if fallback:
            unavailable = add_saved_reference(db, scope, "18", "2026-11-30", order=1)
            add_saved_reference(db, scope, "18", "2026-11-30", order=2)

        @contextmanager
        def owned(*_):
            with session as (page, bind):
                if current_header:
                    page.route(
                        source,
                        lambda route: route.fulfill(
                            content_type="image/png",
                            body=data,
                            headers={"Content-Disposition": f'inline; filename="{current_header}"'},
                        ),
                    )
                if fallback:

                    def missing(route):
                        if fallback == "notice":
                            route.fulfill(
                                content_type="text/html; charset=utf-8",
                                body="<main>삭제된 게시물입니다.</main>",
                            )
                        else:
                            route.fulfill(status=404, body="gone")

                    page.route(unavailable, missing)
                yield ReferencePage(page, post, origin), bind

        monkeypatch.setattr(name_trial, "reference_browser", owned)
        result = name_trial.run_name_trial(
            db, profile, None, tmp_path, saved_file=True, now=clock.now, sleep=clock.sleep
        )
        assert result["status"] == "saved_name_checked", {
            key: result.get(key)
            for key in ("stage", "native_stage", "error_type", "focus_stop_reason")
        }
        assert result["missing_reference_statuses"] == ([404] if fallback == "404" else [])
        assert result["deleted_reference_notices"] == int(fallback == "notice")
        if fallback:
            assert result["startup_wait_seconds"] == 60
            assert db.execute("SELECT post FROM saved_reference_holds").fetchall() == [("18",)]
            assert "보류한 글 1건" in summary_ko(result)
        assert result["detail_pages"] == hits.count("/post") == 1
        assert result["list_pages"] == result["saved_files"] == 0
        current = (
            "unavailable"
            if current_header is None
            else ("match" if current_header == leaf else "different")
        )
        assert result["response_name_comparisons"] == {
            "recorded_to_disk": "match",
            "current_to_disk": current,
            "recorded_to_current": current,
        }
        assert leaf not in json.dumps(result) and "수집 당시" in summary_ko(result)
        assert db.execute("SELECT count(*) FROM image_name_checks").fetchone()[0] == 0
        files = [p for p in (tmp_path / "saved-images").rglob("*") if p.is_file()]
        if revision:
            assert len(files) == 2 and (slot / leaf).read_bytes() == data + b"old"
            assert (slot / records[key][1]).read_bytes() == data
        else:
            assert len(files) == 1 and files[0].name == leaf and files[0].read_bytes() == data
        return result["saved_name_comparison"]


@pytest.mark.parametrize("header", [None, "render-first.png", "render-first.PNG"])
def test_compare_actual_collected_name_against_dialog(browser, tmp_path, monkeypatch, header):
    with browser.new_context() as ctx:
        page = ctx.new_page()
        page.add_init_script("document.addEventListener('contextmenu', e=>e.preventDefault())")
        ui = MagicMock(spec=WindowsUI)
        ui.read_image_name.return_value = "different.png"
        assert (
            exercise_saved_name(
                tmp_path,
                monkeypatch,
                nullcontext((page, lambda: ui)),
                current_header=header,
                fallback={None: False, "render-first.PNG": "notice", "render-first.png": "404"}[
                    header
                ],
            )
            == "different"
        )
        ui.read_image_name.assert_called_once()
        ui.save_dialog.assert_not_called()


@pytest.mark.parametrize(
    "suggested,expected",
    [
        ("사진.v2.PNG", "full_match"),
        ("사진.v2", "stem_match"),
        ("사진.v2.png", "different"),
    ],
)
def test_disk_comparison_requires_exact_bytes_and_one_image(tmp_path, suggested, expected):
    data = fixture_assets("trial")["/render-first.png"][1]
    path = tmp_path / "사진.v2.PNG"
    assert compare_saved_file(tmp_path, data, suggested)["status"] == "saved_file_missing"
    path.write_bytes(data)
    result = compare_saved_file(
        tmp_path, data, suggested, recorded_header=None, current_header=path.name
    )
    assert result["saved_name_comparison"] == expected
    assert result["response_name_comparisons"] == {
        "recorded_to_disk": "unavailable",
        "current_to_disk": "match",
        "recorded_to_current": "unavailable",
    }
    assert compare_saved_file(tmp_path, data + b"x", suggested) == {"status": "saved_bytes_changed"}
    (tmp_path / "second.png").write_bytes(data)
    assert compare_saved_file(tmp_path, data, suggested) == {"status": "saved_file_ambiguous"}


@pytest.mark.parametrize("scenario", ["missing", "cancel", "redirect", "retry_after", "forbidden"])
def test_missing_saved_references_are_bounded_and_resumable(
    browser, tmp_path, monkeypatch, scenario, capsys
):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS)
    path = tmp_path / "db"
    with closing(open_profiles(path)) as db:
        urls = [
            add_saved_reference(db, profile.identity(), str(n), f"2026-11-{n}")
            for n in range(17, 21)
        ]
    opened = []
    launches = []
    with serve_fixtures({}) as (origin, _), browser.new_context() as context:

        def respond(route):
            url = route.request.url
            opened.append(url)
            if scenario == "redirect" and url in urls:
                route.fulfill(status=302, headers={"Location": origin + "/missing"}, body="")
            elif scenario == "retry_after":
                route.fulfill(status=404, headers={"Retry-After": "300"}, body="gone")
            else:
                route.fulfill(status=403 if scenario == "forbidden" else 410, body="gone")

        context.route("https://**/*", respond)

        @contextmanager
        def owned(*_):
            page = context.new_page()
            launches.append(1)
            try:
                yield page, lambda: pytest.fail("Unavailable post must not open a dialog")
            finally:
                page.close()

        monkeypatch.setattr(name_trial, "reference_browser", owned)

        def wait(seconds):
            if scenario == "cancel":
                tab = context.pages[-1]
                assert "1건을 건너뛰었습니다" in tab.locator("#progress").inner_text()
                assert "2/3번째 글을 60초 뒤" in tab.locator("#progress").inner_text()
                tab.get_by_role("button", name="대조 중지").click()
            clock.sleep(seconds)

        def run():
            with closing(open_profiles(path)) as db:
                return name_trial.run_name_trial(
                    db, profile, None, tmp_path, saved_file=True, now=clock.now, sleep=wait
                )

        first = run()
        assert first["detail_pages"] == first["saved_files"] == first["list_pages"] == 0
        if scenario == "cancel":
            assert first["status"] == "cancelled" and opened == [urls[-1]]
            assert first["missing_reference_statuses"] == [410]
            progress = capsys.readouterr().err
            assert "HTTP 410 확인" in progress and "2/3번째 글 요청까지 60초" in progress
            assert not any(url in progress for url in urls)
        elif scenario == "missing":
            assert first["status"] == "saved_reference_limit"
            assert first["missing_reference_statuses"] == [410] * 3
            assert opened == urls[:0:-1] and launches == [1]
            assert run()["missing_reference_statuses"] == [410]
            assert run()["status"] == "saved_references_deferred"
            assert opened == urls[::-1] and launches == [1, 1]
            clock.sleep(86400)
            assert run()["missing_reference_statuses"] == [410] * 3
            assert opened[4:] == urls[:0:-1]
        else:
            assert first["status"] == ("server_wait" if scenario == "retry_after" else "http_error")
            assert first["missing_reference_statuses"] == []
            assert [url for url in opened if url in urls] == [urls[-1]]
            with closing(open_profiles(path)) as db:
                assert db.execute("SELECT count(*) FROM saved_reference_holds").fetchone() == (0,)
