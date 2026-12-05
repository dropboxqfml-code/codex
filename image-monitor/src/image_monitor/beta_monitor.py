"""Run two real configured sessions and check the saved files across a collector restart."""

import hashlib
import multiprocessing
import stat
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import ArtifactError, _plain_path, _relative_path
from image_monitor.configured_search import (
    _pending_count,
    http_503_summary,
    open_profiles,
    partial_head_summary,
    start_search,
)
from image_monitor.period_scan import scan_date_pages
from image_monitor.recorded_save import image_folder
from image_monitor.search_monitor import _visit_with_recovery, monitor, status_window

LOAD_PENDING_TARGET = 1001
LOAD_PAGE_LIMIT = 60


@dataclass
class Slot:
    present: set[Path] = field(default_factory=set)
    verified: dict[Path, tuple[str, int]] = field(default_factory=dict)


def _files(folder):
    # Collect only the base and revision directories used by the configured publisher.
    paths = set()
    for entry in _plain_path(folder).iterdir():
        mode = _plain_path(entry).stat().st_mode
        if stat.S_ISREG(mode):
            paths.add(entry)
        elif stat.S_ISDIR(mode) and entry.name.startswith("revision-"):
            for path in entry.iterdir():
                if stat.S_ISREG(_plain_path(path).stat().st_mode):
                    paths.add(path)
    return paths


def _fingerprint(path):
    if not stat.S_ISREG(_plain_path(path).stat().st_mode):
        raise ArtifactError("invalid_saved_file")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return digest, path.stat().st_mtime_ns


def checkpoint(db, profile, root):
    slots = {}
    errors = 0
    rows = db.execute(
        """SELECT DISTINCT post,body_order,relative_path,sha256 FROM saved_response_files
           WHERE scope=? AND browser=?""",
        (profile.identity(), profile.browser),
    )
    for post, order, relative, digest in rows:
        try:
            if not (
                isinstance(post, str)
                and post.isascii()
                and post.isdecimal()
                and type(order) is int
                and order > 0
                and isinstance(relative, str)
            ):
                raise ArtifactError("invalid_receipt")
            folder = root / "saved-images" / image_folder(profile, post, order)
            if folder not in slots:
                slots[folder] = Slot(present=_files(folder))
            path = _relative_path(folder, relative)
            actual = _fingerprint(path)
            if path not in slots[folder].present or actual[0] != digest:
                raise ArtifactError("unverified_receipt")
            slots[folder].verified[path] = actual
        except (OSError, ArtifactError):
            errors += 1
    return slots, errors


def compare_checkpoint(slots, errors):
    result = dict(
        baseline_files=sum(len(s.verified) for s in slots.values()),
        baseline_errors=errors,
        unchanged=0,
        changed_or_missing=0,
        new_copies_in_same_slot=0,
        read_errors=0,
    )
    for folder, slot in slots.items():
        for path, before in slot.verified.items():
            try:
                same = _fingerprint(path) == before
            except FileNotFoundError:
                same = False
            except (OSError, ArtifactError):
                result["read_errors"] += 1
                continue
            result["unchanged" if same else "changed_or_missing"] += 1
        hashes = {digest for digest, _ in slot.verified.values()}
        try:
            for new in _files(folder) - slot.present:
                if _fingerprint(new)[0] in hashes:
                    result["new_copies_in_same_slot"] += 1
        except (OSError, ArtifactError):
            result["read_errors"] += 1
    return result


def prepare_load(db, profile, page, panel, accepted_at, *, now=lambda: datetime.now(UTC)):
    scope = profile.identity()
    started = start_search(db, profile, accepted_at)
    lower = profile.bounds(started)[0]
    # The since monitor owns the historical route up to its original start.
    upper = started if profile.mode == "since" else accepted_at
    initial = _pending_count(db, scope)
    result = dict(
        target=LOAD_PENDING_TARGET,
        initial=initial,
        final=initial,
        new_candidates=0,
        list_pages=0,
        history_restarts=0,
        http_503_responses=0,
        http_503_retries=0,
        http_503_recovered_documents=0,
    )
    if panel.stopped():
        return result | {"status": "cancelled"}
    if initial >= LOAD_PENDING_TARGET:
        return result | {"status": "pending_target_reached"}
    if lower >= upper:
        return result | {"status": "no_history_interval"}
    visit_document = partial(_visit_with_recovery, panel=panel, report=result)
    while True:
        scan = scan_date_pages(
            db,
            profile,
            page,
            panel,
            (lower, upper),
            now,
            page_limit=LOAD_PAGE_LIMIT - result["list_pages"],
            pending_target=LOAD_PENDING_TARGET,
            visit_document=visit_document,
        )
        result["list_pages"] += scan["list_pages"]
        result["new_candidates"] += scan["new_candidates"]
        result["final"] = _pending_count(db, scope)
        if (
            scan["status"] != "period_restart"
            or not scan["list_pages"]
            or result["list_pages"] >= LOAD_PAGE_LIMIT
            or result["final"] >= LOAD_PENDING_TARGET
            or panel.stopped()
        ):
            break
        # The sequential scanner has cleared its obsolete route. Keep its verified
        # candidates and spend only the remaining page budget on the fresh route.
        result["history_restarts"] += 1
        panel.update("저장된 과거 목록 경계가 바뀌어 남은 쪽수로 첫 쪽부터 다시 확인합니다.")
    result.update(
        {
            key: scan[key]
            for key in (
                "status",
                "next_request_kst",
                "history_recheck_kst",
                "http_status",
                "last_page_evidence",
            )
            if key in scan
        }
    )
    if panel.stopped():
        result["status"] = "cancelled"
    return result


def prepare_load_trial(db, profile, executable, driver, accepted_at):
    with (
        driver.chromium.launch(executable_path=str(executable), headless=True) as browser,
        browser.new_context(accept_downloads=False) as context,
        status_window(driver, executable, activity="beta_load") as panel,
    ):
        return prepare_load(db, profile, context.new_page(), panel, accepted_at)


def _phase(root, profile, executable, leg, accepted_at, *, exercise_save_delay=False):
    from playwright.sync_api import sync_playwright

    with (
        closing(open_profiles(root / "search-profiles.sqlite")) as db,
        sync_playwright() as driver,
        driver.chromium.launch(executable_path=str(executable), headless=True) as browser,
        browser.new_context(accept_downloads=False) as context,
        status_window(driver, executable, activity=f"beta_{leg}") as panel,
    ):
        return monitor(
            db,
            profile,
            context.new_page(),
            root,
            accepted_at,
            panel,
            cycle_limit=5,
            resume_short_image_503=True,
            exercise_save_delay=exercise_save_delay,
        )


def _fresh_process(root, profile, executable, leg, accepted_at, *, exercise_save_delay=False):
    with ProcessPoolExecutor(
        max_workers=1, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        return pool.submit(
            _phase,
            root,
            profile,
            executable,
            leg,
            accepted_at,
            exercise_save_delay=exercise_save_delay,
        ).result()


def run_trial(
    db, profile, root, executable, *, accepted_at=None, run_phase=_fresh_process, preparation=None
):
    """Caller holds the normal watch lock across both workers and the disk comparison."""
    result = dict(version=PUBLIC_VERSION, mode="beta_monitor", phases=[])
    if preparation is not None:
        result["load_preparation"] = preparation
    fields = (
        "status",
        "monitor_cycles",
        "image_http_status",
        "image_503_resume_kst",
        "image_503_post_retry",
        "partial_head_cycles",
        "partial_heads_recovered",
        "last_partial_head",
        "http_status",
        "http_503_responses",
        "http_503_retries",
        "http_503_recovered_documents",
        "last_http_503",
        "list_pages",
        "first_list_requests",
        "max_first_list_interval_seconds",
        "detail_pages",
        "new_candidates",
        "saved_files",
        "oldest_priority_max_wait_seconds",
        "fresh_posts_completed",
        "oldest_posts_completed",
        "peak_pending_candidates",
        "during_save_list_pages",
        "single_file_saves",
        "multi_file_saves",
        "during_save_new_candidates",
        "discoveries_between_saved_files",
        "last_during_save_list",
        "fresh_completed_over_1000",
        "oldest_completed_over_1000",
        "older_list_observed",
        "queue_change",
        "history_pages",
        "gap_pages",
        "gaps_connected",
        "max_post_work_seconds",
        "test_save_wait_seconds",
        "session_started_kst",
        "next_request_kst",
    )
    for leg in (1, 2):
        if preparation is not None and preparation["status"] not in {
            "pending_target_reached",
            "period_page_limit",
            "period_unconfirmed",
            "before_search_start",
            "no_history_interval",
            "period_restart",
        }:
            result["status"] = preparation["status"]
            break
        try:
            start = (
                accepted_at
                if leg == 1 and accepted_at is not None and preparation is None
                else datetime.now(UTC)
            )
            pause = preparation is not None and not any(
                p["discoveries_between_saved_files"] for p in result["phases"]
            )
            phase_runner = partial(run_phase, exercise_save_delay=True) if pause else run_phase
            report = phase_runner(root, profile, executable, leg, start)
        except Exception as error:
            result.update(status="inspection_failed", error_type=type(error).__name__)
            break
        phase = {k: report[k] for k in fields if k in report}
        phase["finished_utc"] = datetime.now(UTC).isoformat()
        change = phase["queue_change"]
        phase["queue_accounted"] = (
            change["final"]
            == change["initial"]
            + phase["new_candidates"]
            - change["completed"]
            - change["unavailable"]
        )
        result["phases"].append(phase)
        result["status"] = phase["status"]
        if leg == 1 and phase["status"] == "monitor_completed":
            slots, errors = checkpoint(db, profile, root)
        if phase["status"] != "monitor_completed":
            break
    if leg == 2:
        result["restart_files"] = compare_checkpoint(slots, errors)
    phases = result["phases"]
    disk = result.get("restart_files", {})
    result["evidence"] = dict(
        ten_cycles=len(phases) == 2
        and all(p["status"] == "monitor_completed" and p["monitor_cycles"] == 5 for p in phases),
        over_1000_pending=any(p["peak_pending_candidates"] > 1000 for p in phases),
        fresh_and_old_served=(
            any(p["fresh_completed_over_1000"] for p in phases)
            and any(p["oldest_completed_over_1000"] for p in phases)
        ),
        discovery_during_save=any(p["discoveries_between_saved_files"] for p in phases),
        historical_list_read=any(p["older_list_observed"] for p in phases),
        queue_accounted=(
            len(phases) == 2
            and all(p["queue_accounted"] for p in phases)
            and phases[0]["queue_change"]["final"] == phases[1]["queue_change"]["initial"]
            and (
                preparation is None
                or preparation["initial"] + preparation["new_candidates"]
                == preparation["final"]
                == phases[0]["queue_change"]["initial"]
            )
        ),
        restart_preserved=(
            len(phases) == 2
            and phases[1]["detail_pages"] > 0
            and disk.get("baseline_files", 0) > 0
            and disk["unchanged"] == disk["baseline_files"]
            and not any(
                disk[k]
                for k in (
                    "baseline_errors",
                    "read_errors",
                    "changed_or_missing",
                    "new_copies_in_same_slot",
                )
            )
        ),
    )
    return result


def trial_summary(result):
    labels = dict(
        ten_cycles="5+5회차 완료",
        over_1000_pending="대기 1,000건 초과",
        fresh_and_old_served="대기 1,000건 초과 회차에서 신규·장기 대기 글 처리",
        discovery_during_save="저장 도중 신규 등록",
        historical_list_read="과거 목록 조회",
        queue_accounted="대기열 증감 일치",
        restart_preserved="재시작 전 파일 보존·같은 순번의 중복 저장 0건",
    )
    parts = []
    if prep := result.get("load_preparation"):
        parts.append(
            f"부하 준비에서 목록 {prep['list_pages']}쪽, 신규 {prep['new_candidates']}건, "
            f"대기 {prep['initial']}→{prep['final']}건 (목표 {prep['target']:,}건, "
            f"{prep['status']})."
        )
        if restarts := prep.get("history_restarts"):
            parts.append(f"과거 목록 경계 변경으로 첫 쪽에서 {restarts}회 다시 시작.")
    for i, phase in enumerate(result["phases"], 1):
        q = phase["queue_change"]
        parts.append(
            f"{i}차 {phase['monitor_cycles']}회차에 대기 {q['initial']}→{q['final']}건, "
            f"신규 {phase['new_candidates']}건, 완료 {q['completed']}건, "
            f"제외 {q['unavailable']}건, "
            f"이미지 저장 {phase['saved_files']}장."
            + http_503_summary(phase)
            + partial_head_summary(phase)
        )
        if resumed := phase.get("image_503_resume_kst"):
            parts.append(f"본문 이미지 HTTP 503 대기 후 {resumed}에 같은 회차 재개.")
            if retry := phase.get("image_503_post_retry"):
                outcome = "완료" if retry["completed"] else retry["status"]
                parts.append(
                    f"중단된 글 재시도 결과 {outcome}, 기존 파일 {retry['verified_files']}장 확인, "
                    f"새 파일 {retry['saved_files']}장 저장."
                )
            else:
                parts.append("중단된 글의 재시도 결과 미확인.")
        if phase["status"] == "staged_file_mismatch":
            parts.append("임시 파일이 이미지 응답과 달라 저장을 중단했습니다.")
        if phase["status"] == "file_read_denied":
            parts.append("파일 읽기 권한을 확인한 뒤 수집을 다시 시작하세요.")
        if phase["status"] == "file_write_failed":
            parts.append("저장 폴더의 쓰기 권한을 확인한 뒤 수집을 다시 시작하세요.")
        if phase["status"] == "server_wait" and phase.get("image_http_status"):
            parts.append(
                f"본문 이미지 HTTP {phase['image_http_status']} 대기. "
                f"다음 요청 시각 {phase['next_request_kst']}."
            )
        if (waited := phase.get("test_save_wait_seconds")) is not None:
            parts.append(f"{i}차에서 파일 저장 사이 시험용 대기 {waited:.1f}초.")
        if "multi_file_saves" in phase:
            parts.append(
                f"{i}차 본문 처리 중 한 장 저장 {phase['single_file_saves']}건, "
                f"두 장 이상 저장 {phase['multi_file_saves']}건. "
                f"저장 도중 최신 목록 {phase['during_save_list_pages']}쪽 조회, "
                f"두 파일 사이 신규 등록 {phase['discoveries_between_saved_files']}건."
            )
    if result.get("load_preparation") and not any(
        phase.get("test_save_wait_seconds") is not None for phase in result["phases"]
    ):
        parts.append("파일 저장 사이 시험용 대기 미실행.")
    if disk := result.get("restart_files"):
        parts.append(
            f"재시작 전 확인한 {disk['baseline_files']}장 중 "
            f"{disk['unchanged']}장 보존, 같은 순번에 새로 생긴 동일 파일 "
            f"{disk['new_copies_in_same_slot']}장."
        )
    return (
        " ".join(["실사이트 운용 점검.", *parts])
        + " "
        + " / ".join(
            f"{label} {'확인' if result['evidence'][key] else '미확인'}"
            for key, label in labels.items()
        )
    )
