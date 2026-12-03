"""Check the acceptance result using actual pytest runs and the Windows launcher."""

import os
import re
import shutil
import subprocess
import sys

import pytest
from test_monitor_diagnosis_cli import launcher_after_setup
from test_monitor_save_cmd import PROJECT, WINDOWS, copy_launcher, run_cmd

RUNNER = PROJECT / "scripts" / "period_acceptance.py"
FIXTURE = """import pytest

@pytest.mark.parametrize('n', range(76))
def test_pass(n):
    assert n >= 0

def test_fail():
    print('76 passed')
    assert False

def test_skip():
    pytest.skip('no browser')

@pytest.mark.xfail(reason='known failure')
def test_expected_failure():
    assert False

@pytest.fixture
def broken_teardown():
    yield
    raise RuntimeError('teardown failed')

def test_teardown(broken_teardown):
    pass
"""


@pytest.mark.parametrize(
    ("selectors", "code", "counts"),
    [
        (["::test_pass"], 0, "76/76 passed"),
        (["::test_pass[0]"], 0, "1/1 passed"),
        (["::test_fail"], 1, "0/1 passed"),
        (["::test_pass[0]", "::test_skip"], 1, "1/2 passed, 1 skipped"),
        (["::test_skip"], 1, "0/1 passed, 1 skipped"),
        (["::test_expected_failure"], 1, "0/1 passed"),
        (["::test_teardown"], 1, "0/1 passed"),
        (["::test_pass[0]", "--collect-only"], 1, "0/1 passed"),
        (
            ["::test_pass[0]", "::test_fail", "-k", "test_pass"],
            1,
            "1/1 passed, 0 skipped, 1 deselected",
        ),
        (["::no_such_test"], 4, "0/0 passed"),
    ],
)
def test_period_verdict(tmp_path, selectors, code, counts):
    target = tmp_path / "test_fixture.py"
    target.write_text(FIXTURE, encoding="ascii")
    args = [str(target) + arg if arg.startswith("::") else arg for arg in selectors]
    result = subprocess.run(
        [sys.executable, str(RUNNER), "-q", *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == code, result.stdout + result.stderr
    assert counts in result.stdout.splitlines()[-1]


def test_skipped_module_alongside_passing_test(tmp_path):
    (tmp_path / "test_a.py").write_text("def test_pass(): pass", encoding="ascii")
    (tmp_path / "test_b.py").write_text(
        "import pytest; pytest.skip('unavailable', allow_module_level=True)", encoding="ascii"
    )
    result = subprocess.run(
        [sys.executable, str(RUNNER), "-q", "."],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "1/1 passed, 1 skipped" in result.stdout.splitlines()[-1]


@WINDOWS
@pytest.mark.parametrize(
    ("selector", "code"), [("test_pass", 0), ("test_fail", 1), ("test_skip", 1)]
)
@pytest.mark.parametrize("partial", [False, True], ids=["period", "partial"])
def test_period_cmd_verdict(tmp_path, selector, code, partial):
    mode = "partial_recovery" if partial else "period_resume"
    label = "Partial recovery" if partial else "Period"
    option = " --partial-recovery" if partial else ""
    dispatch = f'if "%{mode.upper()}%"=="1" goto start_{mode}'
    central = launcher_after_setup(dispatch)
    # Keep the shipped wrapper, runner, exit handling and TXT. Use a small local suite.
    invocation = re.compile(
        r'^"%UV_EXE%" .*?python scripts\\period_acceptance\.py'
        + re.escape(option)
        + r" -v -s (tests/[^\n]+?) (?=>>)",
        re.MULTILINE,
    )
    command = rf'"%FIXTURE_PYTHON%" scripts\period_acceptance.py{option} -v -s'
    central, changed = invocation.subn(lambda _: f"{command} test_fixture.py::{selector} ", central)
    assert changed == 1
    folder = tmp_path / "period trial with spaces"
    copy_launcher(folder, central)
    (folder / "scripts").mkdir()
    shutil.copy2(RUNNER, folder / "scripts")
    wrapper = folder / ("TEST_PARTIAL_IMAGE_RECOVERY.cmd" if partial else "TEST_PERIOD_RESUME.cmd")
    shutil.copy2(PROJECT / wrapper.name, wrapper)
    (folder / "test_fixture.py").write_text(FIXTURE, encoding="ascii")
    result = run_cmd(wrapper, [], environment=os.environ | {"FIXTURE_PYTHON": sys.executable})
    assert result.returncode == code, result.stdout + result.stderr
    [log] = folder.glob("WINDOWS_TEST_RESULT-*.txt")
    lines = log.read_text("utf-8").splitlines()
    assert f"{label} acceptance exit code: {code}" in lines
    verdict = "STOPPED - " if code else ""
    token = "PARTIAL_IMAGE_RECOVERY" if partial else "PERIOD_VISIBLE_IMAGE_DECODE"
    assert lines[-1] == f"RESULT: {verdict}{token}"
    assert result.stdout.splitlines().count(f'OPEN_RESULT="{log}"') == 1
