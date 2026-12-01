import hashlib
import json
from contextlib import contextmanager, nullcontext
from urllib.request import urlopen

import pytest
from test_search_list import browser as browser

from image_monitor import save_as_trial
from image_monitor.save_as_trial import compare_selected, fixture_server, save_background


@pytest.mark.parametrize("difference", ["none", "name", "bytes"])
@pytest.mark.parametrize("kind", ["chrome", "edge"])
def test_comparison_reads_both_files_from_disk(browser, tmp_path, difference, kind):
    with fixture_server(kind) as origin, browser.new_context() as context:
        page = context.new_page()
        background, counts = save_background(page, origin, tmp_path, kind)
        assert counts == {"body_saved": 2}
        assert (
            page.title() == ("Microsoft Edge" if kind == "edge" else "Chrome") + " 저장 파일 비교"
        )
        inputs = page.locator('input[type="file"]')
        button = page.get_by_role("button", name="두 파일 비교")
        assert button.is_disabled()
        names = ["산 그림.png", "Evening Moon.jpg"]
        expected = []
        for index, (name, leaf) in enumerate(
            zip(names, ["landscape.png", "moon.jpg"], strict=True)
        ):
            with urlopen(f"{origin}/body/{leaf}", timeout=5) as response:
                data = response.read()
            if difference == "bytes" and index == 1:
                data += b"changed file"
            expected.append(hashlib.sha256(data).hexdigest())
            if difference == "name" and index == 0:
                name = "산 그림 (1).png"
            copy = tmp_path / name
            copy.write_bytes(data)
            inputs.nth(index).set_input_files(copy)
        button.click()
        assert page.evaluate("window.compareRequested")
        rows = compare_selected(page, background)
        assert [r["background_name"] for r in rows] == names
        assert [r["format"] for r in rows] == ["PNG", "JPEG"]
        assert [r["native_sha256"] for r in rows] == expected
        assert [r["filename_match"] for r in rows] == [difference != "name", True]
        assert [r["sha256_match"] for r in rows] == [True, difference != "bytes"]


@pytest.mark.parametrize("missing", [False, True])
def test_edge_entrypoint_reopens_after_manual_compare(browser, monkeypatch, capsys, missing):
    launches = []

    @contextmanager
    def open_page(driver, root, kind):
        nonlocal first
        launches.append(kind)
        with browser.new_context() as ctx:
            page = ctx.new_page()
            if len(launches) == 1:
                wait = page.wait_for_function

                def select_comparison_files(*args, **kwargs):
                    for index, name in enumerate(("산 그림.png", "Evening Moon.jpg")):
                        (file,) = root.rglob(name)
                        page.locator('input[type="file"]').nth(index).set_input_files(file)
                    page.get_by_role("button", name="두 파일 비교").click()
                    return wait(*args, **kwargs)

                monkeypatch.setattr(page, "wait_for_function", select_comparison_files)
            else:
                assert first.is_closed()
                if missing:
                    (saved,) = root.rglob("산 그림.png")
                    saved.unlink()
            if len(launches) == 1:
                first = page
            yield page, None

    first = None
    monkeypatch.setattr(save_as_trial, "isolated_browser", open_page)
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: nullcontext(None))
    assert save_as_trial.main(["--browser", "edge"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert launches == ["edge", "edge"]
    assert report["browser"] == "edge" and report["native_match"]
    assert report["status"] == ("different" if missing else "match")
    assert report["restart"]["verified_existing_files"] == (1 if missing else 2)
    assert report["restart"]["new_files"] == int(missing)
    if not missing:
        assert report["restart"]["files_unchanged"]
