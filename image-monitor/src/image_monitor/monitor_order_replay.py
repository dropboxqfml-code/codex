"""Share row equality and relative order across consecutive, receipt-bound observations."""

from image_monitor.search_list import MAX_PAGINATION, MAX_ROWS, SAFE_EXCLUSIONS
from image_monitor.watch_planner import _page, _scope
from image_monitor.watch_runtime import _stored_time
from image_monitor.watch_store import MONITOR_SCOPE


def build_order_replay(scans):
    attempts = []
    all_ids = set()
    for scan, review in scans:
        pages = []
        for raw in scan["result"]["private_observation"]["pages"]:
            page = _page(
                raw, _scope(MONITOR_SCOPE), _stored_time(scan["observed_at"]), "site_verified"
            )
            rows, excluded = page["rows"], page["excluded_rows"]
            if not page["rows_complete"] or len(rows) + len(excluded) > MAX_ROWS:
                raise ValueError("Invalid replay rows")
            positions = {row["row_order"]: int(row["post_id"]) for row in rows}
            all_ids.update(positions.values())
            for row in excluded:
                reason = row["reason"]
                positions[row["row_order"]] = reason if reason in SAFE_EXCLUSIONS else "excluded"
            links = page["links"]
            if len(links) > MAX_PAGINATION:
                raise ValueError("Too many replay links")
            pages.append(
                {
                    "page": page["page"],
                    "rows": [positions[pos] for pos in sorted(positions)],
                    "adjacent_page_link": any(
                        link["page"] == page["page"] + 1
                        and link["search_pos"] == page["search_pos"]
                        for link in links
                    ),
                    "other_search_window_link": any(
                        link["search_pos"] != page["search_pos"] for link in links
                    ),
                }
            )
        attempts.append(
            {
                "pages": pages,
                "issue": review["order_check"]["issue"],
                "committed_new_candidates": review["committed_new_candidates"],
            }
        )
    ranks = {number: rank for rank, number in enumerate(sorted(all_ids), start=1)}
    for attempt in attempts:
        for page in attempt["pages"]:
            page["rows"] = [ranks[row] if isinstance(row, int) else row for row in page["rows"]]
    return {"schema_version": 1, "distinct_posts": len(ranks), "observations": attempts}
