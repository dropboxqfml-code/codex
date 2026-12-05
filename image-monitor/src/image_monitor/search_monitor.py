"""Continuous configured search with a local stop window and bounded in-memory reporting."""

import time
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from random import uniform

from image_monitor import PUBLIC_VERSION
from image_monitor.configured_search import (
    INTERVAL,
    Image503Retry,
    _pending_count,
    preview,
    set_due,
    visit,
)
from image_monitor.paths import SEOUL
from image_monitor.retry import schedule_retry
from image_monitor.search_gap import recover_gap

PANEL = """<!doctype html><html lang="ko"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline';
 script-src 'unsafe-inline'; base-uri 'none'">
<title>Image Monitor · 감시 중</title>
<style>body{font:18px/1.6 'Malgun Gothic',system-ui,sans-serif;margin:40px;color:#202a37}
button{font:inherit;padding:8px 18px;color:white;background:#204c8d;border:0;border-radius:5px}
</style><h1>본문 이미지 연속 감시</h1><p id="progress" role="status"></p>
<p>요청 사이에는 약 1분 기다립니다. 중지를 누르면 진행 중인 글을 마친 뒤 종료합니다.</p>
<button id="stop" onclick="this.disabled=true;this.textContent='중지 요청됨'">감시 중지</button>
</html>"""


class StatusPanel:
    def __init__(self, page, *, activity="monitor"):
        self.page = page
        page.set_content(PANEL)
        labels = {
            "collect_backlog": "저장된 대기 글 수집",
            "beta_1": "실사이트 운용 점검 · 재시작 전 5회",
            "beta_2": "실사이트 운용 점검 · 재시작 후 5회",
            "beta_load": "실사이트 부하 점검 · 과거 목록에서 대기 글 준비",
            "collect_gap_retries": "최근 연결한 구간의 대기 글 재시도",
            "collect_gap_backlog": "최근 연결한 구간의 대기 글 수집",
            "recover_gap": "미확인 구간 재확인",
            "scan_period": "지정 기간 목록 이어서 수집",
            "scan_date_position": "종료일 빠른 이동으로 한 쪽 수집",
            "resume_date_position": "종료일 위치부터 이어서 수집",
            "check_saved_name": "저장 파일명 대조",
        }
        if label := labels.get(activity):
            page.evaluate(
                """label => {
                document.title = 'Image Monitor · ' + label;
                document.querySelector('h1').textContent = label;
                document.querySelector('#stop').textContent =
                    label === '미확인 구간 재확인' ? '탐색 중지' :
                    label === '저장 파일명 대조' ? '대조 중지' : '수집 중지';
                document.querySelector('#progress + p').textContent =
                    '요청 사이에는 약 1분 기다립니다. 중지하면 처리한 기록을 보존합니다.';
            }""",
                label,
            )

    def stopped(self):
        from playwright.sync_api import Error

        try:
            return self.page.is_closed() or self.page.evaluate(
                "document.querySelector('#stop').disabled"
            )
        except Error:
            if self.page.is_closed() or not self.page.context.browser.is_connected():
                return True
            raise

    def wait(self, seconds):
        from playwright.sync_api import Error, TimeoutError

        if seconds <= 0 or self.stopped():
            return
        try:
            self.page.locator("#stop:disabled").wait_for(
                state="attached", timeout=max(1, int(seconds * 1000 + 1))
            )
        except TimeoutError:
            pass
        except Error:
            if not self.stopped():
                raise

    def update(self, message):
        from playwright.sync_api import Error

        if not self.stopped():
            try:
                self.page.locator("#progress").evaluate("(p, text) => p.textContent=text", message)
            except Error:
                if not self.stopped():
                    raise


@contextmanager
def status_window(driver, executable, *, activity="monitor"):
    browser = driver.chromium.launch(executable_path=str(executable), headless=False)
    try:
        yield StatusPanel(
            browser.new_page(viewport={"width": 680, "height": 360}), activity=activity
        )
    finally:
        if browser.is_connected():
            browser.close()


def _queue_change(db, scope, initial, completed, unavailable, finished):
    # The persistent queue includes candidates awaiting a retry and older sessions' work.
    final, waiting, oldest = db.execute(
        """SELECT COUNT(*), COUNT(CASE WHEN retry_after_utc > ? THEN 1 END),
                  MIN(CAST(strftime('%s', first_seen) AS INTEGER))
           FROM search_candidates WHERE scope=? AND unavailable=0""",
        (finished.astimezone(UTC).isoformat(), scope),
    ).fetchone()
    return dict(
        initial=initial,
        final=final,
        delta=final - initial,
        completed=completed,
        unavailable=unavailable,
        retry_waiting=waiting,
        oldest_wait_seconds=max(0, int(finished.timestamp()) - oldest)
        if oldest is not None
        else None,
    )


def _visit_with_recovery(db, result, page, url, *, panel, report, now, **options):
    # Retry only this document. Earlier pages, candidate attempts and saved files
    # have already been accounted for by the enclosing cycle.
    initial_status = result["status"]
    failures = 0
    while True:
        ok = visit(db, result, page, url, now=now, **options)
        if ok:
            if failures:
                report["http_503_recovered_documents"] += 1
                report["last_http_503"]["outcome"] = "recovered"
            return True
        if result.get("http_status") != 503 or result["status"] not in {
            "server_wait",
            "http_error",
        }:
            if failures:
                report["last_http_503"]["outcome"] = result["status"]
            return False
        observed = now()
        if not failures:
            first_failure = observed
        failures += 1
        report["http_503_responses"] += 1
        event = report["last_http_503"] = dict(stage=result["stage"], responses=failures)
        decision = schedule_retry(
            attempt_count=failures,
            first_failure_at=first_failure,
            now=observed,
            jitter_fraction=uniform(0, 0.2),
            service_not_before=datetime.fromisoformat(result["next_request_kst"]),
        )
        due = decision.next_retry_at
        if due is None:
            event.update(outcome=decision.reason, next_request_kst=result["next_request_kst"])
            return False
        set_due(db, result, due, checkpoint=options.get("on_server_wait"))
        event["next_request_kst"] = result["next_request_kst"]
        panel.update(
            f"HTTP 503 · {due.astimezone(SEOUL):%H:%M:%S}에 같은 페이지를 다시 요청합니다."
        )
        panel.wait(max(0, (due - now()).total_seconds()))
        stopped = panel.stopped()
        if stopped or now() < due:
            result["status"] = "cancelled" if stopped else "waiting"
            event["outcome"] = result["status"]
            return False
        report["http_503_retries"] += 1
        result["status"] = initial_status


def _run_gap_turn(db, profile, page, panel, report, now, visit_document):
    gap = recover_gap(db, profile, page, panel, max_pages=2, now=now, visit_document=visit_document)
    gap["cycle_number"] = report["monitor_cycles"]
    if gap.get("last_gap_page", 0) > 1:
        report["older_list_observed"] = True
    report["last_gap_turn"] = gap
    report["gap_turns"] += 1
    report["gap_pages"] += gap["list_pages"]
    report["gap_new_candidates"] += gap["new_candidates"]
    report["gaps_connected"] += int(gap["status"] == "gap_connected")
    report["list_pages"] += gap["list_pages"]
    report["new_candidates"] += gap["new_candidates"]
    report["remaining_gaps"] = gap["remaining_gaps"]
    report["pending_candidates"] = _pending_count(db, profile.identity())
    if "next_request_kst" in gap:
        report["next_request_kst"] = gap["next_request_kst"]
    if gap["status"] in {
        "no_open_gap",
        "gap_continues",
        "gap_seeking",
        "gap_connected",
        "gap_unconfirmed",
        "gap_restart",
    }:
        return True
    report["status"] = gap["status"]
    if "http_status" in gap:
        report["http_status"] = gap["http_status"]
    return False


def monitor(
    db,
    profile,
    page,
    root,
    accepted_at,
    panel,
    *,
    cycle_limit=None,
    session_only=False,
    until_session_save=False,
    post_timer=time.monotonic,
    now=lambda: datetime.now(UTC),
    exercise_save_delay=False,
    resume_short_image_503=False,
):
    if until_session_save:
        session_only = True
        cycle_limit = 10
    if cycle_limit is not None and (type(cycle_limit) is not int or cycle_limit < 1):
        raise ValueError("감시 회차는 양의 정수여야 합니다.")
    scope = profile.identity()
    initial = _pending_count(db, scope)
    completed = 0
    previous_first_request = None
    report = dict(
        version=PUBLIC_VERSION,
        browser=profile.browser,
        status="cancelled",
        monitor_cycles=0,
        first_list_requests=0,
        max_first_list_interval_seconds=None,
        max_post_work_seconds=None,
        slow_post_yields=0,
        partial_head_cycles=0,
        partial_heads_recovered=0,
        http_503_responses=0,
        http_503_retries=0,
        http_503_recovered_documents=0,
        session_started_kst=accepted_at.astimezone(SEOUL).isoformat(),
        session_post_saved_files=0,
        list_pages=0,
        detail_pages=0,
        saved_files=0,
        peak_pending_candidates=initial,
        fresh_posts_completed=0,
        oldest_posts_completed=0,
        during_save_list_pages=0,
        single_file_saves=0,
        multi_file_saves=0,
        during_save_new_candidates=0,
        discoveries_between_saved_files=0,
        fresh_completed_over_1000=0,
        oldest_completed_over_1000=0,
        older_list_observed=False,
        new_candidates=0,
        image_save_counts={},
        reused_native_files=0,
        head_checks={},
        missing_post_outcomes={},
        due_retry_attempts=0,
        due_retry_completed=0,
        due_retry_saved_files=0,
        due_retry_verified_files=0,
        image_list_rechecks=0,
        image_list_confirmations=0,
        gap_turns=0,
        gap_pages=0,
        gaps_connected=0,
        gap_new_candidates=0,
        followup_limited_cycles=0,
        followup_deferred_picks=0,
        followup_pages=0,
        third_pages=0,
        third_new_candidates=0,
        followup_new_candidates=0,
        picture_marker_rows=0,
        picture_priority_attempts=0,
        picture_priority_with_images=0,
        picture_priority_saved_files=0,
    )
    if not session_only:
        report.update(oldest_priority_attempts=0, oldest_priority_max_wait_seconds=None)
    if session_only:
        # One connection owns the current monitor. A new run starts a new date window.
        with db:
            db.execute("""CREATE TEMP TABLE IF NOT EXISTS session_posts (
                          post TEXT PRIMARY KEY, rejected INTEGER NOT NULL DEFAULT 0)""")
            db.execute("DELETE FROM session_posts")
            db.execute("""CREATE TEMP TABLE IF NOT EXISTS session_list_head (
                          id INTEGER PRIMARY KEY CHECK(id=1), posts TEXT NOT NULL)""")
            db.execute("DELETE FROM session_list_head")
        report.update(session_only=True, session_skipped_posts=0, session_filtered_rows=0)
    if until_session_save:
        report["until_session_save"] = True
    if cycle_limit is not None:
        report["cycle_limit"] = cycle_limit
    if exercise_save_delay:
        report["test_save_wait_seconds"] = None

    def pause_once_between_images():
        if report["test_save_wait_seconds"] is None:
            panel.update("실사이트 부하 점검 · 첫 파일 저장 후 시험용으로 65초 대기 중")
            before = post_timer()
            panel.wait(65)
            report["test_save_wait_seconds"] = post_timer() - before

    # Keep overdue detail retries and archive reservations on different turns.
    visit_document = partial(_visit_with_recovery, panel=panel, report=report)
    retry_cycle = 2 if profile.mode == "since" else 1
    image_503_retry = Image503Retry() if resume_short_image_503 else None
    repeat_cycle = False
    while not panel.stopped():
        if session_only:
            count = report.get("session_pending_candidates", 0)
            pending = f" · 이번 실행의 남은 새 글 후보 {count}건"
        else:
            count = report.get("pending_candidates")
            pending = f" · 남은 대기 글 {count}건" if count is not None else ""
        cycle_number = report["monitor_cycles"] + (0 if repeat_cycle else 1)
        prioritize_next_list = not until_session_save and cycle_number != cycle_limit
        cycle = str(cycle_number)
        if cycle_limit is not None:
            cycle += f"/{cycle_limit}"
        panel.update(
            f"{cycle}회차 진행 중 · 이전까지 목록 "
            f"{report['list_pages']}회, 본문 {report['detail_pages']}건, "
            f"새로 저장 {report['saved_files']}장{pending}"
        )
        history_turn = (
            profile.mode == "since"
            and not session_only
            and not repeat_cycle
            and cycle_number % 3 == 1
        )
        turn = preview(
            db,
            profile,
            page,
            accepted_at=accepted_at,
            collect_root=root,
            batch=True,
            prefer_fresh=True,
            session_only=session_only,
            post_timer=post_timer,
            yield_after_slow_post=prioritize_next_list or history_turn,
            history_panel=panel if history_turn else None,
            balance_followup_pages=prioritize_next_list,
            retry_partial_head=True,
            image_503_retry=image_503_retry,
            test_save_pause=pause_once_between_images if exercise_save_delay else None,
            reserve_gap_turn=not session_only and not repeat_cycle and cycle_number % 3 == 0,
            reserve_retry_turn=not session_only
            and (repeat_cycle or cycle_number % 3 == retry_cycle),
            now=now,
            sleep=panel.wait,
            stop_requested=panel.stopped,
            visit_document=visit_document,
        )
        if timestamp := turn.get("first_list_request_kst"):
            current = datetime.fromisoformat(timestamp)
            report["first_list_requests"] += 1
            if previous_first_request is not None:
                elapsed = (current - previous_first_request).total_seconds()
                longest = report["max_first_list_interval_seconds"]
                if elapsed >= 0 and (longest is None or elapsed > longest):
                    previous = report["last_cycle"]
                    gap = report.get("last_gap_turn", {})
                    report["max_first_list_interval_seconds"] = elapsed
                    report["longest_interval_cycle"] = {
                        "cycle_number": report["monitor_cycles"],
                        "list_pages": previous["list_pages"],
                        "detail_pages": previous["detail_pages"],
                        "gap_pages": gap["list_pages"]
                        if gap.get("cycle_number") == report["monitor_cycles"]
                        else 0,
                    }
                    if prior_history := previous.get("history_turn"):
                        report["longest_interval_cycle"]["history_pages"] = prior_history[
                            "list_pages"
                        ]
            previous_first_request = current
        if session_only:
            report["session_filtered_rows"] += turn.get("session_filtered_rows", 0)
            report["session_pending_candidates"] = db.execute(
                "SELECT count(*) FROM session_posts WHERE rejected=0"
            ).fetchone()[0]
        report["peak_pending_candidates"] = max(
            report["peak_pending_candidates"],
            turn.get("pending_before_details", 0),
            turn.get("pending_candidates", 0),
        )
        for post in turn["post_results"]:
            saved = post.get("saved_files", 0)
            report["single_file_saves"] += int(saved == 1)
            report["multi_file_saves"] += int(saved >= 2)
            for early in post.get("during_save_lists", ()):
                after = post["saved_files"] - early["saved_before_check"]
                report["last_during_save_list"] = {
                    k: early[k]
                    for k in (
                        "checked_at_kst",
                        "save_elapsed_seconds",
                        "saved_before_check",
                        "new_candidates",
                        "status",
                    )
                } | {"saved_after_check": after}
                if "partial_head" in early:
                    report["last_during_save_list"]["partial_head"] = early["partial_head"]
                if after > 0:
                    report["discoveries_between_saved_files"] += early["new_candidates"]
                report["during_save_list_pages"] += early["list_pages"]
                report["during_save_new_candidates"] += early["new_candidates"]
                report["list_pages"] += early["list_pages"]
                report["new_candidates"] += early["new_candidates"]
                report["peak_pending_candidates"] = max(
                    report["peak_pending_candidates"], early.get("pending_candidates", 0)
                )
            if post.get("selection_reason") == "new":
                report["fresh_posts_completed"] += post.get("queue_completed", 0)
                if turn.get("pending_before_details", 0) > 1000:
                    report["fresh_completed_over_1000"] += post.get("queue_completed", 0)
            if post.get("selection_reason") == "oldest":
                report["oldest_posts_completed"] += post.get("queue_completed", 0)
                if turn.get("pending_before_details", 0) > 1000:
                    report["oldest_completed_over_1000"] += post.get("queue_completed", 0)
            completed += post.get("queue_completed", 0)
            if (seconds := post.get("post_work_seconds")) is not None:
                report["max_post_work_seconds"] = max(report["max_post_work_seconds"] or 0, seconds)
            if post.get("session_skipped"):
                report["session_skipped_posts"] += 1
            if post.get("session_date_decision") == "in_range":
                report["session_post_saved_files"] += post["saved_files"]
            if post.get("retried_after_image_503"):
                report["image_503_post_retry"] = dict(
                    status=post.get("missing_post_outcome", post["status"]),
                    completed=bool(post.get("queue_completed")),
                    verified_files=post.get("image_save_counts", {}).get("already_saved", 0),
                    saved_files=saved,
                )
            if post.get("selection_reason") == "due_retry":
                report["due_retry_attempts"] += 1
                report["due_retry_completed"] += post.get("queue_completed", 0)
                report["due_retry_saved_files"] += post["saved_files"]
                report["due_retry_verified_files"] += post.get("image_save_counts", {}).get(
                    "already_saved", 0
                )
            if post.get("image_list_rechecked"):
                report["image_list_rechecks"] += 1
                report["image_list_confirmations"] += int(post.get("image_list_confirmed", False))
            if post["status"] == "post_structure_unconfirmed":
                report["structure_deferred_posts"] = report.get("structure_deferred_posts", 0) + 1
                report["last_structure_deferral"] = {
                    key: post[key] for key in ("structure_issue", "post_retry_after_kst")
                }
            if post["status"] == "images_pending" and "post_retry_after_kst" in post:
                report["last_image_deferral"] = {
                    field: post[field]
                    for field in ("pending_image_reasons", "post_retry_after_kst")
                }
            if outcome := post.get("missing_post_outcome"):
                counts = report["missing_post_outcomes"]
                counts[outcome] = counts.get(outcome, 0) + 1
                report["last_missing_post"] = {
                    field: post[field]
                    for field in (
                        "http_status",
                        "missing_response_target",
                        "post_notice",
                        "missing_post_outcome",
                        "post_retry_after_kst",
                    )
                    if field in post
                }
            if (seconds := post.get("queue_wait_seconds")) is not None:
                report["oldest_priority_attempts"] += 1
                report["oldest_priority_max_wait_seconds"] = max(
                    report["oldest_priority_max_wait_seconds"] or 0, seconds
                )
            if post.get("selection_reason") == "picture":
                report["picture_priority_attempts"] += 1
                report["picture_priority_with_images"] += int(post.get("body_images", 0) > 0)
                report["picture_priority_saved_files"] += post["saved_files"]
        if reasons := turn.get("excluded_image_reasons"):
            report.setdefault("excluded_image_reasons", Counter()).update(reasons)
        for field in ("response_deferred_posts", "date_deferred_posts", "revision_files"):
            if count := turn.get(field):
                report[field] = report.get(field, 0) + count
        if count := turn.get("image_deferred_posts"):
            report["image_deferred_posts"] = report.get("image_deferred_posts", 0) + count
        if holds := turn.get("native_reuse_hold_reasons"):
            report.setdefault("native_reuse_hold_reasons", Counter()).update(holds)
        report["reused_native_files"] += turn.get("reused_native_files", 0)
        report["picture_marker_rows"] += turn.get("picture_marker_rows", 0)
        if "head_check" in turn:
            status = turn["head_check"]
            checks = report["head_checks"]
            checks[status] = checks.get(status, 0) + 1
        if deferred := turn.get("followup_deferred_picks"):
            report["followup_limited_cycles"] += 1
            report["followup_deferred_picks"] += deferred
        distinct_list_pages = turn["list_pages"]
        if head_check := turn.get("partial_head"):
            report["partial_head_cycles"] += 1
            report["partial_heads_recovered"] += int(head_check["outcome"] == "recovered")
            report["last_partial_head"] = head_check
            distinct_list_pages -= head_check["reread_pages"]
        report["followup_pages"] += int(distinct_list_pages >= 2)
        report["third_pages"] += int(distinct_list_pages >= 3)
        report["third_new_candidates"] += turn.get("third_page", {}).get("new_candidates", 0)
        report["followup_new_candidates"] += turn.get("second_page", {}).get("new_candidates", 0)
        if turn["list_pages"] or "last_cycle" not in report:
            report["last_cycle"] = turn
        elif turn["status"] != "page_checked":
            report["final_list_check"] = turn
        report["monitor_cycles"] = cycle_number
        if repeat_cycle:
            image_503_retry = None
        repeat_cycle = False
        for field in ("list_pages", "detail_pages", "saved_files", "new_candidates"):
            report[field] += turn.get(field, 0)
        for status, count in turn.get("image_save_counts", {}).items():
            counts = report["image_save_counts"]
            counts[status] = counts.get(status, 0) + count
        for field in (
            "next_request_kst",
            "image_http_status",
            "pending_candidates",
            "unresolved_windows",
            "remaining_gaps",
        ):
            if field in turn:
                report[field] = turn[field]
        if due := turn.get("history_recheck_kst"):
            report["history_recheck_kst"] = due
        if history := turn.get("history_turn"):
            report.pop("history_recheck_kst", None)
            if due := history.get("history_recheck_kst"):
                report["history_recheck_kst"] = due
            if any(p["page"] > 1 or p["window"] > 1 for p in history.get("visited_pages", [])):
                report["older_list_observed"] = True
            report["last_history_turn"] = history
            report["history_pages"] = report.get("history_pages", 0) + history["list_pages"]
            report["history_new_candidates"] = (
                report.get("history_new_candidates", 0) + history["new_candidates"]
            )
            report["list_pages"] += history["list_pages"]
            report["new_candidates"] += history["new_candidates"]
            report["pending_candidates"] = history["pending_candidates"]
            if "next_request_kst" in history:
                report["next_request_kst"] = history["next_request_kst"]
            if history["status"] not in {
                "period_page_limit",
                "period_unconfirmed",
                "period_restart",
                "partial_page",
                "list_requires_review",
            }:
                report["status"] = history["status"]
                if "http_status" in history:
                    report["http_status"] = history["http_status"]
                break
        if turn["status"] != "page_checked":
            if (
                resume_short_image_503
                and "image_503_resume_kst" not in report
                and turn["status"] == "server_wait"
                and turn.get("image_http_status") == 503
            ):
                due = datetime.fromisoformat(turn["next_request_kst"])
                remaining = due - now()
                if remaining <= INTERVAL:
                    panel.update(
                        f"본문 이미지 HTTP 503 · {due.astimezone(SEOUL):%H:%M:%S} "
                        "이후 같은 회차를 이어갑니다."
                    )
                    panel.wait(max(0, remaining.total_seconds()))
                    if panel.stopped():
                        report["status"] = "cancelled"
                        break
                    if now() >= due:
                        report["image_503_resume_kst"] = now().astimezone(SEOUL).isoformat()
                        report.pop("image_http_status", None)
                        repeat_cycle = True
                        continue
            report["status"] = turn["status"]
            if "http_status" in turn:
                report["http_status"] = turn["http_status"]
            break
        if turn.get("yielded_after_slow_post"):
            report["slow_post_yields"] += 1
        elif turn.get("gap_turn_reserved") and not _run_gap_turn(
            db, profile, page, panel, report, now, visit_document
        ):
            break
        reached_save = until_session_save and report["session_post_saved_files"] > 0
        if reached_save or report["monitor_cycles"] == cycle_limit:
            if not panel.stopped():
                report["status"] = "monitor_completed"
                if until_session_save:
                    report["monitor_end_reason"] = (
                        "first_session_save" if reached_save else "cycle_limit"
                    )
            break
        report["peak_pending_candidates"] = max(
            report["peak_pending_candidates"], report.get("pending_candidates", 0)
        )
    change = _queue_change(
        db, scope, initial, completed, report["missing_post_outcomes"].get("unavailable", 0), now()
    )
    report["peak_pending_candidates"] = max(report["peak_pending_candidates"], change["final"])
    report.update(queue_change=change, pending_candidates=change["final"])
    return report
