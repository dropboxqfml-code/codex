"""Replay the two alpha.38 field observations with invented post identities."""

from functools import partial

import pytest
from test_monitor_frontier_relocation_integration import bookmark, seed_fifth_page
from test_monitor_long_gap import read_state
from test_monitor_recent_tail_integration import due_clock
from test_watch_planner import live_link, survey_exclusion
from test_watch_runtime import BrowserFactory, observed, snapshot

from image_monitor import watch_runtime
from image_monitor.monitor_auto_discovery import run_auto_discovery
from image_monitor.monitor_list_review import previous_list_review
from image_monitor.queue import QueueStore
from image_monitor.watch_store import MONITOR_SCOPE, WatchStore

HEAD = list(range(40, 20, -1))
TAIL = [20, 19, 18, 17, 16, 15, 14, 13, 1, 12, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2]


def field_page(page, ranks, stamp, *, ads):
    excluded = [survey_exclusion()]
    result = snapshot(
        [900000 + rank for rank in ranks],
        stamp,
        page=page,
        links=[live_link(page + 1), live_link(1, "-30")],
        excluded_rows=excluded,
    )
    if ads:
        for row in result["rows"][10:]:
            row["row_order"] += 2
        excluded.extend(
            {"row_order": pos, "reason": "ad", "role_flags": {"is_ad": True, "is_pinned": False}}
            for pos in (12, 13)
        )
    return result


def field_scan(watch, *, ads, head=HEAD, tail=TAIL, fault=None):
    def outcome(stamp):
        result = observed(
            lambda t: field_page(1, head, t, ads=ads), lambda t: field_page(2, tail, t, ads=False)
        )(stamp)
        if fault:
            fault(result)
        return result

    return run_auto_discovery(
        watch,
        clock=due_clock(watch),
        interval_seconds=60,
        run_cycle=partial(watch_runtime.run_watch_trial, backend_factory=BrowserFactory(outcome)),
    )


def test_field_inversion_survives_reopen_ads_deletion_and_page_overlap(tmp_path, monkeypatch):
    monkeypatch.setattr(watch_runtime, "require_windows", lambda: None)
    watch = tmp_path / "watch"
    seed_fifth_page(watch)
    checkpoint, before = read_state(watch)
    prior = bookmark(watch)

    for ads, expected in ((False, 40), (True, 0)):
        turn = field_scan(watch, ads=ads)
        assert turn["status"] == "review" and turn["new_candidates"] == expected, turn
        assert turn["review"]["order_page_discovery"] == {"eligible": 20, "new": expected // 2}
        assert turn.get("order_recheck_at") and bookmark(watch) == prior
        current, registered = read_state(watch)
        assert current == checkpoint
        assert registered.keys() - before.keys() == {str(900000 + n) for n in HEAD + TAIL}
        if not ads:
            first = registered
        else:
            assert registered == first
    replay = previous_list_review(watch, include_order_replay=True)["order_replay"]
    first_scan, second_scan = replay["observations"]
    assert replay["distinct_posts"] == 40
    assert first_scan["pages"][0]["rows"] == ["survey", *HEAD]
    assert second_scan["pages"][0]["rows"] == ["survey", *HEAD[:10], "ad", "ad", *HEAD[10:]]
    assert (
        second_scan["pages"][1]
        == first_scan["pages"][1]
        == {
            "page": 2,
            "rows": ["survey", *TAIL],
            "adjacent_page_link": True,
            "other_search_window_link": True,
        }
    )
    # Rank 40 disappears. Rank 21 straddles the boundary. Rank 41 appears twice.
    changed = field_scan(watch, ads=False, head=HEAD[1:], tail=[21, *TAIL[:8], 41, 41, *TAIL[9:]])
    assert changed["new_candidates"] == 1
    assert changed["review"]["order_page_discovery"] == {"eligible": 20, "new": 1}
    current, registered = read_state(watch)
    assert registered.keys() - first.keys() == {"900041"}
    assert all(registered[key] == value for key, value in first.items())
    assert current == checkpoint and bookmark(watch) == prior


@pytest.mark.parametrize(
    "fault", ["retry", "unmatched_visit", "unverified_layout", "wrong_identity"]
)
def test_unconfirmed_order_page_cannot_add_candidates(tmp_path, monkeypatch, fault):
    monkeypatch.setattr(watch_runtime, "require_windows", lambda: None)
    watch = tmp_path / "watch"
    seed_fifth_page(watch)
    prior = bookmark(watch)

    def damage(outcome):
        last = outcome["pages"][-1]
        if fault == "retry":
            outcome["navigation"][-1]["retry_after"] = "60"
        elif fault == "unmatched_visit":
            outcome["navigation"][-1]["url"] = outcome["navigation"][0]["url"]
        elif fault == "unverified_layout":
            last["layout_status"] = "unverified"
        else:
            last["rows"][-1]["canonical_url"] = last["rows"][0]["canonical_url"]

    turn = field_scan(watch, ads=True, fault=damage)
    assert not turn.get("order_recheck_at")
    assert not (set(read_state(watch)[1]) & {str(900000 + n) for n in TAIL})
    assert bookmark(watch) == prior


def test_baseline_and_current_checkpoint_anchors_stay_excluded(tmp_path, monkeypatch):
    monkeypatch.setattr(watch_runtime, "require_windows", lambda: None)
    watch = tmp_path / "watch"
    seed_fifth_page(watch)
    with QueueStore(watch / "watch.sqlite", read_only=True) as queue:
        state = WatchStore(queue).get_state(MONITOR_SCOPE)
    old = int(state["baseline"]["anchor_ids"][0])
    current = int(state["checkpoint"]["anchor_ids"][0])
    before = read_state(watch)
    turn = field_scan(watch, ads=False, tail=[old - 900000, 2, current - 900000, 1])
    assert turn["review"]["order_page_discovery"] == {"eligible": 2, "new": 2}
    checkpoint, registered = read_state(watch)
    assert checkpoint == before[0]
    assert registered.keys() - before[1].keys() == {str(900000 + n) for n in [*HEAD, 1, 2]}
