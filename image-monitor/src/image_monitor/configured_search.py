"""Bounded first-page search and publication-time check for a user-selected scope."""

import json
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import _plain_path
from image_monitor.dcinside import HOST, _published, inspect_post, validate_post_url
from image_monitor.list_links import LIST_PATHS, SEARCH_TYPES, build_list_url
from image_monitor.native_probe import browser_executable
from image_monitor.paths import SEOUL
from image_monitor.retry import retry_after
from image_monitor.search_list import inspect_list
from image_monitor.site_inspection import _error_code
from image_monitor.watch_lock import watch_run_lock
from image_monitor.watch_store import MONITOR_SCOPE

DEFAULTS = dict(
    browser="chrome",
    kind="normal",
    gallery="comic_new6",
    search="search_subject_memo",
    keyword="ai",
    mode="new",
    start="",
    end="",
)
MODES = {"new": "지금부터 새 글만", "period": "지정 기간만", "since": "지정일부터 계속"}
INTERVAL = timedelta(seconds=60)


@dataclass(frozen=True)
class SearchProfile:
    browser: str
    kind: str
    gallery: str
    search: str
    keyword: str
    mode: str
    start: str
    end: str

    @classmethod
    def parse(cls, fields):
        if set(fields) != set(DEFAULTS) or not all(isinstance(v, str) for v in fields.values()):
            raise ValueError("설정 항목을 확인하세요.")
        values = {k: v.strip() for k, v in fields.items()}
        if values["browser"] not in {"chrome", "edge"} or values["mode"] not in MODES:
            raise ValueError("브라우저와 조사 방식을 선택하세요.")
        if "://" in values["gallery"]:
            u = urlsplit(values["gallery"])
            kinds = {path.rstrip("/"): kind for kind, path in LIST_PATHS.items()}
            query = [v for k, v in parse_qsl(u.query, keep_blank_values=True) if k == "id"]
            if (
                u.scheme != "https"
                or u.netloc.lower() != HOST
                or u.path.rstrip("/") not in kinds
                or len(query) != 1
            ):
                raise ValueError("갤러리 목록 주소 또는 ID를 입력하세요.")
            values.update(kind=kinds[u.path.rstrip("/")], gallery=query[0])
        profile = cls(**values)
        try:
            profile.url()
        except ValueError as error:
            raise ValueError("갤러리 종류·ID, 검색 범위와 키워드를 확인하세요.") from error
        profile.bounds(datetime.now(UTC))
        return profile

    def url(self):
        return build_list_url(self.kind, self.gallery, self.keyword, search_type=self.search)

    def bounds(self, started):
        if self.mode == "new":
            if self.start or self.end:
                raise ValueError("새 글 감시에는 날짜를 입력하지 않습니다.")
            return started, None
        try:
            first = self._day(self.start)
            if self.mode == "since" and not self.end:
                return first, None
            if self.mode == "period" and (last := self._day(self.end)) >= first:
                return first, last + timedelta(days=1)
        except (ValueError, OverflowError):
            pass
        raise ValueError("시작일과 종료일을 YYYY-MM-DD 형식과 날짜 순서에 맞게 입력하세요.")

    @staticmethod
    def _day(value):
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("날짜 형식을 확인하세요.")
        return datetime.combine(date.fromisoformat(value), day_time.min, SEOUL)

    def identity(self):
        return json.dumps(
            [self.kind, self.gallery, self.search, self.keyword, self.mode, self.start, self.end],
            ensure_ascii=False,
        )


def open_profiles(path):
    db = sqlite3.connect(_plain_path(path))
    db.executescript("""
        CREATE TABLE IF NOT EXISTS search_profiles (
            scope TEXT PRIMARY KEY, started TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS preferences (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS inspected_posts (
            scope TEXT NOT NULL, post TEXT NOT NULL, published TEXT NOT NULL,
            decision TEXT NOT NULL, image_count INTEGER NOT NULL, PRIMARY KEY(scope, post)
        );
    """)
    return db


def last_settings(db):
    row = db.execute("SELECT value FROM preferences WHERE key='last'").fetchone()
    return asdict(SearchProfile.parse(json.loads(row[0]))) if row else dict(DEFAULTS)


def classify(stamp, bounds):
    if not stamp:
        return "unknown"
    published = datetime.fromisoformat(stamp)
    start, end = bounds
    if published.tzinfo is None:
        return "unknown"
    if published < start < published + timedelta(seconds=1):
        return "unknown"
    return "in_range" if start <= published and (end is None or published < end) else "outside"


def preview(
    db, profile, page, *, accepted_at=None, now=lambda: datetime.now(UTC), sleep=time.sleep
):
    """Call under the profile database lease. A trial visits one list and at most one post."""
    key = profile.identity()
    started = accepted_at or now()
    with db:
        db.execute("INSERT OR IGNORE INTO search_profiles VALUES (?,?)", (key, started.isoformat()))
        db.execute(
            "INSERT OR REPLACE INTO preferences VALUES ('last',?)",
            (json.dumps(asdict(profile), ensure_ascii=False),),
        )
    started = datetime.fromisoformat(
        db.execute("SELECT started FROM search_profiles WHERE scope=?", (key,)).fetchone()[0]
    )
    bounds = profile.bounds(started)
    result = dict(
        version=PUBLIC_VERSION,
        browser=profile.browser,
        gallery_type=profile.kind,
        search_type=SEARCH_TYPES[profile.search],
        date_mode=MODES[profile.mode],
        status="waiting",
        stage="list",
        list_pages=0,
        detail_pages=0,
        saved_files=0,
    )

    def record_failure(error):
        result.update(
            status="inspection_failed",
            error_type=type(error).__name__,
            error_code=_error_code(error),
        )

    def set_due(value):
        result["next_request_kst"] = value.astimezone(SEOUL).isoformat()
        with db:
            db.execute(
                "INSERT OR REPLACE INTO preferences VALUES ('next_request',?)", (value.isoformat(),)
            )

    def visit(url, *, wait_for_slot=False):
        before = now()
        row = db.execute("SELECT value FROM preferences WHERE key='next_request'").fetchone()
        if row and (due := datetime.fromisoformat(row[0])) > before:
            result["next_request_kst"] = due.astimezone(SEOUL).isoformat()
            remaining = due - before
            if not wait_for_slot or remaining > INTERVAL:
                return False
            result["startup_wait_seconds"] = remaining.total_seconds()
            sleep(remaining.total_seconds())
            before = now()
            if before < due:
                return False
        set_due(before + INTERVAL)
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        except Exception as error:
            set_due(now() + INTERVAL)
            record_failure(error)
            return False
        finished = now()
        status = response.status if response else None
        server = retry_after(response.header_value("retry-after"), finished) if response else None
        due = max(finished + INTERVAL, server or finished)
        set_due(due)
        result.update(http_status=status, next_request_kst=due.astimezone(SEOUL).isoformat())
        if server or status == 429:
            result["status"] = "server_wait"
            return False
        if status != 200:
            result["status"] = "http_error"
            return False
        return True

    if not visit(profile.url(), wait_for_slot=True):
        return result
    try:
        listing = inspect_list(
            page,
            expected_url=profile.url(),
            search_type=profile.search,
            full_dates=True,
            observed_at=now(),
        )
    except Exception as error:
        record_failure(error)
        return result
    finally:
        set_due(now() + INTERVAL)
    result.update(
        list_pages=1,
        layout=listing["layout_status"],
        list_status=listing["status"],
        ordinary_rows=len(listing["rows"]),
        excluded_rows=len(listing["excluded_rows"]),
        rows_complete=listing["rows_complete"],
        in_range=0,
        outside=0,
        unknown=0,
    )
    if listing["status"] not in {"observed", "empty"} or listing["counts"]["list_containers"] != 1:
        return result | {"status": "list_requires_review"}
    checked = "page_checked" if listing["rows_complete"] else "partial_page"
    eligible, unknown = [], []
    for row in listing["rows"]:
        decision = classify(_published(row["published_at_raw"])[0], bounds)
        result[decision] += 1
        if (
            decision == "outside"
            or db.execute(
                "SELECT 1 FROM inspected_posts WHERE scope=? AND post=?", (key, row["post_id"])
            ).fetchone()
        ):
            continue
        (eligible if decision == "in_range" else unknown).append(row)
    candidates = eligible or unknown
    if not candidates:
        return result | {"status": checked}
    row = candidates[0]
    result["stage"] = "post"
    due = datetime.fromisoformat(result["next_request_kst"])
    sleep(max(0, (due - now()).total_seconds()))
    if not visit(row["canonical_url"]):
        return result
    result["detail_pages"] = 1
    try:
        expected = row["canonical_url"]
        if validate_post_url(page.url)["canonical_url"] != expected:
            raise ValueError("Post identity changed")
        published = page.locator(".gallview_head .gall_date").evaluate(
            "node => node.getAttribute('title') || node.textContent.trim()", timeout=10_000
        )
        stamp = _published(published)[0]
        decision = classify(stamp, bounds)
        if decision == "in_range":
            post = inspect_post(page, expected_url=expected, observed_at=now(), include_dccon=False)
            if post["published_at"] != stamp:
                return result | {"status": "post_date_uncertain"}
            counts = post["image_counts"]
        if validate_post_url(page.url)["canonical_url"] != expected:
            raise ValueError("Post identity changed")
    except Exception as error:
        record_failure(error)
        return result
    finally:
        set_due(now() + INTERVAL)
    result["post_date_decision"] = decision
    if decision == "unknown":
        return result | {"status": "post_date_uncertain"}
    if decision == "in_range":
        result.update(
            body_images=counts["included_unique"],
            excluded_images=counts["excluded"],
            pending_images=counts["pending"],
        )
        if counts["pending"]:
            return result | {"status": "images_pending"}
    with db:
        db.execute(
            "INSERT OR IGNORE INTO inspected_posts VALUES (?,?,?,?,?)",
            (key, row["post_id"], stamp, decision, result.get("body_images", 0)),
        )
    return result | {"status": checked}


def run_setup(work_root: Path):
    from playwright.sync_api import sync_playwright

    from image_monitor.search_setup_ui import choose_profile

    work_root = _plain_path(work_root)
    work_root.mkdir(parents=True, exist_ok=True)
    path = work_root / "search-profiles.sqlite"
    with closing(open_profiles(path)) as db, sync_playwright() as driver:
        executables = {}
        for name in ("chrome", "edge"):
            try:
                executables[name] = browser_executable(name)
            except RuntimeError:
                continue
        if not executables:
            raise ValueError("Chrome 또는 Edge를 설치한 뒤 다시 실행하세요.")
        selected = choose_profile(driver, executables, last_settings(db))
        if selected is None:
            return {"status": "cancelled", "version": PUBLIC_VERSION}
        profile, accepted_at = selected
        with watch_run_lock(path, MONITOR_SCOPE):
            browser = driver.chromium.launch(
                executable_path=str(executables[profile.browser]), headless=True, timeout=30_000
            )
            try:
                return preview(
                    db, profile, browser.new_page(accept_downloads=False), accepted_at=accepted_at
                )
            finally:
                browser.close()


def summary_ko(result):
    messages = {
        "page_checked": "첫 페이지 시험을 마쳤습니다.",
        "partial_page": "첫 쪽에 식별하지 못한 행이 남았습니다.",
        "cancelled": "설정 창을 닫았습니다.",
        "waiting": "직전 요청의 대기 시간이 남았습니다.",
        "server_wait": "서버 대기 요청으로 시험을 마쳤습니다.",
        "http_error": "사이트가 정상 응답을 반환하지 않았습니다.",
        "list_requires_review": "검색 결과 목록을 식별할 수 없습니다.",
        "post_date_uncertain": "본문 작성 시각을 확정할 수 없습니다.",
        "images_pending": "로딩 또는 확인이 끝나지 않은 본문 이미지가 있습니다.",
        "inspection_failed": "페이지 확인 중 중단했습니다.",
        "setup_failed": "설정 또는 브라우저 실행 단계에서 중단했습니다.",
    }
    parts = [messages[result["status"]]]
    if result["status"] in {"waiting", "server_wait"} and "next_request_kst" in result:
        parts.append(f"다음 요청 가능 시각 {result['next_request_kst']} (한국 시간).")
    if "startup_wait_seconds" in result:
        parts.append(f"시작 시 예약된 대기 시간 {result['startup_wait_seconds']:.1f}초.")
    if "ordinary_rows" in result:
        parts.append(
            f"일반 글 {result['ordinary_rows']}건 중 목록 날짜 기준 범위 안 "
            f"{result['in_range']}건, 밖 {result['outside']}건, 미확정 {result['unknown']}건."
        )
    if result.get("detail_pages"):
        parts.append(f"본문 방문 {result['detail_pages']}건.")
    if "body_images" in result:
        parts.append(
            f"본문 이미지 {result['body_images']}개, 제외 {result['excluded_images']}개, "
            f"확인 대기 {result['pending_images']}개."
        )
    return " ".join(parts)
