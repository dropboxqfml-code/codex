"""Run the period acceptance suite and require every selected case to pass."""

import sys

import pytest


class AcceptanceResults:
    def __init__(self):
        self.collected = 0
        self.passed_calls = set()
        self.passed = 0
        self.skipped = 0
        self.deselected = 0

    def pytest_collection_finish(self, session):
        self.collected = len(session.items)

    def pytest_deselected(self, items):
        self.deselected += len(items)

    def pytest_collectreport(self, report):
        if report.skipped:
            self.skipped += 1

    def pytest_runtest_logreport(self, report):
        if report.skipped:
            self.skipped += 1
        elif report.when == "call" and report.passed and not hasattr(report, "wasxfail"):
            self.passed_calls.add(report.nodeid)
        if report.when == "teardown" and report.nodeid in self.passed_calls:
            self.passed_calls.remove(report.nodeid)
            if report.passed:
                self.passed += 1


def main(args):
    label = "Period"
    if args[:1] == ["--partial-recovery"]:
        label = "Partial recovery"
        args = args[1:]
    results = AcceptanceResults()
    code = pytest.main(args, plugins=[results])
    print(
        f"{label} acceptance: {results.passed}/{results.collected} passed, "
        f"{results.skipped} skipped, {results.deselected} deselected"
    )
    if code != pytest.ExitCode.OK:
        return code
    if not results.collected or results.passed != results.collected:
        return pytest.ExitCode.TESTS_FAILED
    if results.skipped or results.deselected:
        return pytest.ExitCode.TESTS_FAILED
    return pytest.ExitCode.OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
