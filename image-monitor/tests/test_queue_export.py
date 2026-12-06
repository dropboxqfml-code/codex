import json
from contextlib import closing
from pathlib import Path

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, summary_ko
from image_monitor.queue_export import export_queue_issues


def test_export_snapshots_one_search_and_preserves_previous_file(tmp_path):
    profile = SearchProfile.parse(DEFAULTS | {"keyword": "private keyword"})
    other = SearchProfile.parse(DEFAULTS | {"keyword": "other"})
    stamp = "2026-12-06T00:00:00+00:00"
    with closing(open_profiles(tmp_path / "db")) as db:
        db.executemany(
            """INSERT INTO search_candidates(scope,post,first_seen,uncertain,attempts,
               unavailable,retry_after_utc) VALUES(?,?,?,0,?,?,?)""",
            [
                (p.identity(), post, stamp, attempts, unavailable, retry)
                for p, post, attempts, unavailable, retry in [
                    (profile, "10001", 2, 1, stamp),
                    (profile, "10002", 3, 0, stamp),
                    (profile, "10003", 0, 0, ""),
                    (profile, "10004", 1, 0, ""),
                    (other, "10001", 2, 0, stamp),
                ]
            ],
        )
        db.commit()
        before = db.total_changes
        report = export_queue_issues(db, profile, tmp_path)
        assert db.total_changes == before
        assert report["status"] == "queue_issues_exported" and report["exported_posts"] == 2
        assert report["retry_scheduled_posts"] == report["unavailable_posts"] == 1
        assert profile.keyword not in json.dumps(report, ensure_ascii=False) + summary_ko(report)
        assert not any(report[k] for k in ("saved_files", "list_pages", "detail_pages"))
        path = tmp_path / "exports" / report["export_file"]
        contents = path.read_bytes()
        local = json.loads(contents)
        assert local["search"]["keyword"] == profile.keyword
        assert [
            (p["post"], p["state"], p["retry_after_utc"], p["attempts"]) for p in local["posts"]
        ] == [("10001", "unavailable", None, 2), ("10002", "retry_scheduled", stamp, 3)]
        db.execute("DELETE FROM search_candidates WHERE scope=?", (profile.identity(),))
        empty = export_queue_issues(db, profile, tmp_path)
        assert empty["exported_posts"] == 0 and empty["export_file"] != report["export_file"]
        assert json.loads((path.parent / empty["export_file"]).read_bytes())["posts"] == []
        assert path.read_bytes() == contents


def test_failed_export_preserves_older_snapshot_and_cleans_temp(tmp_path, monkeypatch):
    profile = SearchProfile.parse(DEFAULTS)
    with closing(open_profiles(tmp_path / "db")) as db:
        previous = export_queue_issues(db, profile, tmp_path)
        old_file = tmp_path / "exports" / previous["export_file"]
        contents = old_file.read_bytes()

        def fail(*args):
            raise PermissionError

        monkeypatch.setattr(Path, "replace", fail)
        result = export_queue_issues(db, profile, tmp_path)
    assert result["status"] == "queue_export_failed" and "export_file" not in result
    assert list(old_file.parent.iterdir()) == [old_file] and old_file.read_bytes() == contents
