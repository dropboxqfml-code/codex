"""Revisit one saved gap using consecutive links in the selected latest search window."""

import json
from datetime import UTC, datetime

from image_monitor import PUBLIC_VERSION
from image_monitor.configured_search import _queue_rows, _read_list, visit
from image_monitor.list_inspection import _adjacent_latest_link
from image_monitor.list_links import build_list_url, validate_list_url

PAGE_BUDGET = 3
RESUMED_PAGE_BUDGET = 6
OPEN_GAPS = """FROM search_unresolved_windows g LEFT JOIN search_gap_progress r
    USING(scope,observed,previous_head,current_head)
    WHERE g.scope=? AND COALESCE(r.connected,0)=0"""


def gap_post_range(previous, current):
    endpoints = [int(post) for post in (*previous, *current)]
    return min(endpoints), max(endpoints)


def recover_gap(
    db, profile, page, panel, *, max_pages=None, now=lambda: datetime.now(UTC), visit_document=visit
):
    scope = profile.identity()
    remaining = db.execute("SELECT count(*) " + OPEN_GAPS, (scope,)).fetchone()[0]
    result = dict(
        version=PUBLIC_VERSION,
        browser=profile.browser,
        status="waiting",
        stage="gap_list",
        remaining_gaps=remaining,
        list_pages=0,
        detail_pages=0,
        saved_files=0,
        new_candidates=0,
    )
    if not remaining:
        return result | {"status": "no_open_gap"}
    observed, previous, current, saved_url, saved_ids, started, seek_url = db.execute(
        "SELECT g.observed,g.previous_head,g.current_head,r.page_url,r.page_ids,"
        "r.started,r.seek_url "
        + OPEN_GAPS
        + """ ORDER BY (r.page_url IS NOT NULL) DESC, COALESCE(r.attempted,''),
                                  g.observed DESC LIMIT 1""",
        (scope,),
    ).fetchone()
    older, newer = set(json.loads(previous)), set(json.loads(current))
    lower, upper = gap_post_range(older, newer)
    bounds = profile.bounds(
        datetime.fromisoformat(
            db.execute("SELECT started FROM search_profiles WHERE scope=?", (scope,)).fetchone()[0]
        )
    )

    def remember(url, ids, found, connected=False, seek=None):
        with db:
            db.execute(
                """INSERT OR REPLACE INTO search_gap_progress
                (scope,observed,previous_head,current_head,attempted,page_url,page_ids,
                 started,connected,seek_url) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope,
                    observed,
                    previous,
                    current,
                    now().isoformat(),
                    url,
                    json.dumps(sorted(ids)),
                    int(found),
                    int(connected),
                    seek,
                ),
            )

    def scoped_page(url):
        try:
            number = validate_list_url(url, search_type=profile.search)["page"]
            expected = build_list_url(
                profile.kind, profile.gallery, profile.keyword, number, search_type=profile.search
            )
        except ValueError:
            return None
        return number if url == expected else None

    checkpoint = set(json.loads(saved_ids)) if saved_url else set()
    url = seek_url or saved_url or profile.url()
    number = scoped_page(url)
    anchor_page = scoped_page(saved_url) if saved_url else None
    if (
        number is None
        or (saved_url and anchor_page is None)
        or (
            seek_url and (not anchor_page or not started or not checkpoint or number <= anchor_page)
        )
    ):
        remember(None, [], False)
        return result | {"status": "gap_restart"}
    if saved_url:
        result["resume_page"] = number
    budget = RESUMED_PAGE_BUDGET if started and checkpoint else PAGE_BUDGET
    if max_pages is not None:
        budget = min(budget, max_pages)
    result["page_budget"] = budget
    for _ in range(budget):
        target = validate_list_url(url, search_type=profile.search)
        number = target["page"]
        panel.update(
            f"미확인 구간 · 검색 목록 {number}쪽 확인 중 · 신규 후보 {result['new_candidates']}건"
        )
        listing = _read_list(
            db,
            profile,
            page,
            url,
            result,
            now,
            panel.wait,
            panel.stopped,
            visit_document=visit_document,
        )
        if listing is None:
            return result
        result.update(list_pages=result["list_pages"] + 1, last_gap_page=number)
        if (
            listing["status"] not in {"observed", "empty"}
            or listing["counts"]["list_containers"] != 1
        ):
            return result | {"status": "list_requires_review"}
        if not listing["rows_complete"]:
            return result | {"status": "partial_page"}
        rows = listing["rows"]
        ids = {r["post_id"] for r in rows}
        touches_new = not ids.isdisjoint(newer)
        link = _adjacent_latest_link(target, listing)
        if checkpoint and started and ids.isdisjoint(checkpoint) and not touches_new:
            # Numbers only indicate a direction. Keep the original anchor until an
            # observed post actually overlaps, even across stops and rate limits.
            if ids and min(map(int, ids)) > max(map(int, checkpoint)) and "url" in link:
                url = link["url"]
                remember(saved_url, checkpoint, True, seek=url)
                result["resume_evidence"] = "seeking_checkpoint"
                result["seek_pages"] = result.get("seek_pages", 0) + 1
                continue
            remember(None, [], False)
            return result | {"status": "gap_restart", "resume_evidence": "disconnected"}
        if checkpoint and started:
            result["resume_evidence"] = (
                "checkpoint_overlap" if not ids.isdisjoint(checkpoint) else "newer_head"
            )
        checkpoint = set()
        started = bool(started or touches_new)
        result["gap_start_found"] = started
        if started:
            counts = dict(in_range=0, outside=0, unknown=0, new_candidates=0)
            _queue_rows(
                db,
                scope,
                [r for r in rows if lower <= int(r["post_id"]) <= upper],
                bounds,
                now().isoformat(),
                counts,
            )
            result["new_candidates"] += counts["new_candidates"]
            if not ids.isdisjoint(older):
                remember(None, [], True, connected=True)
                return result | {"status": "gap_connected", "remaining_gaps": remaining - 1}
        if "url" not in link or (not started and not ids.isdisjoint(older)):
            remember(None, [], False)
            return result | {"status": "gap_unconfirmed"}
        remember(url, ids, started)
        url = link["url"]
    return result | {"status": "gap_seeking" if checkpoint else "gap_continues"}
