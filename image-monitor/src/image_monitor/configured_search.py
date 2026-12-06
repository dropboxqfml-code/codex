"""Bounded first-page search and publication-time check for a user-selected scope."""

import json
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from functools import partial
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from image_monitor import PUBLIC_VERSION
from image_monitor.artifact_files import _plain_path
from image_monitor.dcinside import (
    HOST,
    DCSnapshotError,
    _published,
    inspect_post,
    validate_post_url,
)
from image_monitor.image_responses import (
    BodyImageServerWait,
    body_server_wait,
    check_body_server_wait,
    name_evidence,
    observe_image_responses,
)
from image_monitor.list_inspection import _adjacent_latest_link
from image_monitor.list_links import LIST_PATHS, SEARCH_TYPES, build_list_url, validate_list_url
from image_monitor.native_probe import browser_executable
from image_monitor.paths import SEOUL
from image_monitor.retry import retry_after
from image_monitor.search_list import inspect_list, recognized_special_row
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
SCOPE_FIELDS = ("kind", "gallery", "search", "keyword", "mode", "start", "end")
MODES = {"new": "지금부터 새 글만", "period": "지정 기간만", "since": "지정일부터 계속"}
MONITOR_LIMITS = {
    "monitor": None,
    "monitor_twice": 2,
    "monitor_ten": 10,
    "monitor_session": None,
    "monitor_session_twice": 2,
    "monitor_session_ten": 10,
    "monitor_until_save": 10,
}
INTERVAL = timedelta(seconds=60)
POST_RETRY_DELAY = timedelta(hours=1)
BACKLOG_LIMIT = 10


@dataclass
class Image503Retry:
    # Keep the interrupted post local to the trial worker, outside the public report.
    post: str | None = None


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
            [getattr(self, field) for field in SCOPE_FIELDS],
            ensure_ascii=False,
        )


def _open_native_file_history(db):
    """Retain complete dialog observations that can distinguish an earlier response."""
    columns = {c[1]: c[5] for c in db.execute("PRAGMA table_info(native_saved_files)")}
    # Old releases retained at most one observation per browser, post and image.
    migrate = bool(columns) and not columns.get("sha256")
    if migrate:
        db.execute("ALTER TABLE native_saved_files RENAME TO previous_native_saved_files")
    db.execute("""CREATE TABLE IF NOT EXISTS native_saved_files (
        browser TEXT NOT NULL, version TEXT NOT NULL, post_url TEXT NOT NULL,
        stable_key TEXT NOT NULL, published TEXT NOT NULL, source TEXT NOT NULL,
        body_order INTEGER NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
        mime TEXT NOT NULL, filename TEXT NOT NULL, sha256 TEXT NOT NULL, relative_path TEXT,
        comparison_only INTEGER NOT NULL DEFAULT 0, stem_only INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(browser,post_url,version,published,stable_key,source,body_order,
                    width,height,mime,sha256,filename)
    ) WITHOUT ROWID""")
    if migrate:
        relative = "relative_path" if "relative_path" in columns else "filename"
        db.execute(f"""INSERT INTO native_saved_files
                   (browser,version,post_url,stable_key,published,source,body_order,width,height,
                    mime,filename,sha256,relative_path)
                   SELECT browser,version,post_url,stable_key,published,source,body_order,
                          width,height,mime,filename,sha256,{relative}
                   FROM previous_native_saved_files""")
        db.execute("DROP TABLE previous_native_saved_files")
    elif columns:
        for field in ("comparison_only", "stem_only"):
            if field not in columns:
                db.execute(
                    f"ALTER TABLE native_saved_files ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0"
                )


def open_profiles(path):
    db = sqlite3.connect(_plain_path(path))
    db.executescript("""
        CREATE TABLE IF NOT EXISTS search_profiles (
            scope TEXT PRIMARY KEY, started TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS gallery_names (
            kind TEXT NOT NULL, gallery TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(kind,gallery)
        );
        CREATE TABLE IF NOT EXISTS gallery_storage_alerts (
            kind TEXT NOT NULL, gallery TEXT NOT NULL, mib INTEGER NOT NULL CHECK(mib > 0),
            PRIMARY KEY(kind,gallery)
        );
        CREATE TABLE IF NOT EXISTS preferences (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS search_candidates (
            scope TEXT NOT NULL, post TEXT NOT NULL, first_seen TEXT NOT NULL,
            uncertain INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            unavailable INTEGER NOT NULL DEFAULT 0, picture_marker INTEGER NOT NULL DEFAULT 0,
            retry_after_utc TEXT NOT NULL DEFAULT '',
            date_position_candidate INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(scope, post)
        );
        CREATE INDEX IF NOT EXISTS candidate_turn ON search_candidates
            (scope, unavailable, attempts, first_seen, uncertain);
        CREATE TABLE IF NOT EXISTS inspected_posts (
            scope TEXT NOT NULL, post TEXT NOT NULL, published TEXT NOT NULL,
            decision TEXT NOT NULL, image_count INTEGER NOT NULL, PRIMARY KEY(scope, post)
        );
        CREATE TABLE IF NOT EXISTS search_body_images (
            scope TEXT NOT NULL, post TEXT NOT NULL, stable_key TEXT NOT NULL,
            post_url TEXT NOT NULL, body_order INTEGER NOT NULL, display_url TEXT NOT NULL,
            width INTEGER NOT NULL, height INTEGER NOT NULL, observed TEXT NOT NULL,
            browser TEXT NOT NULL, response_status TEXT NOT NULL, header_name TEXT,
            PRIMARY KEY(scope, post, stable_key)
        );
        CREATE INDEX IF NOT EXISTS body_image_by_post
            ON search_body_images(post,stable_key,browser);
        CREATE TABLE IF NOT EXISTS image_collection_results (
            scope TEXT NOT NULL, post TEXT NOT NULL, stable_key TEXT NOT NULL,
            browser TEXT NOT NULL, outcome TEXT NOT NULL, held_sha256 TEXT,
            PRIMARY KEY(scope,post,stable_key,browser)
        );
        CREATE TABLE IF NOT EXISTS saved_response_files (
            scope TEXT NOT NULL, post TEXT NOT NULL, stable_key TEXT NOT NULL,
            browser TEXT NOT NULL, body_order INTEGER NOT NULL, relative_path TEXT NOT NULL,
            sha256 TEXT NOT NULL, PRIMARY KEY(scope,post,stable_key,browser)
        );
        CREATE TABLE IF NOT EXISTS saved_reference_holds (
            scope TEXT NOT NULL, browser TEXT NOT NULL, post TEXT NOT NULL,
            retry_after_utc TEXT NOT NULL, PRIMARY KEY(scope,browser,post)
        );
        CREATE TABLE IF NOT EXISTS period_scan_progress (
            scope TEXT PRIMARY KEY, page INTEGER NOT NULL, search_pos TEXT,
            boundary TEXT NOT NULL, previous_windows TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS period_lookup_days (
            scope TEXT PRIMARY KEY, lookup_day TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS search_list_heads (
            scope TEXT PRIMARY KEY, posts TEXT NOT NULL, unresolved INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS search_unresolved_windows (
            scope TEXT NOT NULL, observed TEXT NOT NULL, previous_head TEXT NOT NULL,
            current_head TEXT NOT NULL, reason TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS search_gap_progress (
            scope TEXT NOT NULL, observed TEXT NOT NULL, previous_head TEXT NOT NULL,
            current_head TEXT NOT NULL, attempted TEXT NOT NULL, page_url TEXT,
            page_ids TEXT NOT NULL, started INTEGER NOT NULL, connected INTEGER NOT NULL,
            seek_url TEXT,
            PRIMARY KEY(scope,observed,previous_head,current_head)
        );
        CREATE TABLE IF NOT EXISTS name_recovery_visits (
            scope TEXT NOT NULL, browser TEXT NOT NULL, post TEXT NOT NULL,
            attempted TEXT NOT NULL, PRIMARY KEY(scope,browser,post)
        );
        CREATE TABLE IF NOT EXISTS name_recovery_probes (
            scope TEXT NOT NULL, browser TEXT NOT NULL, post TEXT NOT NULL,
            PRIMARY KEY(scope,browser)
        );
        CREATE TABLE IF NOT EXISTS image_name_checks (
            scope TEXT NOT NULL, post TEXT NOT NULL, stable_key TEXT NOT NULL,
            browser TEXT NOT NULL,
            checked TEXT NOT NULL, dialog_text TEXT NOT NULL, filter_extension TEXT,
            candidate_names TEXT NOT NULL,
            comparison TEXT NOT NULL, PRIMARY KEY(scope, post, stable_key, browser)
        );
    """)
    with db:
        # Serialize the schema check with another settings window opening the same database.
        db.execute("BEGIN IMMEDIATE")
        outcome_columns = {c[1] for c in db.execute("PRAGMA table_info(image_collection_results)")}
        if "held_sha256" not in outcome_columns:
            db.execute("ALTER TABLE image_collection_results ADD COLUMN held_sha256 TEXT")
        _open_native_file_history(db)
        # Pre-alpha.127 native saves could have a verified filename and digest but
        # no search-specific receipt. Preserve that base evidence before a new
        # measurement replaces the only native row for the image.
        db.execute("""CREATE TABLE IF NOT EXISTS legacy_native_base_files AS
                   SELECT browser,post_url,stable_key,published,source,body_order,filename,sha256
                   FROM native_saved_files
                   WHERE comparison_only=0 AND COALESCE(relative_path,filename)=filename""")
        db.execute("""CREATE INDEX IF NOT EXISTS legacy_native_base_lookup
                   ON legacy_native_base_files(browser,post_url,stable_key)""")
        gap_columns = {c[1] for c in db.execute("PRAGMA table_info(search_gap_progress)")}
        if "seek_url" not in gap_columns:
            db.execute("ALTER TABLE search_gap_progress ADD COLUMN seek_url TEXT")
        columns = {c[1] for c in db.execute("PRAGMA table_info(search_candidates)")}
        if "found_during_save" not in columns:
            db.execute(
                "ALTER TABLE search_candidates ADD COLUMN found_during_save"
                " INTEGER NOT NULL DEFAULT 0"
            )
        db.execute("""CREATE INDEX IF NOT EXISTS during_save_candidates ON search_candidates
                   (scope, length(post) DESC, post DESC) WHERE found_during_save=1
                   AND attempts=0 AND unavailable=0 AND uncertain=0""")
        if "picture_marker" not in columns:
            db.execute(
                "ALTER TABLE search_candidates ADD COLUMN picture_marker INTEGER NOT NULL DEFAULT 0"
            )
        if "date_position_candidate" not in columns:
            db.execute(
                "ALTER TABLE search_candidates ADD COLUMN date_position_candidate"
                " INTEGER NOT NULL DEFAULT 0"
            )
        if "retry_after_utc" not in columns:
            db.execute(
                "ALTER TABLE search_candidates ADD COLUMN retry_after_utc TEXT NOT NULL DEFAULT ''"
            )
        db.execute("""CREATE INDEX IF NOT EXISTS pending_picture_turn
                   ON search_candidates(scope,first_seen,uncertain)
                   WHERE unavailable=0 AND attempts=0 AND picture_marker=1""")
        db.execute("""CREATE INDEX IF NOT EXISTS candidate_age_turn ON search_candidates
                   (scope, julianday(first_seen), attempts, uncertain) WHERE unavailable=0""")
        first_inventory = db.execute(
            "INSERT OR IGNORE INTO preferences VALUES ('image_inventory_version','1')"
        )
        if first_inventory.rowcount:
            # Earlier releases retained the count only. Revisit those posts exactly once
            # through the normal bounded candidate loop, even after they leave page one.
            db.execute(
                """INSERT OR IGNORE INTO search_candidates(scope,post,first_seen,uncertain)
                   SELECT scope,post,?,0 FROM inspected_posts
                   WHERE decision='in_range' AND image_count>0""",
                (datetime.now(UTC).isoformat(),),
            )
        first_response_retry = db.execute(
            "INSERT OR IGNORE INTO preferences VALUES ('rejected_image_response_requeue','1')"
        )
        if first_response_retry.rowcount:
            # Older collectors completed posts even when an image response failed validation.
            db.execute(
                """INSERT OR IGNORE INTO search_candidates(scope,post,first_seen,uncertain)
                   SELECT DISTINCT p.scope,p.post,?,0 FROM inspected_posts p
                   JOIN search_body_images i USING(scope,post)
                   JOIN image_collection_results r USING(scope,post,stable_key,browser)
                   WHERE p.decision='in_range'
                     AND r.outcome IN ('invalid_image_bytes','reference_changed')""",
                (datetime.now(UTC).isoformat(),),
            )
    return db


def last_settings(db):
    row = db.execute("SELECT value FROM preferences WHERE key='last'").fetchone()
    return asdict(SearchProfile.parse(json.loads(row[0]))) if row else dict(DEFAULTS)


RECENT_GALLERY_LIMIT = 8


def recent_galleries(db):
    row = db.execute("SELECT value FROM preferences WHERE key='recent_galleries'").fetchone()
    if row:
        return [tuple(item) for item in json.loads(row[0])]

    # Older profiles retain their first start time; only the last selection has usage order.
    galleries = []
    if db.execute("SELECT 1 FROM preferences WHERE key='last'").fetchone():
        last = last_settings(db)
        galleries.append((last["kind"], last["gallery"]))
    for (scope,) in db.execute(
        "SELECT scope FROM search_profiles ORDER BY started DESC, rowid DESC"
    ):
        fields = json.loads(scope)
        gallery = tuple(fields[:2])
        if gallery not in galleries:
            galleries.append(gallery)
            if len(galleries) == RECENT_GALLERY_LIMIT:
                break
    return galleries


def remember_gallery(db, profile):
    selected = (profile.kind, profile.gallery)
    with db:
        db.execute("BEGIN IMMEDIATE")
        history = [selected] + [g for g in recent_galleries(db) if g != selected]
        db.execute(
            "INSERT OR REPLACE INTO preferences VALUES ('recent_galleries', ?)",
            (json.dumps(history[:RECENT_GALLERY_LIMIT]),),
        )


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


def record_failure(result, error):
    result.update(
        status="inspection_failed",
        error_type=type(error).__name__,
        error_code=_error_code(error),
    )


def set_due(db, result, value, *, checkpoint=None):
    """Commit the deadline and any associated recovery checkpoint together."""
    with db:
        db.execute(
            "INSERT OR REPLACE INTO preferences VALUES ('next_request',?)", (value.isoformat(),)
        )
        if checkpoint is not None:
            checkpoint()
    result["next_request_kst"] = value.astimezone(SEOUL).isoformat()


def _has_deleted_notice(page, response_url, expected):
    try:
        if validate_post_url(response_url)["canonical_url"] != expected:
            return False
    except ValueError:
        return False
    return page.evaluate(
        r"""url => {
            if (location.href !== url || !document.body ||
                document.querySelector('.gallview_head, .write_div, .gall_list')) return false;
            const patterns = [
                /^삭제된 (게시물|게시글|글)입니다$/,
                /^(게시물|게시글|글)이 삭제되었습니다$/,
                /^(삭제되었거나 )?존재하지 않는 (게시물|게시글|글)입니다$/,
            ];
            const nodes = [document.body, ...document.querySelectorAll(
                'main [role="alert"], .box_infotxt, .error_txt, .exception_box p')];
            return nodes.some(node => {
                if (!node.checkVisibility({visibilityProperty: true, opacityProperty: true}))
                    return false;
                const text = node.innerText.replace(/\s+/g, ' ').trim().replace(/[.!]$/, '');
                return patterns.some(pattern => pattern.test(text));
            });
        }""",
        response_url,
    )


def _start_request(db, result, now, sleep, wait_for_slot, stop_requested):
    before = now()
    row = db.execute("SELECT value FROM preferences WHERE key='next_request'").fetchone()
    if row and (due := datetime.fromisoformat(row[0])) > before:
        result["next_request_kst"] = due.astimezone(SEOUL).isoformat()
        remaining = due - before
        if not wait_for_slot or remaining > INTERVAL:
            return False
        field = {
            "second_list": "second_page_wait_seconds",
            "third_list": "third_page_wait_seconds",
        }.get(result.get("stage"), "startup_wait_seconds")
        result[field] = remaining.total_seconds()
        sleep(remaining.total_seconds())
        before = now()
        if stop_requested and stop_requested():
            result["status"] = "cancelled"
            return False
        if before < due:
            return False
    set_due(db, result, before + INTERVAL)
    return True


def _response_ok(db, result, status, retry_header, finished, *, on_server_wait=None):
    server = retry_after(retry_header, finished)
    due = max(finished + INTERVAL, server or finished)
    waiting = server is not None or status in (429, 503)
    set_due(db, result, due, checkpoint=on_server_wait if waiting else None)
    result["http_status"] = status
    if waiting:
        result["status"] = "server_wait"
        return False
    if status != 200:
        result["status"] = "http_error"
        return False
    return True


def visit(
    db,
    result,
    page,
    url,
    *,
    now,
    sleep,
    wait_for_slot=False,
    stop_requested=None,
    identify_missing=False,
    on_server_wait=None,
):
    if not _start_request(db, result, now, sleep, wait_for_slot, stop_requested):
        return False
    if result.get("stage") == "list":
        result.setdefault("first_list_request_kst", now().astimezone(SEOUL).isoformat())
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
    except Exception as error:
        set_due(db, result, now() + INTERVAL)
        record_failure(result, error)
        return False
    finished = now()
    status = response.status if response else None
    retry_header = response.header_value("retry-after") if response else None
    if not _response_ok(db, result, status, retry_header, finished, on_server_wait=on_server_wait):
        if result["status"] == "http_error" and identify_missing and status in (404, 410):
            try:
                final = validate_post_url(response.url)["canonical_url"]
            except ValueError:
                result["missing_response_target"] = "other_page"
            else:
                result["missing_response_target"] = (
                    "same_post" if final == url else "different_post"
                )
        return False
    if identify_missing:
        try:
            deleted = _has_deleted_notice(page, response.url, url)
        except Exception as error:
            record_failure(result, error)
            return False
        if deleted:
            result.update(status="deleted_post_notice", missing_response_target="same_post")
            return False
    return True


def _read_list(
    db,
    profile,
    page,
    url,
    result,
    now,
    sleep,
    stop_requested,
    *,
    scoped_pagination=False,
    wait_for_slot=True,
    visit_document=visit,
):
    if stop_requested and stop_requested():
        result["status"] = "cancelled"
        return None
    if not visit_document(
        db,
        result,
        page,
        url,
        now=now,
        sleep=sleep,
        wait_for_slot=wait_for_slot,
        stop_requested=stop_requested,
    ):
        return None
    try:
        return inspect_list(
            page,
            expected_url=url,
            search_type=profile.search,
            full_dates=True,
            capture_gallery_name=True,
            period_pagination=result.get("stage") == "period_list" or scoped_pagination,
            observed_at=now(),
        )
    except Exception as error:
        record_failure(result, error)
        return None
    finally:
        set_due(db, result, now() + INTERVAL)


def _pending_count(db, key):
    return db.execute(
        "SELECT COUNT(*) FROM search_candidates WHERE scope=? AND unavailable=0", (key,)
    ).fetchone()[0]


def _queue_rows(
    db,
    key,
    rows,
    bounds,
    first_seen,
    result,
    prefer_fresh=False,
    session_start=None,
    *,
    from_date_position=False,
    during_save=False,
):
    fresh = []
    list_end = (
        datetime.fromisoformat(first_seen) + timedelta(microseconds=1) if session_start else None
    )
    result["picture_marker_rows"] = 0
    if session_start is not None:
        result.update(session_filtered_rows=0, session_before_start_rows=0)
    with db:
        for row in rows:
            post_id = row["post_id"]
            stamp = _published(row["published_at_raw"])[0]
            decision = classify(stamp, bounds)
            result[decision] += 1
            if session_start is not None and (
                decision != "in_range" or classify(stamp, (session_start, list_end)) != "in_range"
            ):
                result["session_filtered_rows"] += 1
                if classify(stamp, (session_start, None)) == "outside":
                    result["session_before_start_rows"] += 1
                db.execute("DELETE FROM session_posts WHERE post=? AND rejected=0", (post_id,))
                continue
            if decision == "outside":
                if "before_start" in result and classify(stamp, (bounds[0], None)) == "outside":
                    result["before_start"] += 1
                continue
            inserted = db.execute(
                """INSERT OR IGNORE INTO search_candidates
                    (scope,post,first_seen,uncertain,found_during_save)
                   SELECT ?,?,?,?,? WHERE NOT EXISTS
                   (SELECT 1 FROM inspected_posts WHERE scope=? AND post=?)""",
                (key, post_id, first_seen, decision == "unknown", during_save, key, post_id),
            )
            result["new_candidates"] += inserted.rowcount
            if from_date_position:
                db.execute(
                    "UPDATE search_candidates SET date_position_candidate=1"
                    " WHERE scope=? AND post=? AND unavailable=0 AND date_position_candidate=0",
                    (key, post_id),
                )
            if session_start is not None:
                db.execute(
                    """INSERT OR IGNORE INTO session_posts(post)
                       SELECT post FROM search_candidates
                       WHERE scope=? AND post=? AND unavailable=0""",
                    (key, post_id),
                )
            if row.get("picture_marker") is True:
                result["picture_marker_rows"] += 1
                db.execute(
                    """UPDATE search_candidates SET picture_marker=1
                              WHERE scope=? AND post=? AND unavailable=0 AND picture_marker=0""",
                    (key, post_id),
                )
            if prefer_fresh and inserted.rowcount and decision == "in_range":
                fresh.append(post_id)
    return fresh


def _check_head(
    db,
    profile,
    page,
    listing,
    present,
    bounds,
    result,
    now,
    sleep,
    stop_requested,
    session_start=None,
    *,
    visit_document=visit,
):
    key = profile.identity()
    row = db.execute(
        "SELECT posts,unresolved FROM search_list_heads WHERE scope=?", (key,)
    ).fetchone()
    previous = row[0] if row else "[]"
    baseline_before_start = False
    if session_start is not None:
        local = db.execute("SELECT posts FROM session_list_head").fetchone()
        if local:
            previous = local[0]
        elif result["session_before_start_rows"] == len(listing["rows"]):
            baseline_before_start = True
            previous = "[]"
    old = set(json.loads(previous))
    unresolved = row[1] if row else 0
    connected = db.execute(
        "SELECT count(*) FROM search_gap_progress WHERE scope=? AND connected=1", (key,)
    ).fetchone()[0]
    result["unresolved_windows"] = unresolved
    result["remaining_gaps"] = unresolved - connected
    status = "overlap" if old else "baseline"
    if baseline_before_start:
        status = "session_baseline"
    upgrade = (
        not old
        and not baseline_before_start
        and result["in_range"] > 0
        and db.execute("SELECT 1 FROM inspected_posts WHERE scope=? LIMIT 1", (key,)).fetchone()
        is not None
    )
    if (old and present.isdisjoint(old)) or upgrade:
        status = "baseline_no_verified_link" if upgrade else "no_verified_link"
        for position, no_overlap in (
            ("second", "no_overlap_in_two_pages"),
            ("third", "no_overlap_in_three_pages"),
        ):
            target = validate_list_url(listing["url"], search_type=profile.search)
            link = _adjacent_latest_link(target, listing)
            if "url" not in link:
                break
            result.update(stage=f"{position}_list", head_check="followup_pending")
            listing = _read_list(
                db,
                profile,
                page,
                link["url"],
                result,
                now,
                sleep,
                stop_requested,
                visit_document=visit_document,
            )
            if listing is None:
                return False
            result["list_pages"] += 1
            if (
                listing["status"] not in {"observed", "empty"}
                or listing["counts"]["list_containers"] != 1
            ):
                result["status"] = "list_requires_review"
                return False
            counts = dict(new_candidates=0, in_range=0, outside=0, unknown=0)
            _queue_rows(
                db,
                key,
                listing["rows"],
                bounds,
                now().isoformat(),
                counts,
                session_start=session_start,
            )
            result[f"{position}_page"] = counts
            if session_start is not None:
                result["session_filtered_rows"] += counts["session_filtered_rows"]
            result["picture_marker_rows"] += counts["picture_marker_rows"]
            result["new_candidates"] += counts["new_candidates"]
            result["pending_candidates"] = _pending_count(db, key)
            if not listing["rows_complete"]:
                result["status"] = "partial_page"
                return False
            if upgrade:
                status = "baseline_with_second"
                break
            if any(r["post_id"] in old for r in listing["rows"]):
                status = f"overlap_on_{position}"
                break
            status = no_overlap
    current_head = json.dumps(sorted(present))
    with db:
        if status in {"no_verified_link", "no_overlap_in_two_pages", "no_overlap_in_three_pages"}:
            # The regular monitor can later encounter the same pair of heads.
            added = db.execute(
                """INSERT INTO search_unresolved_windows
                   SELECT ?,?,?,?,? WHERE NOT EXISTS (
                       SELECT 1 FROM search_unresolved_windows
                       WHERE scope=? AND previous_head=? AND current_head=?)""",
                (
                    key,
                    now().isoformat(),
                    previous,
                    current_head,
                    status,
                    key,
                    previous,
                    current_head,
                ),
            )
            unresolved += added.rowcount
        if session_start is not None:
            db.execute("INSERT OR REPLACE INTO session_list_head VALUES(1,?)", (current_head,))
            if unresolved != (row[1] if row else 0):
                db.execute(
                    """INSERT INTO search_list_heads VALUES (?,'[]',?)
                       ON CONFLICT(scope) DO UPDATE SET unresolved=excluded.unresolved""",
                    (key, unresolved),
                )
        else:
            db.execute(
                "INSERT OR REPLACE INTO search_list_heads(scope,posts,unresolved) VALUES (?,?,?)",
                (key, current_head, unresolved),
            )
    result.update(
        head_check=status, unresolved_windows=unresolved, remaining_gaps=unresolved - connected
    )
    return True


def start_search(db, profile, accepted_at):
    key = profile.identity()
    with db:
        db.execute(
            "INSERT OR IGNORE INTO search_profiles VALUES (?,?)", (key, accepted_at.isoformat())
        )
        db.execute(
            "INSERT OR REPLACE INTO preferences VALUES ('last',?)",
            (json.dumps(asdict(profile), ensure_ascii=False),),
        )
    return datetime.fromisoformat(
        db.execute("SELECT started FROM search_profiles WHERE scope=?", (key,)).fetchone()[0]
    )


def _read_search_head(
    db,
    profile,
    page,
    bounds,
    result,
    now,
    sleep,
    stop_requested,
    visit_document,
    *,
    prefer_fresh,
    session_start,
    retry_partial_head,
    scoped_pagination,
    during_save=False,
):
    key = profile.identity()
    fresh = []
    result["new_candidates"] = 0
    for attempt in range(2 if retry_partial_head else 1):
        listing = _read_list(
            db,
            profile,
            page,
            profile.url(),
            result,
            now,
            sleep,
            stop_requested,
            visit_document=visit_document,
            scoped_pagination=scoped_pagination,
            wait_for_slot=not during_save or attempt > 0,
        )
        if listing is None:
            if attempt:
                result["partial_head"]["outcome"] = result["status"]
            return None, fresh
        result["list_pages"] += 1
        if attempt:
            result["partial_head"]["reread_pages"] = 1
        result.update(
            layout=listing["layout_status"],
            list_status=listing["status"],
            ordinary_rows=len(listing["rows"]),
            excluded_rows=len(listing["excluded_rows"]),
            rows_complete=listing["rows_complete"],
            in_range=0,
            outside=0,
            unknown=0,
        )
        if (
            listing["status"] not in {"observed", "empty"}
            or listing["counts"]["list_containers"] != 1
        ):
            result["status"] = "list_requires_review"
            if attempt:
                result["partial_head"]["outcome"] = result["status"]
            return None, fresh
        name = listing.get("gallery_name")
        result["gallery_name_observed"] = bool(name)
        if name:
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO gallery_names VALUES (?,?,?)",
                    (profile.kind, profile.gallery, name),
                )
        # A validated post can disappear between reads. Persist it immediately, but
        # use only the complete observation as evidence when changing the list head.
        fresh.extend(
            _queue_rows(
                db,
                key,
                listing["rows"],
                bounds,
                now().isoformat(),
                result,
                prefer_fresh,
                session_start,
                during_save=during_save,
            )
        )
        result["pending_candidates"] = _pending_count(db, key)
        if listing["rows_complete"] or not retry_partial_head:
            if attempt:
                result["partial_head"]["outcome"] = "recovered"
            return listing, fresh
        reasons = dict(
            Counter(
                row["reason"] for row in listing["excluded_rows"] if not recognized_special_row(row)
            )
        )
        if attempt:
            result["partial_head"].update(outcome="partial_page", second_reasons=reasons)
            result["status"] = "partial_page"
            break
        result["partial_head"] = dict(first_reasons=reasons, reread_pages=0)
    return None, fresh


def preview(
    db,
    profile,
    page,
    *,
    accepted_at=None,
    now=lambda: datetime.now(UTC),
    sleep=time.sleep,
    collect_root=None,
    batch=False,
    prefer_fresh=False,
    session_only=False,
    reserve_gap_turn=False,
    history_panel=None,
    reserve_retry_turn=False,
    image_503_retry=None,
    post_timer=time.monotonic,
    yield_after_slow_post=False,
    balance_followup_pages=False,
    retry_partial_head=False,
    stop_requested=None,
    visit_document=visit,
    test_save_pause=None,
    preferred_pair_post=None,
):
    """Read the current search under its lease, then collect a bounded set of queued posts."""
    if batch and collect_root is None:
        raise ValueError("Batch collection requires an output directory")
    key = profile.identity()
    started = start_search(db, profile, accepted_at or now())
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

    if batch:
        result["post_results"] = []
    if collect_root is not None:
        result["image_save_counts"] = {}
    session_start = accepted_at if session_only else None
    listing, fresh = _read_search_head(
        db,
        profile,
        page,
        bounds,
        result,
        now,
        sleep,
        stop_requested,
        visit_document,
        prefer_fresh=prefer_fresh,
        session_start=session_start,
        retry_partial_head=retry_partial_head,
        scoped_pagination=profile.mode == "since" and prefer_fresh and not session_only,
    )
    if listing is None:
        return result
    checked = "page_checked" if listing["rows_complete"] else "partial_page"
    present = {row["post_id"] for row in listing["rows"]}
    if prefer_fresh and present and listing["rows_complete"]:
        if not _check_head(
            db,
            profile,
            page,
            listing,
            present,
            bounds,
            result,
            now,
            sleep,
            stop_requested,
            session_start,
            visit_document=visit_document,
        ):
            return result
    limit = 3 if batch else 1
    if reserve_gap_turn and result.get("head_check") == "overlap" and result["remaining_gaps"]:
        limit = 1
        result["gap_turn_reserved"] = True
    elif (
        history_panel is not None
        and profile.mode == "since"
        and not session_only
        and bounds[0] < started
        and result["list_pages"] == 1
        and listing["rows_complete"]
    ):
        from image_monitor.period_scan import period_recheck_kst

        if due := period_recheck_kst(db, key, now()):
            result["history_recheck_kst"] = due
        else:
            # One current list, one post and up to two archive requests share four slots.
            limit = 1
            result["history_turn_reserved"] = True
    eligible_at = now().astimezone(UTC).isoformat()
    if session_only:
        rows = db.execute(
            """SELECT c.post FROM session_posts s JOIN search_candidates c ON c.post=s.post
               WHERE c.scope=? AND s.rejected=0 AND c.unavailable=0 AND c.retry_after_utc<=?
               ORDER BY c.attempts, c.picture_marker DESC, length(c.post) DESC, c.post DESC
               LIMIT ?""",
            (key, eligible_at, limit),
        )
        candidates = {post: "session" for (post,) in rows}
    else:
        candidates = _queued_candidates(db, key, eligible_at, limit)
        if preferred_pair_post is not None:
            preferred = _queued_candidates(
                db, key, eligible_at, 1, page_posts=[preferred_pair_post]
            )
            result["shared_candidate_selected"] = bool(preferred)
            if preferred:
                candidates = preferred
    if prefer_fresh and not session_only:
        priority = {}
        if reserve_retry_turn:
            query, params = _pending_query(key, None, False)
            due = None
            if image_503_retry and image_503_retry.post:
                due = db.execute(
                    _first_due_retry_sql(query + " AND post=?"),
                    (*params, image_503_retry.post, eligible_at),
                ).fetchone()
            if due is None:
                due = db.execute(_first_due_retry_sql(query), (*params, eligible_at)).fetchone()
            if due:
                priority[due[0]] = "due_retry"
        # An early list read can insert the newest candidate before the next regular cycle.
        early = db.execute(
            """SELECT post FROM search_candidates WHERE scope=? AND found_during_save=1
               AND attempts=0 AND unavailable=0 AND uncertain=0 AND retry_after_utc<=?
               ORDER BY length(post) DESC,post DESC LIMIT 1""",
            (key, eligible_at),
        ).fetchone()
        newest = max([*fresh, *early] if early else fresh, key=int, default="")
        if newest and len(priority) < limit:
            priority.setdefault(newest, "new")
        marked = db.execute(
            """SELECT post FROM search_candidates WHERE scope=? AND unavailable=0
               AND picture_marker=1 AND attempts=0 AND post<>? AND retry_after_utc<=?
               ORDER BY first_seen, uncertain, rowid LIMIT 1""",
            (key, newest, eligible_at),
        ).fetchone()
        if marked and len(priority) < limit:
            priority.setdefault(marked[0], "picture")
        if len(priority) < limit:
            oldest = db.execute(
                """SELECT post FROM search_candidates WHERE scope=? AND unavailable=0
                   AND retry_after_utc<=? AND julianday(first_seen) IS NOT NULL
                   ORDER BY julianday(first_seen), attempts, uncertain, rowid LIMIT ?""",
                (key, eligible_at, len(priority) + 1),
            ).fetchall()
            for (post_id,) in oldest:
                if post_id not in priority:
                    priority[post_id] = "oldest"
                    break
        for post_id in candidates:
            if len(priority) >= limit:
                break
            priority.setdefault(post_id, "queue")
        candidates = priority
    if balance_followup_pages and result["list_pages"] > 1:
        # A head check and its follow-ups share four request slots with post visits.
        post_slots = max(1, 4 - result["list_pages"])
        if len(candidates) > post_slots:
            picks = list(candidates.items())[:post_slots]
            if reserve_gap_turn:
                # Preserve the oldest-post turn even when follow-ups use the gap slots.
                oldest_pick = next(
                    (item for item in candidates.items() if item[1] == "oldest"), None
                )
                if oldest_pick and oldest_pick not in picks:
                    picks[-1] = oldest_pick
            result["followup_deferred_picks"] = len(candidates) - post_slots
            candidates = dict(picks)
    if prefer_fresh:
        result["pending_before_details"] = result["pending_candidates"]
    result = _collect_candidates(
        db,
        profile,
        page,
        bounds,
        collect_root,
        candidates,
        result,
        now,
        sleep,
        stop_requested,
        batch=batch,
        checked=checked,
        present=present,
        prefer_fresh=prefer_fresh,
        post_timer=post_timer,
        yield_after_slow_post=yield_after_slow_post,
        test_save_pause=test_save_pause,
        visit_document=visit_document,
        image_503_retry=image_503_retry,
        session_started_at=accepted_at if prefer_fresh else None,
        session_only=session_only,
    )
    if (
        result.get("history_turn_reserved")
        and result["status"] == "page_checked"
        and not result.get("yielded_after_slow_post")
        and not history_panel.stopped()
    ):
        from image_monitor.period_scan import scan_date_pages

        latest_due = datetime.fromisoformat(result["first_list_request_kst"]) + 4 * INTERVAL
        result["history_turn"] = scan_date_pages(
            db,
            profile,
            page,
            history_panel,
            (bounds[0], started),
            now,
            page_limit=2,
            head=listing,
            latest_due=latest_due,
            visit_document=visit_document,
        )
    return result


def _pending_query(key, post_range, retry_only, page_posts=None, date_position_only=False):
    query = " FROM search_candidates WHERE scope=? AND unavailable=0"
    if retry_only:
        query += " AND attempts>0"
    params = (key,)
    if date_position_only:
        query += " AND date_position_candidate=1"
    if page_posts is not None:
        query += " AND post IN (SELECT value FROM json_each(?))"
        params += (json.dumps(page_posts),)
    if post_range is None:
        return query, params
    low, high = post_range
    # Canonical decimal IDs may exceed SQLite's signed integer range.
    return query + " AND (length(post),post) BETWEEN (?,?) AND (?,?)", (
        *params,
        len(low),
        low,
        len(high),
        high,
    )


def _first_due_retry_sql(query):
    return (
        "SELECT post" + query + " AND retry_after_utc<>'' AND retry_after_utc<=?"
        " ORDER BY retry_after_utc, first_seen, rowid LIMIT 1"
    )


def _queued_candidates(
    db,
    key,
    eligible_at,
    limit,
    *,
    post_range=None,
    retry_only=False,
    page_posts=None,
    date_position_only=False,
):
    query, params = _pending_query(key, post_range, retry_only, page_posts, date_position_only)
    order = "first_seen" if post_range is None else "first_seen DESC"
    sort = f"attempts, {order}, uncertain, rowid"
    priority = "0"
    args = (*params, eligible_at, limit)
    if date_position_only:
        # Reserve one place in this batch. The retry and the regular picks must
        # come from the same eligible queue, including any page/range filters.
        priority = f"post IS ({_first_due_retry_sql(query)})"
        sort = "due_retry DESC, " + sort
        args = (*params, eligible_at, *args)
    queue = db.execute(
        f"SELECT post, {priority} AS due_retry"
        + query
        + f" AND retry_after_utc<=? ORDER BY {sort} LIMIT ?",
        args,
    )
    return {post: "due_retry" if due_retry else "queue" for post, due_retry in queue}


def collect_backlog(
    db,
    profile,
    page,
    root,
    panel,
    *,
    connected_only=False,
    retry_only=False,
    page_posts=None,
    date_position_only=False,
    now=lambda: datetime.now(UTC),
):
    key = profile.identity()
    result = dict(
        version=PUBLIC_VERSION,
        browser=profile.browser,
        status="queue_empty",
        stage="queue",
        queue_limit=BACKLOG_LIMIT,
        initial_pending=0,
        pending_candidates=0,
        list_pages=0,
        detail_pages=0,
        saved_files=0,
        new_candidates=0,
        image_save_counts={},
        post_results=[],
    )
    post_range = None
    if date_position_only:
        result["backlog_scope"] = "date_position"
    if page_posts is not None:
        result["backlog_scope"] = "selected_page"
    if connected_only or retry_only:
        from image_monitor.search_gap import gap_post_range

        result["backlog_scope"] = (
            "latest_connected_gap_retries" if retry_only else "latest_connected_gap"
        )
        row = db.execute(
            """SELECT previous_head,current_head FROM search_gap_progress
               WHERE scope=? AND connected=1 ORDER BY attempted DESC,observed DESC LIMIT 1""",
            (key,),
        ).fetchone()
        if row is None:
            return result | {"status": "no_connected_gap"}
        post_range = tuple(str(n) for n in gap_post_range(json.loads(row[0]), json.loads(row[1])))
    query, params = _pending_query(key, post_range, retry_only, page_posts, date_position_only)
    pending, earliest = db.execute(
        "SELECT count(*),min(retry_after_utc)" + query, params
    ).fetchone()
    result.update(initial_pending=pending, pending_candidates=pending)
    if not pending:
        return result
    (started,) = db.execute("SELECT started FROM search_profiles WHERE scope=?", (key,)).fetchone()
    candidates = _queued_candidates(
        db,
        key,
        now().astimezone(UTC).isoformat(),
        BACKLOG_LIMIT,
        post_range=post_range,
        retry_only=retry_only,
        page_posts=page_posts,
        date_position_only=date_position_only,
    )
    if not candidates:
        return result | {
            "status": "queue_deferred",
            "next_candidate_kst": datetime.fromisoformat(earliest).astimezone(SEOUL).isoformat(),
        }
    row = db.execute("SELECT value FROM preferences WHERE key='next_request'").fetchone()
    if row:
        due = datetime.fromisoformat(row[0])
        result["next_request_kst"] = due.astimezone(SEOUL).isoformat()
        if due - now() > INTERVAL:
            return result | {"status": "waiting"}
    return _collect_candidates(
        db,
        profile,
        page,
        profile.bounds(datetime.fromisoformat(started)),
        root,
        candidates,
        result,
        now,
        panel.wait,
        panel.stopped,
        panel=panel,
        batch=True,
    )


def _collect_candidates(
    db,
    profile,
    page,
    bounds,
    collect_root,
    candidates,
    result,
    now,
    sleep,
    stop_requested,
    *,
    batch,
    checked="page_checked",
    image_503_retry=None,
    present=None,
    prefer_fresh=False,
    session_started_at=None,
    session_only=False,
    post_timer=time.monotonic,
    yield_after_slow_post=False,
    panel=None,
    visit_document=visit,
    test_save_pause=None,
):
    result["status"] = checked
    for post_id, reason in candidates.items():
        turn = dict(status="waiting", stage="post", detail_pages=0, saved_files=0)
        if prefer_fresh:
            turn["prioritized_new_post"] = reason == "new"
        if prefer_fresh or reason == "due_retry":
            turn["selection_reason"] = reason
        if present is not None:
            turn["candidate_on_current_page"] = post_id in present
        if panel is not None:
            panel.update(
                f"이번 수집 {len(result['post_results']) + 1}/{len(candidates)}번째 글"
                f" · 남은 대기 글 {result['pending_candidates']}건 · 저장 {result['saved_files']}장"
            )
        if "next_request_kst" in result:
            turn["next_request_kst"] = result["next_request_kst"]
            due = datetime.fromisoformat(turn["next_request_kst"])
            sleep(max(0, (due - now()).total_seconds()))
        if stop_requested and stop_requested():
            result["status"] = "cancelled"
            break
        started = post_timer() if prefer_fresh else None
        try:
            turn = _inspect_candidate(
                db,
                profile,
                page,
                post_id,
                bounds,
                turn,
                collect_root,
                now,
                sleep,
                session_started_at,
                session_only,
                stop_requested=stop_requested,
                visit_document=visit_document,
                test_save_pause=test_save_pause,
            )
        except Exception as error:
            if not batch:
                raise
            record_failure(turn, error)
        if image_503_retry is not None:
            if image_503_retry.post == post_id and reason == "due_retry":
                turn["retried_after_image_503"] = True
            elif turn["status"] == "server_wait" and turn.get("image_http_status") == 503:
                image_503_retry.post = post_id
        if started is not None:
            turn["post_work_seconds"] = post_timer() - started
        for observation in turn.get("during_save_lists", ()):
            result["pending_candidates"] += observation["new_candidates"]
        if turn["status"] == "page_checked":
            if turn.get("missing_post_outcome") != "deferred" and not turn.get("session_skipped"):
                result["pending_candidates"] -= 1
                if session_only:
                    with db:
                        db.execute("DELETE FROM session_posts WHERE post=?", (post_id,))
            turn["status"] = checked
        if not batch:
            if turn["status"] == "image_response_pending":
                turn["status"] = "collection_retry"
            return result | turn
        field = {
            "images_pending": "image_deferred_posts",
            "post_structure_unconfirmed": "structure_deferred_posts",
            "image_response_pending": "response_deferred_posts",
        }.get(turn["status"])
        if (
            profile.mode == "period"
            and not session_only
            and turn["status"] == "post_date_uncertain"
        ):
            field = "date_deferred_posts"
        if field:
            turn["post_retry_after_kst"] = _defer_post(db, profile.identity(), post_id, now())
            result[field] = result.get(field, 0) + 1
            status = checked
        else:
            status = turn["status"]
        result["post_results"].append(turn)
        result.update(status=status, stage="post")
        for field in ("next_request_kst", "http_status", "image_http_status"):
            if field in turn:
                result[field] = turn[field]
            else:
                result.pop(field, None)
        for field in (
            "detail_pages",
            "saved_files",
            "body_images",
            "excluded_images",
            "pending_images",
            "recorded_images",
            "observed_image_responses",
            "response_filename_hints",
            "reused_native_files",
            "revision_files",
        ):
            if field in turn:
                result[field] = result.get(field, 0) + turn[field]
        if reasons := turn.get("excluded_image_reasons"):
            result.setdefault("excluded_image_reasons", Counter()).update(reasons)
        if holds := turn.get("native_reuse_hold_reasons"):
            result.setdefault("native_reuse_hold_reasons", Counter()).update(holds)
        totals = result["image_save_counts"]
        for outcome, count in turn.get("image_save_counts", {}).items():
            totals[outcome] = totals.get(outcome, 0) + count
        if status != "page_checked":
            break
        if (
            yield_after_slow_post
            and turn.get("post_work_seconds", 0) >= INTERVAL.total_seconds()
            and (
                len(result["post_results"]) < len(candidates)
                or result.get("gap_turn_reserved")
                or result.get("history_turn_reserved")
            )
            and not (stop_requested and stop_requested())
        ):
            result["yielded_after_slow_post"] = True
            break
    return result


def _defer_post(db, key, post_id, observed):
    retry = observed.astimezone(UTC) + POST_RETRY_DELAY
    with db:
        db.execute(
            "UPDATE search_candidates SET retry_after_utc=? WHERE scope=? AND post=?",
            (retry.isoformat(), key, post_id),
        )
    return retry.astimezone(SEOUL).isoformat()


def _read_candidate_snapshot(page, expected, now, result):
    try:
        return inspect_post(page, expected_url=expected, observed_at=now(), include_dccon=False)
    except DCSnapshotError as error:
        if error.structure_issue != "images_changed" or page.is_closed():
            raise
        if validate_post_url(page.url)["canonical_url"] != expected:
            raise
    result["image_list_rechecked"] = True
    return inspect_post(page, expected_url=expected, observed_at=now(), include_dccon=False)


def _read_head_during_save(db, profile, post_id, page, bounds, now, sleep, stopped, visit_document):
    # Read in a separate tab without advancing the monitor's last complete head.
    result = dict(status="waiting", stage="save_list", list_pages=0, new_candidates=0)
    if stopped and stopped():
        return result | {"status": "cancelled"}

    def checkpoint_post():
        # set_due has written the shared deadline in this same transaction.
        (stored,) = db.execute("SELECT value FROM preferences WHERE key='next_request'").fetchone()
        retry = datetime.fromisoformat(stored).astimezone(UTC)
        db.execute(
            "UPDATE search_candidates SET retry_after_utc=? WHERE scope=? AND post=?",
            (retry.isoformat(), profile.identity(), post_id),
        )

    with page.context.new_page() as latest:
        listing, _ = _read_search_head(
            db,
            profile,
            latest,
            bounds,
            result,
            now,
            sleep,
            stopped,
            partial(visit_document, on_server_wait=checkpoint_post),
            prefer_fresh=False,
            session_start=None,
            retry_partial_head=True,
            scoped_pagination=False,
            during_save=True,
        )
    if listing is not None:
        result["status"] = "page_checked"
    return result


def _inspect_candidate(
    db,
    profile,
    page,
    post_id,
    bounds,
    result,
    collect_root,
    now,
    sleep,
    session_started_at,
    session_only,
    *,
    stop_requested=None,
    visit_document=visit,
    test_save_pause=None,
):
    key = profile.identity()
    path = LIST_PATHS[profile.kind].replace("/lists/", "/view/")
    expected = f"https://{HOST}{path}?id={profile.gallery}&no={post_id}"
    if validate_post_url(expected)["post_id"] != post_id:
        raise ValueError("Invalid stored candidate")
    with db:
        row = db.execute(
            """UPDATE search_candidates SET attempts=attempts+1 WHERE scope=? AND post=?
               RETURNING CAST(strftime('%s', first_seen) AS INTEGER)""",
            (key, post_id),
        ).fetchone()
    if result.get("selection_reason") == "oldest" and row and row[0] is not None:
        result["queue_wait_seconds"] = max(0, int(now().timestamp()) - row[0])
    collector = nullcontext()
    outcomes = {}
    file_records = {}
    held_digests = {}
    if collect_root is not None:
        from image_monitor.recorded_save import (
            collect_images,
            displayed_responses,
            native_file_candidates,
        )

        collector = displayed_responses(page)
    waits = {}
    image_wait = None
    with observe_image_responses(page, waits=waits, now=now) as responses, collector as read:
        if not visit_document(
            db, result, page, expected, now=now, sleep=sleep, identify_missing=True
        ):
            target = result.get("missing_response_target")
            if result["status"] == "deleted_post_notice":
                result["post_notice"] = "deleted"
            if target == "same_post":
                with db:
                    db.execute(
                        "UPDATE search_candidates SET unavailable=1 WHERE scope=? AND post=?",
                        (key, post_id),
                    )
                result.update(
                    status="page_checked",
                    post_date_decision="unavailable",
                    missing_post_outcome="unavailable",
                )
            elif target is not None:
                result.update(
                    status="page_checked",
                    missing_post_outcome="deferred",
                    post_retry_after_kst=_defer_post(db, key, post_id, now()),
                )
            return result
        result["detail_pages"] = 1
        try:
            if validate_post_url(page.url)["canonical_url"] != expected:
                raise ValueError("Post identity changed")
            published = page.locator(".gallview_head .gall_date").evaluate(
                "node => node.getAttribute('title') || node.textContent.trim()", timeout=10_000
            )
            stamp = _published(published)[0]
            decision = classify(stamp, bounds)
            if session_only:
                session_date = classify(
                    stamp, (session_started_at, now() + timedelta(microseconds=1))
                )
                result["session_date_decision"] = session_date
                if session_date != "in_range" or decision != "in_range":
                    with db:
                        db.execute("UPDATE session_posts SET rejected=1 WHERE post=?", (post_id,))
                    result.update(
                        status="page_checked",
                        post_date_decision=decision,
                        session_skipped=True,
                    )
                    return result
            if decision == "in_range":
                try:
                    post = _read_candidate_snapshot(page, expected, now, result)
                except DCSnapshotError as error:
                    record_failure(result, error)
                    if cause := error.__cause__:
                        result["snapshot_cause_type"] = type(cause).__name__
                        result["snapshot_cause_code"] = _error_code(cause)
                    try:
                        same_post = (
                            not page.is_closed()
                            and validate_post_url(page.url)["canonical_url"] == expected
                        )
                    except DCSnapshotError:
                        same_post = False
                    result["snapshot_target_confirmed"] = same_post
                    if error.structure_issue:
                        result["structure_issue"] = error.structure_issue
                        if same_post:
                            result["status"] = "post_structure_unconfirmed"
                    return result
                if post["published_at"] != stamp:
                    return result | {"status": "post_date_uncertain"}
                counts = post["image_counts"]
            if validate_post_url(page.url)["canonical_url"] != expected:
                raise ValueError("Post identity changed")
            if result.get("image_list_rechecked"):
                result["image_list_confirmed"] = True
            if session_started_at is not None and decision == "in_range" and not session_only:
                result["session_date_decision"] = classify(stamp, (session_started_at, None))
            if waits and decision == "in_range":
                image_wait = body_server_wait(post, waits)
            if image_wait:
                result["image_http_status"] = image_wait[1]
            elif read is not None and decision == "in_range" and not counts["pending"]:
                save_started = last_check_finished = now()

                def between_images():
                    nonlocal last_check_finished
                    # Only ongoing, non-session-limited monitoring polls the list during a save.
                    poll_list = session_started_at is not None and not session_only
                    stopped = poll_list and stop_requested and stop_requested()
                    check_body_server_wait(post, waits)
                    if not poll_list or stopped:
                        return True
                    if test_save_pause and result["saved_files"]:
                        test_save_pause()
                        stopped = stop_requested and stop_requested()
                        check_body_server_wait(post, waits)
                        if stopped:
                            return True
                    checked_at = now()
                    files_before = result["saved_files"]
                    previously_checked = result.get("during_save_list", {}).get(
                        "saved_before_check", 0
                    )
                    if (
                        files_before > previously_checked
                        and checked_at - last_check_finished >= INTERVAL
                    ):
                        observation = _read_head_during_save(
                            db,
                            profile,
                            post_id,
                            page,
                            bounds,
                            now,
                            sleep,
                            stop_requested,
                            visit_document,
                        )
                        observation.update(
                            checked_at_kst=checked_at.astimezone(SEOUL).isoformat(),
                            save_elapsed_seconds=(checked_at - save_started).total_seconds(),
                            saved_before_check=files_before,
                        )
                        last_check_finished = now()
                        result.setdefault("during_save_lists", []).append(observation)
                        result["during_save_list"] = observation
                        if observation["status"] != "page_checked":
                            if "http_status" in observation:
                                result["http_status"] = observation["http_status"]
                            result["save_interrupted"] = observation["status"]
                            return False
                        check_body_server_wait(post, waits)
                    return True

                outcomes = collect_images(
                    profile,
                    post_id,
                    post["images"],
                    read,
                    collect_root,
                    result,
                    file_records=file_records,
                    held_digests=held_digests,
                    between_images=between_images,
                    native_files=native_file_candidates(
                        db, profile.browser, page.context.browser.version, expected, post, responses
                    ),
                )
                # The last publication can dispatch a response with no next iteration.
                check_body_server_wait(post, waits)
        except BodyImageServerWait as wait:
            image_wait = (wait.deadline, wait.status)
            result["image_http_status"] = wait.status
        except Exception as error:
            record_failure(result, error)
            return result
        finally:
            finished = now()
            disk_full = "disk_full" in outcomes.values()
            try:
                due = max(finished + INTERVAL, image_wait[0]) if image_wait else finished + INTERVAL
                if early_due := result.get("during_save_list", {}).get("next_request_kst"):
                    due = max(due, datetime.fromisoformat(early_due))
                server_pause = image_wait or result.get("save_interrupted") == "server_wait"
                if "storage_stop_image_order" in result or server_pause:
                    retry_at = due if server_pause else finished
                    # set_due commits this marker together with the request cooldown.
                    db.execute(
                        "UPDATE search_candidates SET retry_after_utc=? WHERE scope=? AND post=?",
                        (retry_at.astimezone(UTC).isoformat(), key, post_id),
                    )
                set_due(db, result, due)
            except sqlite3.Error as error:
                if not disk_full:
                    raise
                db.rollback()
                result["storage_checkpoint_error"] = (
                    getattr(error, "sqlite_errorname", None) or type(error).__name__
                )
    result["post_date_decision"] = decision
    if decision == "unknown":
        return result | {"status": "post_date_uncertain"}
    if decision == "in_range":
        result.update(
            body_images=counts["included_unique"],
            excluded_images=counts["excluded"],
            pending_images=counts["pending"],
        )
        if counts["excluded"]:
            result["excluded_image_reasons"] = dict(
                Counter(item["reason"] for item in post["excluded_images"])
            )
        if image_wait:
            return result | {"status": "server_wait"}
        if counts["pending"]:
            return result | {
                "status": "images_pending",
                "pending_image_reasons": dict(
                    Counter(item["reason"] for item in post["pending_images"])
                ),
            }
    if interrupted := result.get("save_interrupted"):
        return result | {"status": interrupted}
    for status in ("disk_full", "file_read_denied", "staged_file_mismatch"):
        if status in outcomes.values():
            return result | {"status": status}
    if "file_write_failed" in outcomes.values():
        status = "file_write_failed" if "storage_stop_image_order" in result else "collection_retry"
        return result | {"status": status}
    if "save_name_conflict" in outcomes.values():
        return result | {"status": "save_name_conflict"}
    if {"body_response_unavailable", "invalid_image_bytes", "reference_changed"}.intersection(
        outcomes.values()
    ):
        return result | {"status": "image_response_pending"}
    images = post["images"] if decision == "in_range" else []
    observed = now().isoformat()
    hints = 0
    seen_responses = 0
    with db:
        # A reopened post may already have a completed inventory from an older collector.
        db.execute("DELETE FROM search_body_images WHERE scope=? AND post=?", (key, post_id))
        for image in images:
            evidence, name = name_evidence(image, responses)
            db.execute(
                """INSERT INTO search_body_images
                   (scope,post,stable_key,post_url,body_order,display_url,width,height,
                    observed,browser,response_status,header_name)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    key,
                    post_id,
                    image["stable_key"],
                    expected,
                    image["body_order"],
                    image["display_url"],
                    image["natural_width"],
                    image["natural_height"],
                    observed,
                    profile.browser,
                    evidence,
                    name,
                ),
            )
            hints += name is not None
            seen_responses += evidence != "response_not_seen"
        db.execute(
            """INSERT INTO inspected_posts VALUES (?,?,?,?,?)
               ON CONFLICT(scope,post) DO UPDATE SET published=excluded.published,
               decision=excluded.decision,image_count=excluded.image_count""",
            (key, post_id, stamp, decision, result.get("body_images", 0)),
        )
        db.executemany(
            """INSERT OR REPLACE INTO image_collection_results
               (scope,post,stable_key,browser,outcome,held_sha256) VALUES (?,?,?,?,?,?)""",
            [
                (key, post_id, stable, profile.browser, outcome, held_digests.get(stable))
                for stable, outcome in outcomes.items()
            ],
        )
        db.executemany(
            "INSERT OR REPLACE INTO saved_response_files"
            "(scope,post,stable_key,browser,body_order,relative_path,sha256) VALUES(?,?,?,?,?,?,?)",
            [
                (key, post_id, stable, profile.browser, *record)
                for stable, record in file_records.items()
            ],
        )
        removed = db.execute(
            "DELETE FROM search_candidates WHERE scope=? AND post=?", (key, post_id)
        )
    if session_started_at is not None:
        result["queue_completed"] = removed.rowcount
    result.update(
        recorded_images=len(images),
        observed_image_responses=seen_responses,
        response_filename_hints=hints,
    )
    return result | {"status": "page_checked"}


def search_trial(db, profile, page, cycles, *, saved_search_restored=False, **options):
    if type(cycles) is not int or cycles not in (1, 2):
        raise ValueError("Choose one or two first-page checks")
    scope = profile.identity()
    pending_before = _pending_count(db, scope)
    turns = []
    for _ in range(cycles):
        turn = preview(db, profile, page, **options)
        turns.append(turn)
        if turn["status"] != "page_checked":
            break
    selection = {
        "saved_search_restored": saved_search_restored,
        "pending_at_start": pending_before,
        "pending_at_end": _pending_count(db, scope),
    }
    if cycles == 1:
        return turns[0] | selection
    return {
        **selection,
        "version": PUBLIC_VERSION,
        "status": turns[-1]["status"],
        "browser": profile.browser,
        "date_mode": MODES[profile.mode],
        "search_type": SEARCH_TYPES[profile.search],
        "new_candidates": sum(t.get("new_candidates", 0) for t in turns),
        "saved_files": 0,
        "cycles_requested": cycles,
        "cycles": turns,
        "list_pages": sum(t["list_pages"] for t in turns),
        "detail_pages": sum(t["detail_pages"] for t in turns),
    }


def _shared_ready_post(db, first, second, now):
    if (first.kind, first.gallery) != (second.kind, second.gallery):
        return None
    cutoff = now.astimezone(UTC).isoformat()
    row = db.execute(
        """SELECT a.post FROM search_candidates a JOIN search_candidates b ON b.post=a.post
           WHERE a.scope=? AND b.scope=? AND a.unavailable=0 AND b.unavailable=0
             AND a.retry_after_utc<=? AND b.retry_after_utc<=?
           ORDER BY a.attempts+b.attempts, a.first_seen, a.rowid LIMIT 1""",
        (first.identity(), second.identity(), cutoff, cutoff),
    ).fetchone()
    return row[0] if row else None


@dataclass(frozen=True)
class PairedSearchTrial:
    second: SearchProfile
    collect: bool = False
    prefer_shared: bool = False

    def run(self, db, first, page, *, work_root=None, now=lambda: datetime.now(UTC), **options):
        if self.collect and work_root is None:
            raise ValueError("Collection requires an output directory")
        prefer_shared = self.collect and self.prefer_shared
        shared = _shared_ready_post(db, first, self.second, now()) if prefer_shared else None
        turns = []
        for profile in (first, self.second):
            remember_gallery(db, profile)
            turn = search_trial(
                db,
                profile,
                page,
                1,
                saved_search_restored=True,
                collect_root=work_root if self.collect else None,
                preferred_pair_post=shared,
                now=now,
                **options,
            )
            turns.append(turn)
            if turn["status"] != "page_checked":
                break
        report = {
            "version": PUBLIC_VERSION,
            "mode": "paired_search_collection" if self.collect else "paired_search_trial",
            "browser": first.browser,
            "status": turns[-1]["status"],
            "searches_requested": 2,
            "searches_completed": sum(turn["status"] == "page_checked" for turn in turns),
            "searches": turns,
        }
        if prefer_shared:
            report["shared_candidate_found"] = shared is not None
            report["shared_post_checked"] = len(turns) == 2 and all(
                turn.get("shared_candidate_selected")
                and turn["status"] == "page_checked"
                and turn.get("post_date_decision") == "in_range"
                for turn in turns
            )
        if self.collect:
            report["saved_files"] = sum(turn["saved_files"] for turn in turns)
            report["already_saved"] = sum(
                turn.get("image_save_counts", {}).get("already_saved", 0) for turn in turns
            )
        return report


def run_setup(work_root: Path):
    from playwright.sync_api import sync_playwright

    from image_monitor.gallery_storage import GalleryStorageAlert, gallery_storage, storage_overview
    from image_monitor.search_setup_ui import choose_profile, gallery_label, show_storage_overview
    from image_monitor.shared_save_history import SharedSaveHistory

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
        selected = choose_profile(
            driver, executables, last_settings(db), db, work_root / "saved-images"
        )
        if selected is None:
            return {"status": "cancelled", "version": PUBLIC_VERSION}
        profile, accepted_at, cycles, restored = selected
        if cycles in {"gallery_history", "all_gallery_history"}:
            from image_monitor.gallery_history import gallery_history_rows, show_gallery_history

            with watch_run_lock(path, MONITOR_SCOPE):
                gallery = (profile.kind, profile.gallery) if cycles == "gallery_history" else None
                identities, rows = gallery_history_rows(db, gallery)
                if gallery is None:
                    labels = [gallery_label(db, *identity) for identity in identities]
                    title = f"저장 기록이 있는 갤러리 {len(labels)}곳"
                else:
                    labels = None
                    title = gallery_label(db, *gallery)
            return show_gallery_history(driver, executables[profile.browser], title, rows, labels)
        if cycles == "storage_overview":
            with watch_run_lock(path, MONITOR_SCOPE):
                report, identities = storage_overview(db, work_root / "saved-images")
                labels = [gallery_label(db, *identity) for identity in identities]
            show_storage_overview(driver, executables[profile.browser], labels, report)
            return report
        with watch_run_lock(path, MONITOR_SCOPE):
            if cycles == "export_all_queue_issues":
                from image_monitor.queue_export import export_all_queue_issues

                return export_all_queue_issues(db, work_root)
            if cycles == "export_queue_issues":
                from image_monitor.queue_export import export_queue_issues

                return export_queue_issues(db, profile, work_root)
            if cycles == "gallery_storage" or isinstance(cycles, GalleryStorageAlert):
                alert = cycles if isinstance(cycles, GalleryStorageAlert) else None
                return gallery_storage(db, profile, work_root / "saved-images", update_alert=alert)
            if isinstance(cycles, SharedSaveHistory):
                return cycles.run(db, profile, work_root / "saved-images")
            if not isinstance(cycles, PairedSearchTrial):
                remember_gallery(db, profile)
            if cycles in {"beta_monitor", "beta_load"}:
                from image_monitor.beta_monitor import prepare_load_trial, run_trial

                executable = executables[profile.browser]
                preparation = None
                if cycles == "beta_load":
                    preparation = prepare_load_trial(db, profile, executable, driver, accepted_at)
                return run_trial(
                    db,
                    profile,
                    work_root,
                    executable,
                    accepted_at=accepted_at,
                    preparation=preparation,
                )
            if cycles in {"recover_names", "recover_names_batch"}:
                from image_monitor.name_recovery import recover_names

                return recover_names(
                    db, profile, driver, work_root, batch=cycles == "recover_names_batch"
                )
            if cycles in {"compare_name", "check_saved_name"}:
                from image_monitor.name_trial import run_name_trial

                return run_name_trial(
                    db, profile, driver, work_root, saved_file=cycles == "check_saved_name"
                )
            browser = driver.chromium.launch(
                executable_path=str(executables[profile.browser]), headless=True, timeout=30_000
            )
            try:
                page = browser.new_context(accept_downloads=False).new_page()
                if isinstance(cycles, PairedSearchTrial):
                    return cycles.run(
                        db, profile, page, work_root=work_root, accepted_at=accepted_at
                    )
                backlog_actions = {"collect_backlog", "collect_gap_backlog", "collect_gap_retries"}
                if cycles in backlog_actions or cycles in {
                    *MONITOR_LIMITS,
                    "recover_gap",
                    "scan_period",
                    "scan_date_position",
                    "resume_date_position",
                }:
                    from image_monitor.search_monitor import monitor, status_window

                    with status_window(
                        driver, executables[profile.browser], activity=cycles
                    ) as panel:
                        if cycles in {"scan_date_position", "resume_date_position"}:
                            from image_monitor.date_position import scan_date_position

                            return scan_date_position(
                                db,
                                profile,
                                page,
                                work_root,
                                accepted_at,
                                panel,
                                continue_pages=cycles == "resume_date_position",
                            )
                        if cycles == "scan_period":
                            from image_monitor.period_scan import scan_period

                            return scan_period(db, profile, page, work_root, accepted_at, panel)
                        if cycles == "recover_gap":
                            from image_monitor.search_gap import recover_gap

                            return recover_gap(db, profile, page, panel)
                        if cycles in backlog_actions:
                            return collect_backlog(
                                db,
                                profile,
                                page,
                                work_root,
                                panel,
                                connected_only=cycles == "collect_gap_backlog",
                                retry_only=cycles == "collect_gap_retries",
                            )
                        return monitor(
                            db,
                            profile,
                            page,
                            work_root,
                            accepted_at,
                            panel,
                            cycle_limit=MONITOR_LIMITS[cycles],
                            session_only=cycles.startswith("monitor_session"),
                            until_session_save=cycles == "monitor_until_save",
                        )
                if cycles in {"collect_post", "collect_batch"}:
                    return preview(
                        db,
                        profile,
                        page,
                        accepted_at=accepted_at,
                        collect_root=work_root,
                        batch=cycles == "collect_batch",
                    )
                if cycles == "save_recorded":
                    from image_monitor.recorded_save import run_recorded_save

                    return run_recorded_save(db, profile, page, work_root)
                return search_trial(
                    db,
                    profile,
                    page,
                    cycles,
                    saved_search_restored=restored,
                    accepted_at=accepted_at,
                )
            finally:
                browser.close()


def _excluded_summary(reasons):
    labels = {
        "post_link_preview": "게시글 링크 미리보기",
        "external_link_preview": "외부 링크 미리보기",
        "video_content": "동영상 영역",
        "comment_content": "댓글 영역",
        "irrelevant_body_content": "광고·프로필 등",
        "body_dccon": "디시콘",
    }
    return (
        "제외 사유는 "
        + ", ".join(f"{labels.get(key, key)} {count}개" for key, count in reasons.items())
        + "입니다."
    )


def _native_hold_summary(result):
    reasons = result.get("native_reuse_hold_reasons", {})
    labels = {
        "response_changed": "본문 이미지 내용 변경",
        "native_name_ambiguous": "같은 이미지 내용에 우클릭 이름 여러 개",
        "native_name_without_save": "우클릭 이름으로 확인한 저장 경로 없음",
        "native_extension_unconfirmed": "우클릭 이름의 확장자 미확인",
        "saved_file_missing": "저장 파일 없음",
        "saved_file_unverified": "기존 파일 검증 실패",
    }
    items = [f"{label} {reasons[key]}장" for key, label in labels.items() if reasons.get(key)]
    return "기존 파일 재사용 보류 사유는 " + ", ".join(items) + "입니다." if items else ""


def partial_head_summary(report):
    if not report.get("partial_head_cycles"):
        return ""
    event = report["last_partial_head"]
    text = (
        f" 최신 목록 일부 판독 {report['partial_head_cycles']}회, "
        f"같은 쪽 재확인으로 복구 {report['partial_heads_recovered']}회."
    )
    if event["outcome"] == "partial_page":
        counts = ", ".join(
            f"{reason} {count}행" for reason, count in event["second_reasons"].items()
        )
        text += f" 재확인 후에도 판독하지 못한 행({counts})이 있어 중단했습니다."
    return text


def http_503_summary(result):
    if not result.get("http_503_responses"):
        return ""
    text = (
        f" HTTP 503 응답 {result['http_503_responses']}회, "
        f"자동 재요청 {result['http_503_retries']}회, "
        f"복구한 페이지 {result['http_503_recovered_documents']}건."
    )
    event = result["last_http_503"]
    if event["outcome"] in {"automatic_retry_limit", "wait_exceeds_retry_deadline"}:
        text += (
            f" 자동 재시도 한도에 도달했습니다. 다음 요청 가능 시각 {event['next_request_kst']}."
        )
    return text


def summary_ko(result):
    if result.get("mode") in {"queue_issue_export", "all_queue_issue_export"}:
        if result["status"] == "queue_export_failed":
            return "내보내기 파일을 쓰지 못했습니다. 저장 공간과 exports 폴더의 권한을 확인하세요."
        coverage = ""
        if result["mode"] == "all_queue_issue_export":
            coverage = (
                f"저장 검색 {result['searches_checked']:,}개 중 "
                f"{result['searches_with_issues']:,}개에 해당 기록이 있습니다. "
                f"검색별 기록 {result['exported_posts']:,}건, "
                f"고유 글 {result['distinct_posts']:,}건입니다. "
            )
        return (
            f"{coverage}재시도 시각이 기록된 글 {result['retry_scheduled_posts']:,}건, "
            f"열람 불가 글 {result['unavailable_posts']:,}건을 내보냈습니다. "
            rf"저장 파일은 %LOCALAPPDATA%\ImageMonitorSearch\exports\{result['export_file']}입니다."
        )
    if result.get("mode") in {"gallery_save_history", "all_gallery_save_history"}:
        prefix = (
            f"갤러리 {result['galleries_with_paths']:,}곳의 "
            if result["mode"] == "all_gallery_save_history"
            else ""
        )
        return (
            f"{prefix}저장 경로 {result['recorded_paths']:,}개 중 {result['matching_paths']:,}개가 "
            f"검색 조건에 맞았습니다. 마지막 화면에 {result['displayed_paths']:,}개를 표시했습니다."
        )
    if result.get("mode") == "gallery_storage_overview":
        counts = result["alert_counts"]
        return (
            f"저장된 검색의 갤러리 {result['galleries_checked']}곳을 확인했습니다. "
            f"용량 기준 도달 {counts['reached']}곳, 미만 {counts['below']}곳, "
            f"판정 보류 {counts['incomplete']}곳, 알림 꺼짐 {counts['off']}곳입니다."
        )
    if result.get("mode") == "gallery_storage":
        mib = result.get("alert_mib", 0)
        notice = {
            "off": " 용량 알림이 꺼져 있습니다.",
            "below": f" 용량 알림 기준 {mib:,} MiB 미만입니다.",
            "reached": f" 용량 알림 기준 {mib:,} MiB에 도달했습니다.",
            "incomplete": f" 일부 경로의 크기를 확인할 수 없어 {mib:,} MiB 도달 여부가 미정입니다.",
        }.get(result.get("alert_state"), "")
        return (
            f"갤러리 저장 기록 {result['saved_records']:,}건, 경로 {result['recorded_paths']:,}개 "
            f"(여러 검색이 기록한 경로 {result['shared_search_paths']:,}개). "
            f"파일 {result['existing_files']:,}장, 합계 {result['existing_bytes']:,}바이트입니다. "
            f"같은 파일의 추가 경로 {result['alias_paths']:,}개, "
            f"누락 {result['missing_paths']:,}개, 확인 불가 {result['unreadable_paths']:,}개입니다."
            + notice
        )
    if result.get("mode") == "shared_save_history":
        if not result["shared_post_found"]:
            return "선택한 브라우저에서 두 검색에 저장 기록이 있는 공통 글을 찾지 못했습니다."
        first, second = result["search_record_counts"]
        checks = result["file_checks"]
        return (
            f"공통 글 {result.get('posts_checked', 1)}건의 저장 기록은 "
            f"첫 검색 {first}건, 둘째 검색 {second}건이며 "
            f"그중 {result['matching_records']}건이 일치합니다. "
            f"공통 파일 {result['shared_files']}장 중 "
            f"내용 확인 {checks['verified']}장, 누락 {checks['missing']}장, "
            f"내용 변경 {checks['changed']}장, 검증 불가 {checks['unverified']}장입니다."
        )
    if result.get("mode") in {"paired_search_trial", "paired_search_collection"}:
        if result["mode"] == "paired_search_collection":
            lines = [
                f"저장 검색 2개 중 {result['searches_completed']}개 수집을 마쳤습니다. "
                f"새로 저장 {result['saved_files']}장, "
                f"기존 파일 재확인 {result['already_saved']}장."
            ]
        else:
            lines = [f"저장 검색 2개 중 {result['searches_completed']}개 시험을 마쳤습니다."]
        if "shared_candidate_found" in result:
            if result["shared_post_checked"]:
                lines.append("두 검색에서 같은 대기 글의 본문을 확인했습니다.")
            elif result["shared_candidate_found"]:
                lines.append("공통 대기 글을 선택했고, 두 검색의 본문 확인은 끝나지 않았습니다.")
            else:
                lines.append("시작 시 함께 처리할 공통 대기 글이 없어 검색별 순서를 적용했습니다.")
        for order, turn in enumerate(result["searches"], 1):
            lines.append(f"{order}번째 검색. {summary_ko(turn)}")
        return " ".join(lines)
    if result.get("mode") == "beta_monitor":
        from image_monitor.beta_monitor import trial_summary

        return trial_summary(result)
    messages = {
        "page_checked": "첫 페이지 시험을 마쳤습니다.",
        "monitor_completed": "설정한 감시 회차를 마쳤습니다.",
        "no_connected_gap": "이 검색에서 양쪽 기준 글을 확인한 구간이 아직 없습니다.",
        "queue_empty": "이 검색에 본문 확인을 기다리는 글이 없습니다.",
        "queue_deferred": "남은 대기 글은 모두 재시도 대기 중입니다.",
        "recovery_post_unavailable": "원문을 열 수 없어 이 글의 저장명 복구를 마쳤습니다.",
        "disk_full": "저장 공간이 부족합니다. 공간을 확보한 뒤 수집을 다시 시작하세요.",
        "staged_file_mismatch": "임시 파일이 브라우저 이미지 응답과 달라 저장을 중단했습니다.",
        "file_read_denied": "파일 읽기 권한을 확인한 뒤 수집을 다시 시작하세요.",
        "file_write_failed": "저장 폴더의 쓰기 권한을 확인한 뒤 수집을 다시 시작하세요.",
        "collection_retry": "응답 읽기나 파일 쓰기를 마치지 못해 글을 재시도 목록에 남겼습니다.",
        "partial_page": "검색 목록에 식별하지 못한 행이 남았습니다.",
        "cancelled": "설정 창을 닫았습니다.",
        "waiting": "직전 요청의 대기 시간이 남았습니다.",
        "server_wait": "서버 대기 요청으로 시험을 마쳤습니다.",
        "http_error": "사이트가 정상 응답을 반환하지 않았습니다.",
        "list_requires_review": "검색 결과 목록을 식별할 수 없습니다.",
        "post_date_uncertain": "본문 작성 시각을 확정할 수 없습니다.",
        "post_structure_unconfirmed": "본문 구조를 확인하지 못해 이 글의 판정을 보류했습니다.",
        "image_response_pending": "일부 본문 이미지의 응답을 검증하지 못했습니다.",
        "images_pending": "로딩 또는 확인이 끝나지 않은 본문 이미지가 있습니다.",
        "inspection_failed": "페이지 확인 중 중단했습니다.",
        "no_recorded_image": "비교할 이미지가 없습니다. 먼저 첫 페이지 시험을 실행하세요.",
        "reference_changed": "기록한 글이나 본문 이미지를 다시 확인할 수 없습니다.",
        "no_name_reference": "이 검색 조건에 우클릭 저장명 기록이 없습니다.",
        "name_unresolved": "기록된 이름으로 전체 파일명을 확정할 수 없습니다.",
        "body_response_unavailable": "대상 이미지의 완료된 응답 바이트를 읽을 수 없습니다.",
        "invalid_image_bytes": "이미지 파일을 검증할 수 없습니다.",
        "name_format_mismatch": "저장명 확장자와 실제 이미지 형식이 다릅니다.",
        "save_name_conflict": "같은 이름의 다른 파일이 있어 저장을 중단했습니다.",
        "body_saved": "우클릭 저장명으로 본문 이미지 한 장을 저장했습니다.",
        "already_saved": "같은 이름과 내용의 파일이 이미 저장돼 있습니다.",
        "recorded_save_failed": "확인한 이름으로 이미지 저장을 완료하지 못했습니다.",
        "no_deferred_names": "이 검색 조건과 브라우저에 복구할 이름 보류 이미지가 없습니다.",
        "recovery_batch_checked": f"{len(result.get('batch_posts', []))}개 글 저장명 확인 완료.",
        "recovery_checked": "한 글의 이름 보류 이미지 확인을 마쳤습니다.",
        "recovery_focus_interrupted": "전용 브라우저에서 저장명 확인을 중단했습니다.",
        "recovery_failed": "저장명 복구 도중 중단했습니다.",
        "no_saved_reference": "이 검색과 브라우저에 수집 완료로 기록된 본문 이미지가 없습니다.",
        "saved_references_deferred": "이 검색의 저장 글이 모두 파일명 대조 보류 중입니다.",
        "saved_reference_limit": "열 수 없는 저장 글 세 건을 확인해 이번 대조를 마쳤습니다.",
        "saved_file_missing": "이미지 폴더에서 비교할 저장 파일을 찾지 못했습니다.",
        "saved_file_ambiguous": "대상 폴더에 이미지 파일이 여러 개 있어 이름 비교를 보류했습니다.",
        "saved_file_unverified": "저장 파일을 읽거나 검증할 수 없어 이름 비교를 보류했습니다.",
        "saved_bytes_changed": "저장 파일과 현재 본문 이미지의 내용이 달라 비교를 보류했습니다.",
        "saved_name_checked": "현재 본문 이미지와 저장 파일의 내용이 일치합니다.",
        "name_compared": "우클릭 저장 창의 이름을 읽고 취소했습니다.",
        "name_trial_failed": "우클릭 저장명 확인을 완료하지 못했습니다.",
        "setup_failed": "설정 또는 브라우저 실행 단계에서 중단했습니다.",
    }
    if result.get("status") == "server_wait" and result.get("image_http_status"):
        messages["server_wait"] = (
            f"본문 이미지 서버의 HTTP {result['image_http_status']} 응답으로 대기합니다."
        )
    if result.get("stage") == "date_position":
        label = "조사일" if result.get("prior_date") else "종료일"
        text = f"{label} {result['target_date']}의 빠른 이동. "
        progress = result.get("progress") or {}
        if progress:
            if number := progress.get("returning_position_page"):
                text += (
                    f"사이트가 이전 검색 위치를 다시 반환해 저장된 {number}쪽 기록에서 재개합니다. "
                )
            elif progress.get("date_position_changed"):
                text += "사이트가 알려 준 검색 위치가 바뀌어 새 위치의 첫 쪽부터 조사했습니다. "
            elif progress.get("resumed"):
                text += "저장한 경계 글과 다음 링크를 다시 확인했습니다. "
            if pair := progress.get("rechecked_group_pages"):
                text += f"페이지 번호 묶음 경계의 {pair[0]}·{pair[1]}쪽을 다시 확인했습니다. "
            if checked := progress.get("confirmed_pages"):
                text += "확인한 쪽 " + ", ".join(map(str, checked)) + ". "
            if rechecked := progress.get("dated_rechecked_pages"):
                text += "다시 확인한 날짜 조회 쪽 " + ", ".join(map(str, rechecked)) + ". "
            if compared := progress.get("latest_compared_pages"):
                text += "대조한 최신 목록 " + ", ".join(map(str, compared)) + "쪽. "
            if next_day := progress.get("next_lookup_date"):
                if progress.get("date_window_end") == "empty":
                    text += "조회한 검색 구간에 일반 글이 없습니다. "
                elif progress.get("date_window_end") == "unlisted_day":
                    text += "검색 위치가 없고 최신 한 쪽의 일반 글에도 조사일이 없습니다. "
                elif progress.get("date_window_end") == "latest_numbered_pages":
                    if progress.get("latest_overlap_verified"):
                        text += "최신 목록을 역순으로 다시 읽어 쪽 사이의 중복을 확인했습니다. "
                    text += "최신 목록 전체에서 조사일까지의 글번호와 작성 시각이 일치합니다. "
                elif progress.get("date_window_end") == "long_numbered_pages":
                    text += (
                        "여러 회차에 걸쳐 날짜 조회와 최신 목록의 글번호·작성 시각을 대조했습니다. "
                    )
                elif progress.get("date_window_end") == "dated_subset":
                    text += "조사일까지 작성된 글의 번호와 작성 시각이 두 목록에서 일치합니다. "
                elif progress.get("date_window_end") == "single_page":
                    text += "최신 목록과 날짜 조회 목록 모두 1쪽만 표시되고 글번호가 일치합니다. "
                else:
                    text += "마지막 번호 쪽을 확인했습니다. "
                if progress["date_round_finished"]:
                    text += "시작일까지 조회해 다음 회차는 종료일부터 다시 시작합니다. "
                else:
                    text += f"다음 조사일은 {next_day}입니다. "
            elif end_pair := progress.get("group_end_pending"):
                text += f"다음에 {end_pair[0]}·{end_pair[1]}쪽과 다음 검색 링크를 확인합니다. "
            elif pending := progress.get("verification_next"):
                phase, number = pending
                label = "날짜 조회" if phase == "dated_reverse" else "최신 목록"
                text += "쪽별 대조 위치를 저장했습니다. "
                text += f"다음 실행에서 {label} {number}쪽을 확인합니다. "
            elif changed := progress.get("dated_page_changed"):
                text += f"날짜 조회 {changed}쪽이 저장 기록과 달라 조사일을 유지합니다. "
            elif compared and progress["status"] == "period_unconfirmed":
                text += "최신 목록과 날짜 조회 결과의 일치를 확인하지 못해 조사일을 유지합니다. "
            else:
                text += {
                    "period_restart": "경계가 달라져 다음에 같은 날짜의 첫 쪽부터 확인합니다. ",
                    "period_unconfirmed": "같은 위치의 다음 쪽을 확인하지 못했습니다. ",
                    "period_page_limit": "다음 실행에서 마지막 쪽을 대조한 뒤 이어갑니다. ",
                }.get(progress["status"], "")
        if held := result.get("held_group_end"):
            text += f"기존 검색 위치의 {held[0]}·{held[1]}쪽 재확인 기록을 보존했습니다. "
        if progress.get("status") == "date_position_unconfirmed":
            text += (
                "검색 위치를 확인할 수 없어 이번에는 조사일을 넘기지 않았습니다. "
                "이전 날짜 조회에서 발견한 글이 수집 대상입니다. "
            )
        elif progress.get("date_window_end") != "unlisted_day" and (
            "collection" in result or progress.get("confirmed_pages")
        ):
            text += (
                f"목록 날짜 기준 시작일 이전 {result['before_start']}건,"
                f" 기간 안 {result['in_range']}건,"
                f" 종료일 이후 {result['outside'] - result['before_start']}건,"
                f" 날짜 미확정 {result['unknown']}건. 신규 후보 {result['new_candidates']}건. "
            )
        if "collection" in result:
            text += summary_ko(result["collection"])
        else:
            text += {
                "date_position_future": "선택한 종료일이 아직 오지 않았습니다.",
                "date_form_unavailable": "갤러리의 날짜 이동 양식을 확인할 수 없습니다.",
                "date_position_unconfirmed": "사이트에서 이 날짜의 검색 위치를 확인할 수 없습니다.",
            }.get(result["status"]) or messages[result["status"]]
            if result["status"] in {"server_wait", "waiting"} and "next_request_kst" in result:
                text += f" 다음 요청 가능 시각 {result['next_request_kst']} (한국 시간)."
        return text + " 지정 기간은 부분 확인 상태입니다."
    if result.get("stage") == "period_list":
        scan_messages = {
            "period_page_limit": "목록 확인 한도에 도달했습니다. 같은 설정으로 이어갈 수 있습니다.",
            "period_unconfirmed": "다음 쪽을 확인하지 못했습니다. 기간은 부분 확인 상태입니다.",
            "period_restart": "경계 글이나 링크가 달라졌습니다. 다음에 첫 쪽부터 확인합니다.",
            "cancelled": "지정 기간 조사를 중지했습니다.",
        }
        status = result.get("scan_status", result["status"])
        text = scan_messages.get(status) or messages[status]
        if due := result.get("history_recheck_kst"):
            text = (
                "빈 검색 구간에서 직전 구간으로 돌아가는 링크만 확인했습니다."
                f" 기간은 부분 확인 상태입니다. {due} (한국 시간) 이후 첫 쪽부터 재확인합니다."
            )
        if result.get("open_period_recheck"):
            text += " 지정 기간이 끝나기 전이므로 다음 실행에서 첫 쪽부터 확인합니다."
        if result.get("rechecking_from_head"):
            text += " 첫 쪽부터 다시 조사를 시작했습니다."
        if visited := result["visited_pages"]:
            route = " → ".join(f"{item['window']}구간 {item['page']}쪽" for item in visited)
            text += f" 확인한 목록 {route}."
        if empty_pages := result.get("empty_pages"):
            text += f" 일반 글이 없는 검색 목록 {empty_pages}쪽을 확인했습니다."
        if status == "period_unconfirmed" and "last_page_evidence" in result:
            evidence = result["last_page_evidence"]
            if evidence["navigation"]["source"] == "unverified":
                text += " 검색 목록의 페이지 표시를 확인할 수 없습니다."
            elif evidence["rejected_links"]:
                text += " 검색 목록에 목적지를 확인할 수 없는 링크가 있습니다."
            if evidence["rows"]:
                text += (
                    f" 마지막 쪽 일반 글 {evidence['rows']}건 중"
                    f" 시작일 이전 {evidence['before_start']}건."
                )
        if result.get("remaining_gaps"):
            text += f" 이 검색에 미확인 구간 {result['remaining_gaps']}개가 남아 있습니다."
        text += f" 신규 후보 {result['new_candidates']}건."
        if result.get("restarted_legacy_checkpoint"):
            text += " 이전 버전의 목록 위치가 있어 첫 쪽부터 다시 조사합니다."
        if result.get("resumed"):
            text += " 저장한 목록 위치를 재확인했습니다."
        if "collection" in result:
            return text + " " + summary_ko(result["collection"])
        if status in {"waiting", "server_wait"} and "next_request_kst" in result:
            text += f" 다음 요청 가능 시각 {result['next_request_kst']} (한국 시간)."
        return text + f" 남은 본문 후보 {result['pending_candidates']}건."
    if result.get("stage") == "gap_list":
        gap_messages = {
            "no_open_gap": "이 검색에는 재확인할 구간이 없습니다.",
            "gap_continues": "이번 탐색 위치를 저장했습니다.",
            "gap_seeking": "저장된 글이 뒤로 밀려 다음에 확인할 쪽을 기록했습니다.",
            "gap_restart": "이전 탐색 위치가 달라 다음에는 첫 쪽부터 다시 확인합니다.",
            "gap_unconfirmed": "구간의 양쪽을 연결하지 못했습니다.",
            "gap_connected": "검색 목록에서 구간 양쪽의 글을 다시 확인했습니다.",
            "cancelled": "구간 재확인을 중지했습니다.",
        }
        reason = gap_messages.get(result["status"]) or messages[result["status"]]
        if result.get("resume_page") and result.get("last_gap_page"):
            reason += (
                f" {result['resume_page']}쪽부터 {result['last_gap_page']}쪽까지 확인했습니다."
            )
        return (
            f"{reason} 목록 {result['list_pages']}쪽, 신규 후보 {result['new_candidates']}건, "
            f"남은 미확인 구간 {result['remaining_gaps']}건."
        )
    if "remaining_name_holds" in result:
        counts = result["recovery_counts"]
        stop = ""
        if result["status"] == "recovery_focus_interrupted":
            reason = {
                "desktop_unavailable": "Windows 입력 화면을 확인할 수 없습니다.",
                "resume_timeout": "2분 안에 복구 재개를 확인하지 못했습니다.",
                "native_input_started": "우클릭 입력을 시작한 뒤 전용 창이 전경을 벗어났습니다.",
                "lost_again": "재개 후 전용 창이 다시 전경을 벗어났습니다.",
            }.get(result.get("focus_stop_reason"), "전용 창의 전경을 확인할 수 없습니다.")
            stop = (
                f" {reason} 글 {result['focus_stop_post']}의 본문"
                f" {result['focus_stop_image_order']}번째에서 중단했고"
                f" 이후 {result['focus_unattempted_images']}장은 시도하지 않았습니다."
                " Windows 화면으로 돌아온 뒤 ‘보류 이미지 저장명 복구’를 다시 실행하세요."
            )
        elif result.get("focus_resumptions"):
            stop = f" 전용 창에서 저장명 복구를 {result['focus_resumptions']}회 재개했습니다."
        if result["status"] in {
            "disk_full",
            "file_write_failed",
            "file_read_denied",
            "staged_file_mismatch",
        }:
            if result["status"] == "disk_full":
                messages["disk_full"] = "저장 공간이 부족합니다."
                stop = " 공간 확보 후 같은 설정에서 ‘보류 이미지 저장명 복구’를 다시 실행하세요."
            elif result["status"] == "staged_file_mismatch":
                stop = " 저장 장치를 확인한 뒤 저장명 복구를 다시 실행하세요."
            elif result["status"] == "file_read_denied":
                messages["file_read_denied"] = (
                    "이미지 파일을 읽을 수 없어 저장명 복구를 중단했습니다."
                )
                stop = " 읽기 권한을 확인한 뒤 저장명 복구를 다시 실행하세요."
            else:
                messages["file_write_failed"] = (
                    "이미지 파일을 쓸 수 없어 저장명 복구를 중단했습니다."
                )
                stop = " 저장 경로와 쓰기 권한을 확인한 뒤 저장명 복구를 다시 실행하세요."
            if result.get("storage_stop_image_order") is not None:
                post = (
                    f"글 {result['storage_stop_post']}의 "
                    if result.get("storage_stop_post")
                    else ""
                )
                stop += (
                    f" {post}본문 {result['storage_stop_image_order']}번째 이미지에서 중단했고"
                    f" 이후 {result['storage_unattempted_images']}장은 시도하지 않았습니다."
                )
        if result["status"] in {"waiting", "server_wait"} and result.get("next_request_kst"):
            stop = f" 다음 요청 가능 시각 {result['next_request_kst']} (한국 시간)."
        exclusions = {
            (
                "post_link_preview"
                if key == "excluded_link_preview"
                else key.removeprefix("excluded_")
            ): count
            for key, count in counts.items()
            if key.startswith("excluded_")
        }
        excluded = " " + _excluded_summary(exclusions) if exclusions else ""
        revision_count = result.get("revision_files", 0)
        revisions = (
            f" 변경본 {revision_count}장은 해당 순번의 revision- 하위 폴더에 있습니다."
            if revision_count
            else ""
        )
        linked = result.get("linked_name_holds", 0)
        shared = f" 다른 검색 조건의 보류 기록 {linked}건도 완료했습니다." if linked else ""
        stems = ""
        if observed := result.get("observed_recovery_stems"):
            stems = f" 확장자 미확인 이름 {observed}건을 기록했습니다."
        if hidden := result.get("possible_hidden_suffixes"):
            stems += (
                f" {hidden}장은 기존 파일명의 마지막 확장자가 숨겨졌을 수 있어 복구를 보류했습니다."
            )
        if conflicts := result.get("conflicting_recovery_stems"):
            stems += f" 이름이 충돌한 {conflicts}장은 다음 검색에서도 자동 재사용을 보류합니다."
        missing = (
            f"원문을 열 수 없는 글 {result['unavailable_posts']}건에서 "
            f"이름 보류 {counts['post_unavailable']}장 제외, "
            if result.get("unavailable_posts")
            else ""
        )
        return (
            f"{messages[result['status']]} 이번에 새로 저장 {result['saved_files']}장, "
            f"기존 파일 확인 {counts.get('already_saved', 0)}장, "
            f"{missing}이 검색에 남은 이름 보류 {result['remaining_name_holds']}장."
            f"{excluded}{stop}{shared}{revisions}{stems}"
        )
    if "monitor_cycles" in result:
        reason = (
            "사용자 요청으로 감시를 종료했습니다."
            if result["status"] == "cancelled"
            else messages[result["status"]]
        )
        if result.get("monitor_end_reason") == "first_session_save":
            reason = f"새 글 이미지를 저장한 {result['monitor_cycles']}회차를 마치고 종료했습니다."
        elif result.get("monitor_end_reason") == "cycle_limit":
            reason = f"새 글 이미지 저장 없이 {result['monitor_cycles']}회차를 마쳤습니다."
        elif result["status"] == "monitor_completed":
            reason = f"설정한 {result['monitor_cycles']}회차를 마쳤습니다."
        text = (
            f"{reason} 목록 {result['list_pages']}회, 본문 {result['detail_pages']}건, "
            f"새로 저장 {result['saved_files']}장."
        )
        if (interval := result.get("max_first_list_interval_seconds")) is not None:
            minutes, seconds = divmod(int(interval), 60)
            text += f" 연속한 첫 쪽 요청 사이 최장 간격은 {minutes}분 {seconds}초였습니다."
            if cycle := result.get("longest_interval_cycle"):
                text += (
                    f" 해당 {cycle['cycle_number']}회차에서 검색 목록 {cycle['list_pages']}쪽, "
                    f"본문 {cycle['detail_pages']}건, 구간 재확인 {cycle['gap_pages']}쪽입니다."
                )
                if cycle.get("history_pages"):
                    text += f" 과거 목록 추가 요청은 {cycle['history_pages']}쪽이었습니다."
        if (work := result.get("max_post_work_seconds")) is not None:
            text += (
                f" 본문 한 건의 최장 처리 시간은 {work:.1f}초였고, "
                f"긴 처리 후 최신 목록에 차례를 넘긴 회차는 {result['slow_post_yields']}회였습니다."
            )
        if history := result.get("last_history_turn"):
            text += (
                f" 과거 목록 추가 요청 {result['history_pages']}쪽,"
                f" 새로 발견한 과거 후보 {result['history_new_candidates']}건."
            )
            if history["visited_pages"]:
                last = history["visited_pages"][-1]
                text += f" 마지막 과거 조사 위치는 {last['window']}구간 {last['page']}쪽입니다."
            if history["status"] == "period_restart":
                text += " 과거 목록이나 다음 링크가 달라져 다음 차례에 첫 쪽부터 확인합니다."
            elif history["status"] == "server_wait" and history.get("http_status"):
                text += f" 과거 목록의 HTTP {history['http_status']} 응답으로 대기합니다."
            elif history["status"] in {
                "period_unconfirmed",
                "partial_page",
                "list_requires_review",
            }:
                text += " 과거 범위는 부분 확인 상태입니다."
            elif history.get("resumed"):
                text += " 이전 과거 조사 위치를 재확인했습니다."
        if due := result.get("history_recheck_kst"):
            if not result.get("last_history_turn"):
                text += " 과거 범위는 부분 확인 상태입니다."
            text += f" {due} (한국 시간) 이후 첫 쪽부터 과거 목록을 재확인합니다."
        if held := _native_hold_summary(result):
            text += " " + held
        if reused := result.get("reused_native_files"):
            text += f" 이전 우클릭 저장본 {reused}장을 재확인했습니다."
        if "session_post_saved_files" in result:
            saved = result["session_post_saved_files"]
            text += f" 이 중 이번 감시 시작 이후 작성이 확인된 글에서 {saved}장을 저장했습니다."
        if result.get("session_only"):
            text += (
                f" 본문 시각이 조건을 충족하지 않아 건너뛴 글 {result['session_skipped_posts']}건."
            )
        if "session_filtered_rows" in result:
            text += (
                f" 날짜 조건으로 후보 등록을 건너뛴 목록 행 {result['session_filtered_rows']}건."
            )
            if result.get("head_checks", {}).get("session_baseline"):
                text += (
                    " 첫 쪽의 글이 모두 감시 시작 전이어서 그 쪽을 이번 감시의 기준으로 삼았습니다."
                )
        if count := result.get("revision_files"):
            text += f" 현재 본문 이미지 {count}장은 해당 순번의 revision- 하위 폴더에 있습니다."
        if unresolved := result["image_save_counts"].get("name_unresolved", 0):
            text += f" 파일명을 확정하지 못해 보류한 이미지 {unresolved}장."
        if result.get("missing_post_outcomes"):
            counts = result["missing_post_outcomes"]
            text += (
                f" 본문 404·410 또는 삭제 안내로 대기에서 제외 {counts.get('unavailable', 0)}건, "
                f"대상 불명으로 1시간 보류 {counts.get('deferred', 0)}건."
            )
        if count := result.get("due_retry_attempts"):
            text += (
                f" 재시도 시각이 지난 글 {count}건을 우선 확인했고 "
                f"이 중 {result['due_retry_completed']}건의 본문 판정을 마쳤습니다."
            )
            if "due_retry_saved_files" in result:
                text += (
                    f" 우선 재시도에서 기존 파일 {result['due_retry_verified_files']}장을 확인하고 "
                    f"{result['due_retry_saved_files']}장을 새로 저장했습니다."
                )
        if count := result.get("image_list_rechecks"):
            text += (
                f" 열린 글에서 이미지 목록을 {count}회 다시 읽었고 "
                f"그중 {result['image_list_confirmations']}회 목록을 확인했습니다."
            )
        if count := result.get("response_deferred_posts"):
            text += f" 이미지 응답을 검증하지 못해 1시간 뒤로 미룬 글 {count}건(누적 시도 기준)."
        if count := result.get("date_deferred_posts"):
            text += f" 본문 작성 시각 확인을 1시간 뒤로 미룬 횟수 {count}회."
        if count := result.get("structure_deferred_posts"):
            text += f" 본문 구조 확인을 1시간 뒤로 미룬 글 {count}건(누적 시도 기준)."
        if count := result.get("image_deferred_posts"):
            text += f" 이미지 확인을 마치지 못해 1시간 재시도로 넘긴 글 {count}건(누적 시도 기준)."
        if reasons := result.get("excluded_image_reasons"):
            text += " " + _excluded_summary(reasons)
        if count := result.get("oldest_priority_attempts"):
            seconds = result["oldest_priority_max_wait_seconds"]
            hours, remainder = divmod(seconds, 3600)
            text += (
                f" 오래 기다린 순서로 {count}건 시도했고, 이 중 가장 긴 발견 후 대기는 "
                f"{hours}시간 {remainder // 60}분 {remainder % 60}초였습니다."
            )
        if "picture_priority_attempts" in result and not result.get("session_only"):
            text += (
                f" 사진 표시로 우선 선택한 글 {result['picture_priority_attempts']}건 중 "
                f"본문 이미지를 확인한 글 {result['picture_priority_with_images']}건, "
                f"저장 {result['picture_priority_saved_files']}장."
            )
        if "followup_pages" in result:
            text += (
                f" 둘째 쪽 확인 {result['followup_pages']}회, "
                f"그 쪽에서 새로 등록한 글 {result['followup_new_candidates']}건."
            )
        if result.get("followup_limited_cycles"):
            text += (
                f" 추가 목록 확인으로 {result['followup_limited_cycles']}회차에서 "
                f"본문 확인 {result['followup_deferred_picks']}건을 대기열에 남겼습니다"
                " (회차별 누적)."
            )
        if result.get("third_pages"):
            text += (
                f" 셋째 쪽 확인 {result['third_pages']}회, "
                f"그 쪽에서 새로 등록한 글 {result['third_new_candidates']}건."
            )
        if result.get("gap_turns"):
            text += (
                f" 감시 중 미확인 구간 {result['gap_turns']}회 재확인, "
                f"목록 {result['gap_pages']}쪽, 신규 후보 {result['gap_new_candidates']}건, "
                f"연결한 구간 {result['gaps_connected']}건."
            )
        if result.get("unresolved_windows"):
            text += f" 기록된 구간 누적 {result['unresolved_windows']}회."
            if "remaining_gaps" in result:
                text += f" 현재 미확인 구간 {result['remaining_gaps']}건."
        if change := result.get("queue_change"):
            text += (
                f" 전체 대기 글은 시작 {change['initial']}건 → 종료 {change['final']}건"
                f" (증감 {change['delta']:+d}건). 신규 등록 {result['new_candidates']}건, "
                f"본문 판정 완료 {change['completed']}건, "
                f"열 수 없어 제외 {change['unavailable']}건."
                f" 남은 글 중 재시도 시각 대기 {change['retry_waiting']}건."
            )
            if (seconds := change["oldest_wait_seconds"]) is not None:
                hours, remainder = divmod(seconds, 3600)
                minutes, seconds = divmod(remainder, 60)
                text += f" 남은 글의 최장 대기 시간은 {hours}시간 {minutes}분 {seconds}초입니다."
        elif "pending_candidates" in result:
            text += f" 전체 대기 후보 {result['pending_candidates']}건."
        if "session_pending_candidates" in result:
            text += f" 이 중 이번 실행의 새 글 후보 {result['session_pending_candidates']}건."
        if result.get("next_request_kst") and result["status"] in {"waiting", "server_wait"}:
            text += f" 다음 요청 가능 시각 {result['next_request_kst']} (한국 시간)."
        return text + http_503_summary(result) + partial_head_summary(result)
    selection_note = ""
    if "saved_search_restored" in result:
        source = (
            "저장된 검색을 선택했습니다."
            if result["saved_search_restored"]
            else "화면의 검색 조건을 사용했습니다."
        )
        selection_note = (
            f" {source} 이 검색의 대기 글은 시작 {result['pending_at_start']}건,"
            f" 종료 {result['pending_at_end']}건입니다."
        )
    if "cycles" in result:
        turns = " ".join(f"{i}차: {summary_ko(turn)}" for i, turn in enumerate(result["cycles"], 1))
        return turns + selection_note
    parts = [messages[result["status"]]]
    if result["status"] == "cancelled" and "reference_attempt" in result:
        parts = ["사용자 요청으로 저장 파일명 대조를 중지했습니다."]
    if "image_save_counts" in result and result["status"] == "page_checked":
        parts = ["다음 글 이미지 수집을 마쳤습니다."]
    if "queue_limit" in result:
        if result["status"] == "page_checked":
            parts = ["저장된 대기 글 수집을 마쳤습니다."]
        elif result["status"] == "cancelled":
            parts = ["사용자 요청으로 대기 글 수집을 중지했습니다."]
        if result.get("backlog_scope") == "date_position" and result["status"] == "queue_empty":
            parts = ["종료일 위치에서 발견한 대기 글이 없습니다."]
        if result.get("backlog_scope") == "date_position" and result.get("post_results"):
            first = result["post_results"][0]
            if first.get("selection_reason") == "due_retry":
                parts.append("재시도 시각이 된 글을 첫 수집 대상으로 선택했습니다.")
                if counts := first.get("image_save_counts"):
                    parts.append(
                        f"이 글에서 기존 파일 {counts.get('already_saved', 0)}장 확인, "
                        f"새 파일 {first['saved_files']}장 저장."
                    )
        if result.get("backlog_scope") == "selected_page" and result["status"] == "queue_empty":
            parts = ["이 쪽에 처리할 대기 글이 없습니다."]
        if result.get("backlog_scope") == "latest_connected_gap_retries":
            if result["status"] == "queue_empty":
                parts = ["최근 연결한 구간에 재시도할 대기 글이 없습니다."]
            else:
                parts.append("수집 범위는 최근 연결한 구간에서 이전에 시도한 대기 글입니다.")
        elif result.get("backlog_scope") == "latest_connected_gap":
            if result["status"] == "queue_empty":
                parts = ["최근 연결한 구간에 대기 글이 없습니다."]
            else:
                parts.append("수집 범위는 최근 연결한 구간입니다.")
        parts.append(
            f"시작 시 대기 {result['initial_pending']}건 중 "
            f"이번에 {len(result['post_results'])}건을 시도했습니다."
        )
        if result.get("next_candidate_kst"):
            parts.append(f"다음 후보 재시도 시각 {result['next_candidate_kst']} (한국 시간).")
    elif "post_results" in result:
        if result["status"] == "page_checked":
            parts = ["대기 글 묶음 수집을 마쳤습니다."]
        parts.append(f"수집 대상 최대 3건 중 {len(result['post_results'])}건을 시도했습니다.")
    if result["status"] in {"waiting", "server_wait"} and "next_request_kst" in result:
        parts.append(f"다음 요청 가능 시각 {result['next_request_kst']} (한국 시간).")
    if "startup_wait_seconds" in result:
        parts.append(f"시작 시 예약된 대기 시간 {result['startup_wait_seconds']:.1f}초.")
    if "ordinary_rows" in result:
        parts.append(
            f"일반 글 {result['ordinary_rows']}건 중 목록 날짜 기준 범위 안 "
            f"{result['in_range']}건, 밖 {result['outside']}건, 미확정 {result['unknown']}건."
        )
    if "pending_candidates" in result:
        parts.append(
            f"신규 후보 {result['new_candidates']}건, "
            f"남은 본문 후보 {result['pending_candidates']}건."
        )
    if count := result.get("response_deferred_posts"):
        parts.append(f"이미지 응답을 검증하지 못한 글 {count}건은 1시간 후부터 다시 확인합니다.")
    if count := result.get("date_deferred_posts"):
        parts.append(f"본문 작성 시각을 확인하지 못한 글 {count}건은 1시간 후부터 다시 확인합니다.")
    if count := result.get("structure_deferred_posts"):
        parts.append(f"본문 구조를 확인하지 못한 글 {count}건은 1시간 후부터 다시 확인합니다.")
    if count := result.get("image_deferred_posts"):
        parts.append(f"이미지 확인을 마치지 못한 글 {count}건은 1시간 후부터 다시 확인합니다.")
    if result.get("detail_pages"):
        parts.append(f"본문 방문 {result['detail_pages']}건.")
    if "body_images" in result:
        parts.append(
            f"본문 이미지 {result['body_images']}개, 제외 {result['excluded_images']}개, "
            f"확인 대기 {result['pending_images']}개."
        )
    if reasons := result.get("excluded_image_reasons"):
        parts.append(_excluded_summary(reasons))
    if "image_save_counts" in result:
        counts = result["image_save_counts"]
        existing = counts.get("already_saved", 0)
        deferred = sum(counts.values()) - result["saved_files"] - existing
        parts.append(
            f"새로 저장 {result['saved_files']}장, 기존 파일 {existing}장, 보류 {deferred}장."
        )
    if count := result.get("revision_files"):
        parts.append(f"현재 본문 이미지 {count}장은 해당 순번의 revision- 하위 폴더에 있습니다.")
    if result["status"] in {"body_saved", "already_saved"} or result.get("saved_files"):
        parts.append(r"저장 폴더는 %LOCALAPPDATA%\ImageMonitorSearch\saved-images 입니다.")
    if result.get("focus_resume") == "resumed":
        parts.append("전용 창에서 포커스를 확인하고 같은 글의 비교를 재개했습니다.")
    elif result.get("focus_resume") == "timed_out":
        parts.append("2분 동안 비교 재개 버튼과 전용 창의 포커스를 확인하지 못했습니다.")
    if retry_at := result.get("reference_retry_after_utc"):
        retry_kst = datetime.fromisoformat(retry_at).astimezone(SEOUL)
        parts.append(f"가장 빠른 재확인 시각은 한국 시간 {retry_kst:%m월 %d일 %H:%M:%S}입니다.")
    if reused := result.get("reused_native_files"):
        parts.append(f"이전 우클릭 저장본 {reused}장을 재확인했습니다.")
    if held := _native_hold_summary(result):
        parts.append(held)
    if missing := result.get("missing_reference_statuses"):
        parts.append(f"원래 글 주소가 404·410을 반환해 파일명 대조를 보류한 글 {len(missing)}건.")
    if count := result.get("deleted_reference_notices"):
        parts.append(f"삭제 안내를 확인해 파일명 대조를 보류한 글 {count}건.")
    if "saved_name_comparison" in result:
        labels = {
            "full_match": "우클릭 저장 창과 실제 파일의 이름이 확장자와 대소문자까지 일치합니다.",
            "stem_match": "확장자를 뺀 파일명이 일치합니다. 전체 파일명은 미확인입니다.",
            "different": "우클릭 저장 창의 이름과 실제 파일명이 다릅니다.",
        }
        parts.append(labels[result["saved_name_comparison"]])
    if result.get("native_name_ambiguous"):
        parts.append(
            "같은 이미지 내용에 여러 우클릭 이름이 확인되어 다음 검색의 자동 재사용을 보류합니다."
        )
    if pairs := result.get("response_name_comparisons"):
        labels = {"match": "일치", "different": "다름", "unavailable": "비교 자료 없음"}
        recorded = labels[pairs["recorded_to_disk"]]
        current = labels[pairs["current_to_disk"]]
        history = labels[pairs["recorded_to_current"]]
        parts.append(f"디스크 파일명 대조 결과는 수집 당시 {recorded}, 현재 {current}입니다.")
        parts.append(f"수집 당시와 현재 응답명 비교 결과는 {history}입니다.")
    if "comparison" in result:
        labels = {
            "full_match": "확장자를 포함한 이름이 일치합니다.",
            "stem_match": "이름 부분이 일치합니다. 전체 파일명은 미확정입니다.",
            "different": "일치하는 후보가 없습니다.",
            "no_candidate": "비교할 파일명 후보가 없습니다.",
        }
        parts.append(labels[result["comparison"]])
    if result.get("recorded_images"):
        parts.append(
            f"이미지 기록 {result['recorded_images']}개, "
            f"응답 관찰 {result['observed_image_responses']}개, "
            f"응답에서 읽은 파일명 후보 {result['response_filename_hints']}개."
        )
    return " ".join(parts) + selection_note
