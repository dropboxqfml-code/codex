"""Revisit one saved gap using consecutive links in the selected latest search window."""

import json
from datetime import UTC, datetime

from image_monitor import PUBLIC_VERSION
from image_monitor.configured_search import _queue_rows, _read_list
from image_monitor.list_inspection import _adjacent_latest_link
from image_monitor.list_links import build_list_url, validate_list_url

PAGE_BUDGET = 3
OPEN_GAPS = """FROM search_unresolved_windows g LEFT JOIN search_gap_progress r
    USING(scope,observed,previous_head,current_head)
    WHERE g.scope=? AND COALESCE(r.connected,0)=0"""


def recover_gap(db, profile, page, panel, *, now=lambda: datetime.now(UTC)):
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
    observed, previous, current, saved_url, saved_ids, started = db.execute(
        "SELECT g.observed,g.previous_head,g.current_head,r.page_url,r.page_ids,r.started "
        + OPEN_GAPS
        + """ ORDER BY (r.page_url IS NOT NULL) DESC, COALESCE(r.attempted,''),
                                  g.observed DESC LIMIT 1""",
        (scope,),
    ).fetchone()
    older, newer = set(json.loads(previous)), set(json.loads(current))
    endpoints = [int(post) for post in older | newer]
    lower, upper = min(endpoints), max(endpoints)
    bounds = profile.bounds(
        datetime.fromisoformat(
            db.execute("SELECT started FROM search_profiles WHERE scope=?", (scope,)).fetchone()[0]
        )
    )

    def remember(url, ids, found, connected=False):
        with db:
            db.execute(
                """INSERT OR REPLACE INTO search_gap_progress
                (scope,observed,previous_head,current_head,attempted,page_url,page_ids,
                 started,connected) VALUES(?,?,?,?,?,?,?,?,?)""",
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
                ),
            )

    url = saved_url or profile.url()
    try:
        saved_page = validate_list_url(url, search_type=profile.search)["page"]
        expected = build_list_url(
            profile.kind, profile.gallery, profile.keyword, saved_page, search_type=profile.search
        )
    except ValueError:
        expected = None
    if url != expected:
        remember(None, [], False)
        return result | {"status": "gap_restart"}
    checkpoint = set(json.loads(saved_ids)) if saved_url else set()
    for _ in range(PAGE_BUDGET):
        target = validate_list_url(url, search_type=profile.search)
        number = target["page"]
        panel.update(f"검색 목록 {number}쪽 확인 중 · 이번 신규 후보 {result['new_candidates']}건")
        listing = _read_list(db, profile, page, url, result, now, panel.wait, panel.stopped)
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
        if checkpoint and started and ids.isdisjoint(checkpoint) and not touches_new:
            remember(None, [], False)
            return result | {"status": "gap_restart"}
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
        link = _adjacent_latest_link(target, listing)
        if "url" not in link or (not started and not ids.isdisjoint(older)):
            remember(None, [], False)
            return result | {"status": "gap_unconfirmed"}
        remember(url, ids, started)
        url = link["url"]
    return result | {"status": "gap_continues"}
