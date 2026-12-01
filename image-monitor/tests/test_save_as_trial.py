import hashlib
from urllib.request import urlopen

import pytest
from test_search_list import browser as browser

from image_monitor.save_as_trial import compare_selected, fixture_server, save_background


@pytest.mark.parametrize("difference", ["none", "name", "bytes"])
def test_comparison_reads_both_files_from_disk(browser, tmp_path, difference):
    with fixture_server() as origin, browser.new_context() as context:
        page = context.new_page()
        background = save_background(page, origin, tmp_path)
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
