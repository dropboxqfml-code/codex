import hashlib
import json
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime

import pytest
from test_search_list import browser as browser
from test_windows_candidate_save import CandidatePageView
from test_windows_post_pipeline import fixture_assets, serve_fixtures

from image_monitor import name_trial
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.image_responses import ImageResponse
from image_monitor.native_ui import NativeFocusError, WindowsUI


def test_candidate_sources_and_visible_extension_are_independent():
    src = "https://dcimg3.dcinside.co.kr/viewimage.php?id=gallery&no=token"
    names = name_trial.filename_candidates(
        src,
        ImageResponse(
            "header_name", "header.png", "https://fixture.test/%EA%B7%B8%EB%A6%BC.png", "image/png"
        ),
    )
    assert names == {
        "response_header": "header.png",
        "display_path": "viewimage.png",
        "response_path": "그림.png",
        "image_query_no": "token.png",
    }
    assert name_trial.compare_names("그림.png", names) == ("full_match", ["response_path"])
    assert name_trial.compare_names("그림", names) == ("stem_match", ["response_path"])
    assert name_trial.compare_names("그림.jpg", names) == ("different", [])
    assert name_trial.compare_names("any", {}) == ("no_candidate", [])
    assert name_trial.filename_candidates("https://fixture.test/%2Funsafe.png", None) == {}


class LocalPage(CandidatePageView):
    def __init__(self, page, post_url, origin):
        super().__init__(page, post_url=post_url)
        self.origin = origin

    def goto(self, url, **kwargs):
        assert url == self._post_url
        return self._page.goto(self.origin + "/post", **kwargs)

    @property
    def url(self):
        assert self._page.url == self.origin + "/post"
        return self._post_url


def exercise(
    db, directory, monkeypatch, session, *, mismatch=False, failure=False, after_comparison=None
):
    profile = SearchProfile.parse(DEFAULTS)
    scope = profile.identity()
    post = "https://gall.dcinside.com/board/view/?id=comic_new6&no=17"
    assets = fixture_assets("Image Monitor test")
    with serve_fixtures(assets) as (origin, _):
        with db:
            source = origin + "/render-first.png"
            key = "urlsha256:" + hashlib.sha256(source.encode()).hexdigest()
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
                    5 if mismatch else 4,
                    3,
                    datetime.now(UTC).isoformat(),
                    "chrome",
                    "no_usable_name",
                    None,
                ),
            )

        @contextmanager
        def owned(driver, work_root, name):
            with session as (page, bind):
                yield LocalPage(page, post, origin), bind

        monkeypatch.setattr(name_trial, "reference_browser", owned)
        result = name_trial.run_name_trial(db, profile, None, directory)
        assert result["detail_pages"] == 1 and result["list_pages"] == result["saved_files"] == 0
        if failure:
            assert result["status"] == "name_trial_failed", result
            assert db.execute("SELECT count(*) FROM image_name_checks").fetchone() == (0,)
            return result
        if mismatch:
            assert result["status"] == "reference_changed"
            assert db.execute("SELECT count(*) FROM image_name_checks").fetchone() == (0,)
            return
        assert result["status"] == "name_compared", result
        assert result["matching_methods"] == ["display_path"]
        assert result["comparison"] in {"full_match", "stem_match"}
        assert "render-first" not in json.dumps(result)
        assert summary_ko(result)
        assert db.execute("SELECT dialog_text FROM image_name_checks").fetchone()[0] in {
            "render-first",
            "render-first.png",
        }
        assert (
            name_trial.run_name_trial(db, profile, None, directory)["status"] == "no_recorded_image"
        )

        if after_comparison:
            after_comparison(origin, post, profile, assets)
        return result


@pytest.mark.parametrize("mismatch", [False, True])
def test_name_comparison_and_changed_image(browser, tmp_path, monkeypatch, mismatch):
    from unittest.mock import MagicMock

    with closing(open_profiles(tmp_path / "search.sqlite")) as db, browser.new_context() as context:
        page = context.new_page()
        ui = MagicMock(spec=WindowsUI)
        ui.read_image_name.return_value = "render-first"
        page.add_init_script("document.addEventListener('contextmenu', e => e.preventDefault())")
        exercise(db, tmp_path, monkeypatch, nullcontext((page, lambda: ui)), mismatch=mismatch)
        assert ui.read_image_name.call_count == (0 if mismatch else 1)
        ui.save_dialog.assert_not_called()


def test_unconfirmed_response_keeps_partial_name_evidence():
    src = "https://dcimg3.dcinside.co.kr/viewimage.php?id=gallery&no=token"
    names = name_trial.filename_candidates(src, ImageResponse("unconfirmed_response"))
    assert names == {"display_path_stem": "viewimage", "image_query_no_stem": "token"}
    assert name_trial.compare_names("token.jpg", names) == ("stem_match", ["image_query_no_stem"])
    assert name_trial.compare_names("token", names) == ("stem_match", ["image_query_no_stem"])
    assert name_trial.compare_names("other.png", names) == ("different", [])
    assert name_trial.compare_names("token.png", names | {"response_path": "token.png"}) == (
        "full_match",
        ["response_path"],
    )


@pytest.mark.parametrize("scenario", ["recover", "timeout", "after_click", "lost_again"])
def test_focus_loss_during_name_read(browser, tmp_path, monkeypatch, scenario):
    from unittest.mock import MagicMock

    with closing(open_profiles(tmp_path / "search.sqlite")) as db, browser.new_context() as context:
        page = context.new_page()
        page.add_init_script("document.addEventListener('contextmenu', e => e.preventDefault())")
        ui = MagicMock(spec=WindowsUI)
        ui.read_image_name.return_value = "render-first.png"
        original = name_trial.read_body_image_name
        attempts = []
        prompts = []

        def read(page, ui, **options):
            attempts.append(1)
            if len(attempts) == 1 or scenario == "lost_again":
                ui.stage = "context_menu" if scenario == "after_click" else "image_load"
                raise NativeFocusError("simulated loss at the recorded stage")
            return original(page, ui, **options)

        def click(_):
            button = page.get_by_role("button", name="파일명 비교 계속")
            prompts.append(1)
            button.click()

        monkeypatch.setattr(name_trial, "read_body_image_name", read)
        monkeypatch.setattr(page, "wait_for_timeout", click)
        if scenario == "timeout":

            def expire(*_, **kwargs):
                raise NativeFocusError("expired")

            monkeypatch.setattr(name_trial, "wait_for_foreground_click", expire)
        result = exercise(
            db,
            tmp_path,
            monkeypatch,
            nullcontext((page, lambda: ui)),
            failure=scenario != "recover",
        )
        if scenario == "after_click":
            assert len(attempts) == 1 and not prompts and "focus_resume" not in result
        elif scenario == "timeout":
            assert len(attempts) == 1 and result["focus_resume"] == "timed_out"
        else:
            assert len(attempts) == 2 and prompts == [1] and result["focus_resume"] == "resumed"
        assert ui.read_image_name.call_count == int(scenario == "recover")
        ui.save_dialog.assert_not_called()
