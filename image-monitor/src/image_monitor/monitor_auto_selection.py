"""Find one unclaimed monitor post, checking at most three new bodies per collection."""

from image_monitor.artifact_files import _plain_path
from image_monitor.candidate_runtime import run_candidate_trial
from image_monitor.candidate_save_policy import classify_stored_candidate_image
from image_monitor.candidate_store import CandidateDetailStore
from image_monitor.monitor_batch_runtime import _candidate, reconstruct_permit
from image_monitor.monitor_clock import stop_requested, wait_until
from image_monitor.monitor_foreground import current_foreground_control
from image_monitor.monitor_operations import load_monitor_operations
from image_monitor.monitor_save_ledger import (
    LEDGER_NAME,
    LedgerStore,
    _roots,
    other_monitor_save_claims,
)
from image_monitor.monitor_settings import load_monitor_settings
from image_monitor.monitor_setup_retry import (
    FOREGROUND_RETRY_EXHAUSTED,
    FOREGROUND_RETRY_REASON,
    PARTIAL_RETRY_EXHAUSTED,
    PARTIAL_RETRY_REASON,
    verify_setup_retry,
)
from image_monitor.monitor_trial_progress import save_due_after_trial, trial_stage
from image_monitor.native_ui import NativeSaveLock
from image_monitor.queue import QueueError, QueueStore
from image_monitor.watch_image_search import MAX_NEW_DETAILS
from image_monitor.watch_lock import WatchRunBusy, watch_run_lock
from image_monitor.watch_planner import next_poll_at
from image_monitor.watch_runtime import (
    DEFAULT_SCOPE,
    _Clock,
    _control,
    _eligibility,
    _stamp,
    _stored_time,
)
from image_monitor.watch_store import MONITOR_SCOPE, WatchStore


def _handoff(permit):
    return {
        "post_id": permit.reference_snapshot["post_id"],
        "attempt_id": permit.detail_attempt_id,
        "fingerprint": permit.fingerprint,
    }


def _choice(
    queue,
    state,
    roots,
    details,
    assessed,
    fresh_posts,
    report,
    *,
    setup_retry,
    stored_only,
    alternate_order,
    should_stop,
):
    watch, legacy, batch = roots
    report.pop("previous_failure_reason", None)
    report.pop("previous_completion_setup_reason", None)
    report.pop("previously_verified_files", None)
    claimed = other_monitor_save_claims(watch / "watch.sqlite")
    ledger_path = _plain_path(watch / LEDGER_NAME)
    if ledger_path.exists():
        with LedgerStore(
            ledger_path, watch_root=watch, legacy_root=legacy, batch_root=batch, read_only=True
        ) as ledger:
            tasks = ledger.list_tasks()
            unfinished = [t for t in tasks if t["status"] in {"started", "needs_review"}]
            if setup_retry or unfinished:
                if not setup_retry or len(unfinished) != 1 or unfinished[0]["post_id"] in claimed:
                    raise QueueError("An unfinished monitor save requires review")
                task = unfinished[0]
                exhausted = (task["result"] or {}).get("reason")
                if (
                    task["status"] == "needs_review"
                    and isinstance(task["control"].get("setup_retry"), dict)
                    and exhausted in (FOREGROUND_RETRY_EXHAUSTED, PARTIAL_RETRY_EXHAUSTED)
                    and task["result"]
                    == {
                        "worker_status": "manual_review",
                        "error_type": "NativeFocusError",
                        "reason": exhausted,
                    }
                ):
                    if (
                        exhausted != FOREGROUND_RETRY_EXHAUSTED
                        or current_foreground_control() is None
                    ):
                        report.update(status="review", reason=exhausted)
                        return None, None
                permit = reconstruct_permit(queue, task)
                with NativeSaveLock():
                    manual = exhausted == FOREGROUND_RETRY_EXHAUSTED
                    prior_run, prior_reason, previous = verify_setup_retry(
                        ledger, task, permit, **({"manual_foreground": True} if manual else {})
                    )
                report["eligible_body_images"] = permit.image_count
                handoff = _handoff(permit) | {
                    "retry_task_id": task["task_id"],
                    "prior_run": prior_run,
                }
                if manual:
                    handoff["manual_foreground"] = True
                if prior_reason in (FOREGROUND_RETRY_REASON, PARTIAL_RETRY_REASON):
                    report["previous_failure_reason"] = prior_reason
                    if prior_reason == PARTIAL_RETRY_REASON:
                        report["previously_verified_files"] = previous
                        handoff["previously_verified_files"] = previous
                else:
                    report["previous_completion_setup_reason"] = prior_reason
                return handoff, None
            for task in tasks:
                if task["status"] == "planned" and task["post_id"] not in claimed:
                    permit = reconstruct_permit(queue, task)
                    report["eligible_body_images"] = permit.image_count
                    return _handoff(permit), None
                claimed.add(task["post_id"])
    elif setup_retry:
        raise QueueError("The prior monitor save ledger disappeared")
    for detail in details:
        if stop_requested(should_stop):
            report.update(status="cancelled", reason="requested_stop")
            return None, None
        attempt = detail["attempt_id"]
        if detail["status"] != "completed" or detail["post_id"] in claimed:
            continue
        if attempt in assessed and assessed[attempt] != "save_ready":
            continue
        candidate = _candidate(queue, detail["post_id"])
        outcome, permit = classify_stored_candidate_image(candidate, state["baseline"], detail)
        if attempt not in assessed:
            assessed[attempt] = outcome
            counts = report["outcome_counts"]
            counts[outcome] = counts.get(outcome, 0) + 1
            if detail["post_id"] in fresh_posts:
                report["last_fresh_detail_outcome"] = outcome
                if outcome == "needs_review":
                    raise QueueError("Stored body evidence requires review")
        if permit is not None:
            report["eligible_body_images"] = permit.image_count
            return _handoff(permit), None
    if stored_only:
        report.update(status="no_candidates", reason="no_verified_save_ready")
        return None, None
    pending, _ = CandidateDetailStore(queue).next_monitor_pending(
        MONITOR_SCOPE, exclude_posts=claimed, alternate_order=alternate_order
    )
    if pending:
        return None, (pending[0]["first_scan_id"], pending[0]["post_id"])
    report.update(status="no_candidates", reason="no_remaining_unattempted_candidates")
    return None, None


def search_monitor_candidates(
    watch_root,
    legacy_root,
    batch_root,
    *,
    clock=None,
    detail_runner=run_candidate_trial,
    max_new_details=MAX_NEW_DETAILS,
    max_wait_seconds=60,
    alternate_order=False,
    follow_unavailable_picture=False,
    stored_only=False,
    should_stop=None,
):
    """Return an anonymous summary and a private, exact handoff for one native save."""
    clock = clock or _Clock()
    report = {
        "status": "review",
        "reason": None,
        "new_details_checked": 0,
        "eligible_body_images": 0,
        "outcome_counts": {},
        "next_eligible_at": None,
        "browser_closed": True,
    }
    assessed = {}
    waited_for = None
    fresh_posts = set()
    setup_retry = False
    try:
        if type(max_new_details) is not int or not 1 <= max_new_details <= MAX_NEW_DETAILS:
            raise ValueError("Invalid collection detail budget")
        if type(max_wait_seconds) is not int or not 60 <= max_wait_seconds <= 300:
            raise ValueError("Invalid collection wait budget")
        roots = _roots(watch_root, legacy_root, batch_root)
        watch = roots[0]
        database = _plain_path(watch / "watch.sqlite")
        interval = load_monitor_settings(watch)["interval_seconds"]
        while True:
            if stop_requested(should_stop):
                report.update(status="cancelled", reason="requested_stop")
                break
            trial_stage("감시 기록 확인")
            ops = load_monitor_operations(*roots, now=clock.now(), should_stop=should_stop)
            if ops["status"] in {"busy", "cancelled"}:
                report.update(status=ops["status"], reason=ops["reason"])
                break
            # The dashboard marks out-of-range bodies for review. The collection's
            # classifier can verify these observations and skip them individually.
            setup_retry = (
                ops["status"] == "needs_review" and ops["reason"] == "save_requires_review"
            )
            if (
                ops["status"] == "needs_review"
                and ops["reason"] != "candidate_detail_requires_review"
                and not setup_retry
            ):
                report["reason"] = ops["reason"]
                break
            if not database.is_file():
                report.update(status="no_candidates", reason="existing_watch_required")
                break
            with (
                watch_run_lock(database, DEFAULT_SCOPE),
                QueueStore(database, read_only=True) as queue,
            ):
                state = WatchStore(queue).get_state(MONITOR_SCOPE)
                if state["baseline"] is None:
                    report.update(status="no_candidates", reason="existing_baseline_required")
                    break
                now = clock.now()
                eligibility, due = _eligibility(queue, state, now)
                if eligibility == "blocked":
                    report["reason"] = "service_access_blocked"
                    break
                store = CandidateDetailStore(queue)
                outstanding = fresh_posts.copy()
                last_finished = _control(state).get("finished_at")
                latest = _stored_time(last_finished) if last_finished else None
                attempts = 0
                for post, status, finished in store.iter_detail_timing(MONITOR_SCOPE):
                    attempts += 1
                    if stop_requested(should_stop):
                        report.update(status="cancelled", reason="requested_stop")
                        return report, None
                    if status == "completed":
                        outstanding.discard(post)
                    if finished:
                        instant = _stored_time(finished)
                        if latest is None or instant > latest:
                            latest = instant
                if outstanding:
                    raise QueueError("Expected a durable completed body observation")
                report["detail_attempts_at_selection"] = attempts
                report["uninspected_at_selection"] = ops["candidate_uninspected"]
                trial_stage("저장 후보 선택")
                handoff, pending = _choice(
                    queue,
                    state,
                    roots,
                    store.iter_details(MONITOR_SCOPE),
                    assessed,
                    fresh_posts,
                    report,
                    setup_retry=setup_retry,
                    stored_only=stored_only,
                    alternate_order=alternate_order,
                    should_stop=should_stop,
                )
                if handoff is None and pending is None:
                    break
                followup = (
                    follow_unavailable_picture
                    and max_new_details == len(fresh_posts) == 1
                    and report.get("detail_selection_order") == "recent_picture_marker"
                    and report.get("last_fresh_detail_outcome") == "unavailable"
                )
                if handoff is None and len(fresh_posts) >= max_new_details and not followup:
                    report.update(status="limit", reason="fresh_detail_limit")
                    break
                if ops["wait_until"] is not None:
                    due = max(due, _stored_time(ops["wait_until"]))
                if latest is not None:
                    due = max(due, next_poll_at(latest, interval_seconds=interval))
                wait = (due - now).total_seconds()
                choice = handoff or pending
            if waited_for is not None and waited_for != choice:
                report.update(status="busy", reason="monitor_candidate_changed")
                break
            if wait > 0:
                report["next_eligible_at"] = _stamp(due)
                if handoff is not None and save_due_after_trial(clock, due):
                    report.update(status="waiting", reason="save_due_after_trial")
                    break
                if wait > max_wait_seconds or waited_for is not None:
                    report.update(status="waiting", reason="persisted_cooldown")
                    break
                waited_for = choice
                label = "저장 요청 간격 대기" if handoff is not None else "본문 요청 간격 대기"
                if not wait_until(clock, due, should_stop, label=label):
                    report.update(status="cancelled", reason="requested_stop")
                    break
                continue
            if stop_requested(should_stop):
                report.update(status="cancelled", reason="requested_stop")
                break
            waited_for = None
            report["next_eligible_at"] = None
            if handoff is not None:
                reason = "save_ready"
                if report.get("previous_failure_reason") == PARTIAL_RETRY_REASON:
                    reason = "between_images_retry_ready"
                elif report.get("previous_failure_reason") == FOREGROUND_RETRY_REASON:
                    reason = "automatic_foreground_retry_ready"
                elif setup_retry:
                    reason = "completion_setup_retry_ready"
                report.update(status="ready", reason=reason)
                return report, handoff
            report["browser_closed"] = None
            if followup:
                report["unavailable_picture_followup_started"] = True
                trial_stage("사진 표시 글을 열 수 없어 다음 후보 본문 확인")
            else:
                trial_stage("Chrome에서 게시글 본문 확인")
            trial = detail_runner(
                watch,
                "chrome",
                max_candidates=1,
                scope=MONITOR_SCOPE,
                interval_seconds=interval,
                monitor_target=pending,
                **({"alternate_monitor_order": True} if alternate_order else {}),
                clock=clock,
                **({"should_stop": should_stop} if should_stop is not None else {}),
            )
            closed = trial.get("browser_closed")
            report["browser_closed"] = closed if type(closed) is bool else None
            checked = trial.get("candidates_completed")
            if type(checked) is not int or not 0 <= checked <= 1:
                raise QueueError("A bounded detail worker returned invalid counts")
            report["new_details_checked"] += checked
            if checked and followup:
                report.pop("detail_selection_order", None)
                report.pop("last_fresh_detail_outcome", None)
            if report["browser_closed"] is not True:
                report["reason"] = "owned_browser_cleanup_unconfirmed"
                break
            status = trial["status"]
            if status == "candidate_test_completed":
                if checked != 1 or pending[1] in fresh_posts:
                    raise QueueError("Expected one new body observation")
                if alternate_order and trial.get("detail_selection_order") in (
                    "oldest_discovery",
                    "highest_post_id",
                    "recent_picture_marker",
                ):
                    report["detail_selection_order"] = trial["detail_selection_order"]
                fresh_posts.add(pending[1])
                continue
            report["status"] = {
                "candidate_waiting": "waiting",
                "candidate_busy": "busy",
                "candidate_no_pending": "busy",
                "candidate_test_cancelled": "cancelled",
            }.get(status, "review")
            reason = trial.get("reason")
            report["reason"] = (
                reason
                if reason
                in {
                    "service_retry_after",
                    "persisted_cooldown",
                    "monitor_candidate_changed",
                    "another_scan_owns_this_scope",
                    "cancelled",
                    "requested_stop",
                    "access_block_requires_review",
                }
                else "detail_requires_review"
            )
            if trial.get("next_eligible_at_local"):
                report["next_eligible_at"] = _stamp(_stored_time(trial["next_eligible_at_local"]))
            break
    except WatchRunBusy:
        report.update(status="busy", reason="another_scan_owns_this_scope")
    except KeyboardInterrupt:
        report.update(status="cancelled", reason="requested_stop")
    except Exception:
        report.update(
            status="review",
            reason="setup_retry_evidence_unconfirmed"
            if setup_retry
            else "monitor_evidence_requires_review",
        )
    return report, None
