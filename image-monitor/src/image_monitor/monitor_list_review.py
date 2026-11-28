"""Explain a stopped list check from its own local scan and final Chrome report."""

import sqlite3
from pathlib import Path

from image_monitor.artifact_files import _plain_path
from image_monitor.candidate_finish import CandidateFinishError, _read_json, _same_json, _uuid
from image_monitor.candidate_save_selection import _database_path
from image_monitor.list_inspection_failure import inspection_page_numbers, public_inspection_failure
from image_monitor.monitor_diagnosis import MAX_DIAGNOSIS_BYTES
from image_monitor.monitor_gap_report import public_recovery_pages
from image_monitor.monitor_order_replay import build_order_replay
from image_monitor.queue import QueueStore
from image_monitor.search_list import MAX_ROWS
from image_monitor.watch_diagnosis import (
    _TRANSPORT,
    _TRANSPORT_ERRORS,
    DIAGNOSIS_REASONS,
    PLANNER_ISSUES,
    _public_page,
    date_cell_diagnosis,
    title_link_diagnosis,
)
from image_monitor.watch_images_check import _read_mode, _UnstableDatabase
from image_monitor.watch_lock import watch_list_lock
from image_monitor.watch_planner import WatchPlanError, _list_url, _page, _scope, page_order_issue
from image_monitor.watch_runtime import (
    DEFAULT_SCOPE,
    PARTIAL_COVERAGE_GAPS,
    _control,
    _cycle_summary,
    _stored_time,
    confirmed_monitor_scan,
)
from image_monitor.watch_store import _SCOPE_WHERE, MAX_MONITOR_SCAN_PAGES, MONITOR_SCOPE, _record

_STAGES = frozenset(
    """preflight baseline_check cursor_check browser_scan browser_close watch_result
    receipt_check scan_record route_check transport_check planner_check candidate_check
    partial_check queue_check stored_scan""".split()
)
_WATCH_STATUS = {"watch_test_completed", "watch_test_partial", "watch_test_failed"}
_WATCH_STAGE = {
    "eligibility_check",
    "list_observation",
    "persist_scan",
    "complete",
    "waiting_between_cycles",
    "blocked",
}
_ERROR_TYPES = {
    "Error",
    "TimeoutError",
    "ConnectionError",
    "HTTPStatusError",
    "HTTPError",
    "DCSnapshotError",
    "WatchBrowserError",
    "WatchPlanError",
    "QueueError",
    "ValueError",
    "OSError",
    "PermissionError",
    "RuntimeError",
    "NativeUIError",
}
_GAPS = (
    DIAGNOSIS_REASONS
    | PARTIAL_COVERAGE_GAPS
    | {
        "list_navigation_unverified",
        "historical_source_unverified",
        "empty_baseline_requires_end",
        "pagination_cycle",
        "max_pages",
    }
)
_SCOPE_FIELDS = ("watch_name", "gallery_type", "gallery_id", "keyword", "search_type")
_UNAVAILABLE = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
    RecursionError,
    sqlite3.Error,
    CandidateFinishError,
    _UnstableDatabase,
)


_ORDER_ISSUES = {"duplicate_on_page", "increase_on_page", "increase_across_pages"}


def _observed_order_check(pages, scan):
    seen = {}
    last_id = None
    for visit, raw_page in enumerate(pages, start=1):
        page = _page(
            raw_page, _scope(MONITOR_SCOPE), _stored_time(scan["observed_at"]), "site_verified"
        )
        if not page["rows_complete"]:
            return None
        issue, last_id = page_order_issue(page["rows"], seen, last_id)
        if issue:
            if visit == len(pages):
                order = {"visit": visit, "page": page["page"], "issue": issue}
                if visit == 1 and issue == "increase_on_page":
                    ids = [int(row["post_id"]) for row in page["rows"]]
                    order["adjacent_increases"] = sum(
                        a < b for a, b in zip(ids, ids[1:], strict=False)
                    )
                return order
            return None
        seen.update((row["post_id"], row["canonical_url"]) for row in page["rows"])
    return None


def public_list_review(value):
    """Allow only bounded labels/counts when a review is displayed or reloaded."""
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("stage"), str)
        or value["stage"] not in _STAGES
    ):
        return None
    result = {"stage": value["stage"]}
    if value.get("evidence") == "worker_report":
        watch_stage = value.get("watch_stage")
        if (
            value["stage"] == "watch_result"
            and value.get("watch_status") == "watch_test_failed"
            and isinstance(watch_stage, str)
            and watch_stage in _WATCH_STAGE
        ):
            result.update(
                evidence="worker_report", watch_status="watch_test_failed", watch_stage=watch_stage
            )
            error = value.get("error_type")
            if isinstance(error, str) and error in _ERROR_TYPES:
                result["error_type"] = error
        return result
    if value.get("evidence") != "committed_scan":
        return result
    result["evidence"] = "committed_scan"
    for field, allowed in (
        ("watch_status", _WATCH_STATUS),
        ("watch_stage", _WATCH_STAGE),
        ("transport", _TRANSPORT),
        ("error_type", _ERROR_TYPES),
        ("error_code", _TRANSPORT_ERRORS),
        ("gap_reason", _GAPS),
        ("planner_issue", PLANNER_ISSUES),
    ):
        item = value.get(field)
        if isinstance(item, str) and item in allowed:
            result[field] = item
    http = value.get("http_status")
    if type(http) is int and 100 <= http <= 599:
        result["http_status"] = http
    numbers = public_recovery_pages(value.get("visited_page_numbers"))
    if numbers is not None:
        result["visited_page_numbers"] = numbers
    pages = value.get("pages")
    if isinstance(pages, list) and len(pages) <= MAX_MONITOR_SCAN_PAGES:
        result["pages"] = []
        for index, page in enumerate(pages):
            if not isinstance(page, dict):
                return {"stage": value["stage"]}
            number = numbers[index] if numbers and index < len(numbers) else None
            fields = _public_page(page, number)
            result["pages"].append(
                {
                    key: fields[key]
                    for key in (
                        "page",
                        "status",
                        "layout_status",
                        "profile_issue",
                        "ordinary_rows",
                        "excluded_rows",
                        "unsafe_exclusions",
                        "date_cells",
                        "date_cell_mismatches",
                        "title_link_mismatches",
                    )
                    if fields.get(key) is not None
                }
            )
    order = value.get("order_check")
    if (
        result.get("gap_reason") == "order_unverified"
        and result.get("watch_status") == "watch_test_partial"
        and result.get("transport") == "observed"
        and 200 <= result.get("http_status", 0) < 300
        and numbers
        and len(result.get("pages", [])) == len(numbers)
        and all(
            p.get("page") == n and p.get("layout_status") == "site_verified"
            for p, n in zip(result["pages"], numbers, strict=True)
        )
        and isinstance(order, dict)
        and isinstance(order.get("issue"), str)
        and order["issue"] in _ORDER_ISSUES
        and type(order.get("visit")) is int
        and order["visit"] == len(numbers)
        and type(order.get("page")) is int
        and order["page"] == numbers[-1]
        and (order["issue"] != "increase_across_pages" or len(numbers) >= 2)
    ):
        result["order_check"] = {k: order[k] for k in ("visit", "page", "issue")}
        added = value.get("committed_new_candidates")
        if type(added) is int and 0 <= added <= MAX_ROWS * len(numbers):
            result["committed_new_candidates"] = added
        counts = value.get("order_page_discovery")
        ordinary = result["pages"][-1].get("ordinary_rows")
        if isinstance(counts, dict) and type(ordinary) is int and type(added) is int:
            eligible, fresh = counts.get("eligible"), counts.get("new")
            if (
                type(eligible) is int
                and type(fresh) is int
                and 0 <= fresh <= eligible <= ordinary
                and fresh <= added
            ):
                result["order_page_discovery"] = {"eligible": eligible, "new": fresh}
        increases = order.get("adjacent_increases")
        total = result["pages"][-1].get("ordinary_rows")
        if (
            order["visit"] == 1
            and order["issue"] == "increase_on_page"
            and type(total) is int
            and type(increases) is int
            and 1 <= increases < total
        ):
            result["order_check"]["adjacent_increases"] = increases
    snapshots = value.get("snapshot_page_numbers")
    if (
        numbers
        and isinstance(pages, list)
        and len(pages) + 1 == len(numbers)
        and result.get("watch_status") == "watch_test_failed"
        and result.get("transport") == "inspection_error"
        and result.get("error_type") == "DCSnapshotError"
        and 200 <= result.get("http_status", 0) < 300
        and isinstance(snapshots, list)
        and len(snapshots) == len(pages)
        and all(type(number) is int for number in snapshots)
        and snapshots == numbers[:-1]
        and type(value.get("failed_page")) is int
        and value["failed_page"] == numbers[-1]
        and type(value.get("failed_visit")) is int
        and value["failed_visit"] == len(numbers)
        and all(
            isinstance(page, dict) and type(page.get("page")) is int and page["page"] == number
            for page, number in zip(pages, numbers, strict=False)
        )
    ):
        result.update(
            failed_page=numbers[-1], failed_visit=len(numbers), snapshot_page_numbers=numbers[:-1]
        )
        failure = public_inspection_failure(value.get("inspection_failure"))
        if failure and failure["visit"] == len(numbers) and failure["page"] == numbers[-1]:
            result["inspection_failure"] = failure
    return result


def _route_numbers(outcome):
    visits = outcome["navigation"]
    expected = _scope(MONITOR_SCOPE)
    try:
        numbers = [_list_url(visit["url"], expected)["page"] for visit in visits]
        for page, visit in zip(outcome["pages"], visits, strict=False):
            if page.get("url") != visit.get("url"):
                return None
        return public_recovery_pages(numbers)
    except (KeyError, TypeError, WatchPlanError):
        return None


def _bound_review(database, queue, scan, raw, stage):
    result = scan["result"]
    control = _control({"latest_scan": scan})
    run_id = control.get("monitor_run_id")
    if (
        tuple(scan.get(k) for k in _SCOPE_FIELDS) != MONITOR_SCOPE.key()
        or not _uuid(run_id)
        or not _uuid(scan.get("scan_id"))
        or type(scan["generation"]) is not int
        or scan["generation"] < 1
        or result.get("complete") is not scan["complete"]
        or result.get("gap_reason") != scan["gap_reason"]
        or _stored_time(result["observed_at"]) != _stored_time(scan["observed_at"])
        or _stored_time(scan["observed_at"]) > _stored_time(control["finished_at"])
    ):
        return None
    if scan["generation"] > 1:
        parent = queue.connection.execute(
            "SELECT json_extract(result_json,'$.control.next_eligible_at') FROM watch_scans "
            f"WHERE {_SCOPE_WHERE} AND generation=?",
            (*MONITOR_SCOPE.key(), scan["generation"] - 1),
        ).fetchone()
        if parent is None or _stored_time(scan["observed_at"]) < _stored_time(parent[0]):
            return None
    path = database.parent / "runs" / run_id / "report.json"
    report = _read_json(path)
    if raw is not None and not _same_json(raw, report):
        return None
    status = report.get("status")
    if (
        not _same_json(report.get("schema_version"), 1)
        or report.get("mode") != "bounded_live_list_discovery"
        or report.get("discovery_only") is not True
        or report.get("browser") != "chrome"
        or report.get("browser_closed") is not True
        or not isinstance(report.get("report_path"), str)
        or Path(report["report_path"]) != path
        or not isinstance(status, str)
        or status not in _WATCH_STATUS
        or not _same_json(report.get("cycles_requested"), 1)
        or not _same_json(report.get("cycles_completed"), 1)
        or not _same_json(report.get("interval_seconds"), control["interval_seconds"])
        or _stored_time(report["next_eligible_at_local"])
        != _stored_time(control["next_eligible_at"])
    ):
        return None
    # Failed alpha.12 reports have no coverage receipt. Their run-specific final
    # report still records the committed generation, full cycle summary and deadline.
    if scan["complete"] or "closed_monitor_scan" in report:
        if not confirmed_monitor_scan(database, scan, expected_report=report):
            return None
    elif (
        status not in {"watch_test_partial", "watch_test_failed"}
        or report.get("reason") != scan["gap_reason"]
    ):
        return None
    if (
        raw is None
        and status == "watch_test_partial"
        and report.get("recent_pages_verified") is True
    ):
        return None
    outcome = result["private_observation"]
    pages, visits = outcome["pages"], outcome["navigation"]
    if (
        not isinstance(pages, list)
        or not isinstance(visits, list)
        or not len(pages) <= len(visits) <= MAX_MONITOR_SCAN_PAGES
        or control.get("transport_status") != outcome.get("status")
        or not _same_json(control.get("http_status"), outcome.get("http_status"))
    ):
        return None
    if status == "watch_test_failed" and (
        outcome.get("status") not in {"network_error", "http_error", "inspection_error"}
        or not _same_json(report.get("error_type"), outcome.get("error_type"))
    ):
        return None
    if not scan["complete"]:
        gap = queue.connection.execute(
            f"SELECT 1 FROM watch_gaps WHERE {_SCOPE_WHERE} "
            "AND scan_id=? AND generation=? AND observed_at=? AND reason=?",
            (
                *MONITOR_SCOPE.key(),
                scan["scan_id"],
                scan["generation"],
                scan["observed_at"],
                scan["gap_reason"],
            ),
        ).fetchone()
        if gap is None:
            return None
    added = queue.connection.execute(
        "SELECT count(*) FROM watch_candidates WHERE first_scan_id=?", (scan["scan_id"],)
    ).fetchone()[0]
    baseline_created = (
        scan["complete"]
        and queue.connection.execute(
            f"SELECT 1 FROM watch_scans WHERE {_SCOPE_WHERE} "
            "AND generation<? AND complete=1 LIMIT 1",
            (*MONITOR_SCOPE.key(), scan["generation"]),
        ).fetchone()
        is None
    )
    summary = _cycle_summary(
        outcome,
        {
            "complete": scan["complete"],
            "gap_reason": scan["gap_reason"],
            "scan_result": result,
            "baseline": {} if baseline_created else None,
        },
        {"generation": scan["generation"], "candidates_added": added},
        follow_up_page_limit=control.get("follow_up_page_limit"),
    )
    if not _same_json(report.get("cycles"), [summary]) or not _same_json(
        report.get("new_candidates"), added
    ):
        return None
    numbers = inspection_page_numbers(outcome)
    position = {}
    if numbers is None:
        numbers = _route_numbers(outcome)
    elif summary.get("recovery_page_numbers", numbers) == numbers:
        # All visits returned headers, but the final visit has no DOM snapshot.
        position.update(
            failed_visit=len(numbers), failed_page=numbers[-1], snapshot_page_numbers=numbers[:-1]
        )
        if "inspection_failure" in summary:
            position["inspection_failure"] = summary["inspection_failure"]
    if scan["gap_reason"] == "order_unverified" and numbers and len(numbers) == len(pages):
        try:
            position["order_check"] = _observed_order_check(pages, scan)
            if position["order_check"] and "order_page_candidates" in summary:
                ids = {
                    row["post_id"]
                    for row in result["observations"]
                    if row["role"] == "order_candidate" and row["page"] == numbers[-1]
                }
                if len(ids) == summary["order_page_candidates"] and len(ids) <= MAX_ROWS:
                    fresh = queue.connection.execute(
                        "SELECT post_id FROM watch_candidates WHERE first_scan_id=?",
                        (scan["scan_id"],),
                    )
                    position["order_page_discovery"] = {
                        "eligible": len(ids),
                        "new": sum(row[0] in ids for row in fresh),
                    }
        except WatchPlanError:
            pass  # The original review remains available without a row-order diagnosis.
    return public_list_review(
        {
            "stage": stage,
            "evidence": "committed_scan",
            "watch_status": status,
            "watch_stage": report.get("last_stage"),
            "transport": outcome.get("status"),
            "error_type": report.get("error_type"),
            "error_code": outcome.get("error_code"),
            "http_status": outcome.get("http_status"),
            "gap_reason": scan["gap_reason"],
            "planner_issue": result.get("planner_issue"),
            "visited_page_numbers": numbers,
            "committed_new_candidates": added,
            "pages": [
                checked
                | date_cell_diagnosis(page, checked["profile_issue"])
                | title_link_diagnosis(page, checked["profile_issue"])
                for page, checked in zip(pages, summary["page_checks"], strict=True)
            ],
            **position,
        }
    )


def _latest_scan(queue):
    # Bind the current state, scan, scope, generation and timestamp in SQLite before
    # parsing private JSON. A later successful generation supersedes an earlier stop.
    row = queue.connection.execute(
        f"SELECT * FROM watch_scans WHERE {_SCOPE_WHERE} "
        "AND (scan_id,generation,observed_at) IN "
        f"(SELECT latest_scan_id,generation,updated_at FROM watch_state WHERE {_SCOPE_WHERE}) "
        "AND length(CAST(result_json AS BLOB))<=? AND length(CAST(checkpoint_json AS BLOB))<=?",
        (*MONITOR_SCOPE.key(), *MONITOR_SCOPE.key(), MAX_DIAGNOSIS_BYTES, MAX_DIAGNOSIS_BYTES),
    ).fetchone()
    return _record(row)


def current_list_review(database, queue, before, after, raw, *, stage):
    """Explain this invocation while the caller holds the list lease."""
    try:
        if _database_path(queue) != database or not isinstance(raw, dict):
            return None
        scan = _latest_scan(queue)
        if (
            not scan
            or before["generation"] + 1 != after["generation"]
            or scan["generation"] != after["generation"]
            or scan["observed_at"] != after["updated_at"]
            or not _same_json(scan, after["latest_scan"])
        ):
            return None
        if before["generation"] > 0:
            parent = before["latest_scan"]
            matched = queue.connection.execute(
                f"SELECT 1 FROM watch_scans WHERE {_SCOPE_WHERE} "
                "AND scan_id=? AND generation=? AND observed_at=?",
                (
                    *MONITOR_SCOPE.key(),
                    parent["scan_id"],
                    before["generation"],
                    before["updated_at"],
                ),
            ).fetchone()
            if matched is None:
                return None
        return _bound_review(database, queue, scan, raw, stage)
    except _UNAVAILABLE:
        return None


def _order_replay(database, queue, latest, review):
    """Project at most two consecutive receipt-bound scans in one read transaction."""
    scans = [(latest, review)]
    previous = queue.connection.execute(
        f"SELECT * FROM watch_scans WHERE {_SCOPE_WHERE} AND generation=? "
        "AND complete=0 AND gap_reason='order_unverified' "
        "AND length(CAST(result_json AS BLOB))<=? AND length(CAST(checkpoint_json AS BLOB))<=?",
        (*MONITOR_SCOPE.key(), latest["generation"] - 1, MAX_DIAGNOSIS_BYTES, MAX_DIAGNOSIS_BYTES),
    ).fetchone()
    if previous is not None:
        try:
            parent = _record(previous)
            prior = _bound_review(database, queue, parent, None, "stored_scan")
            if prior and prior.get("order_check"):
                scans.insert(0, (parent, prior))
        except _UNAVAILABLE:
            pass  # An unreadable parent must not hide an independently verified latest scan.
    return build_order_replay(scans)


def previous_list_review(watch_root, *, include_order_replay=False):
    """Explain the latest committed generation only when it records a review-compatible stop."""
    try:
        database = _plain_path(Path(watch_root).absolute() / "watch.sqlite")
        if database.drive.startswith("\\\\") or not database.is_file():
            return None
        with (
            watch_list_lock(database, DEFAULT_SCOPE, existing_only=True),
            _read_mode(database) as immutable,
            QueueStore(database, read_only=True, immutable=immutable) as queue,
        ):
            queue.connection.execute("BEGIN")
            if queue.schema_version < 4:
                return None
            counts = queue.summary()
            if counts["jobs"] or counts["posts"]:
                return None
            scan = _latest_scan(queue)
            if not scan or scan["complete"] or scan["gap_reason"] == "requested_stop":
                return None
            result = _bound_review(database, queue, scan, None, "stored_scan")
            if result is None or result.get("http_status") in (401, 403, 404, 410, 429, 503):
                return None
            if result.get("watch_status") == "watch_test_failed":
                result["stage"] = "watch_result"
            if include_order_replay and result.get("order_check"):
                try:
                    result["order_replay"] = _order_replay(database, queue, scan, result)
                except _UNAVAILABLE:
                    pass
            return result
    except _UNAVAILABLE:
        return None
