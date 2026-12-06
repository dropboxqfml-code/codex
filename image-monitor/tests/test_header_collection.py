import errno
import json
from contextlib import closing
from urllib.parse import quote

import pytest
from test_configured_search import Clock
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor import recorded_save
from image_monitor.configured_search import (
    DEFAULTS,
    PairedSearchTrial,
    SearchProfile,
    open_profiles,
    preview,
    start_search,
    summary_ko,
)
from image_monitor.shared_save_history import SharedSaveHistory


def test_collect_new_post_on_first_visit_and_resume_partial_save(browser, tmp_path, monkeypatch):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS | {"gallery": "fixture"})
    post = "https://gall.dcinside.com/board/view/?id=fixture&no=22"
    listing = profile.url()
    stamp = "2026.11.29 09:00:10"
    rows = f"""<table class="gall_list"><tr class="ub-content"><td class="gall_num">22</td>
      <td class="gall_tit"><a href="{post}">그림</a></td><td class="gall_writer">작성자</td>
      <td class="gall_date" title="{stamp}">09:00</td></tr></table>"""
    urls = [f"https://images.example/display-{n}" for n in range(5)]
    pictures = "".join(f'<img src="{url}">' for url in urls[:4])
    body = f"""<div class="gallview_head"><span class="gall_writer" data-nick="작성자"></span>
       <span class="gall_date" title="{stamp}">09:00</span><span class="title_subject">그림</span>
       </div><div class="write_div">{pictures}<div data-ad><img src="{urls[4]}"></div></div>"""
    data = fixture_assets("trial")["/render-first.png"][1]
    filename = "같은 이름.PNG"
    names = [filename, filename, None, "photo.jpg", "advert.png"]
    hits = []

    def serve(route):
        url = route.request.url
        hits.append(url)
        if url in (listing, post):
            route.fulfill(
                content_type="text/html; charset=utf-8", body=rows if url == listing else body
            )
        elif url in urls:
            name = names[urls.index(url)]
            headers = (
                {"Content-Disposition": "inline; filename*=UTF-8''" + quote(name)} if name else {}
            )
            route.fulfill(content_type="application/octet-stream", body=data, headers=headers)
        else:
            route.abort()

    publish = recorded_save.publish_response

    def fail_one_write(root, folder, *args):
        if folder.name == "image-2":
            raise OSError("simulated write failure")
        return publish(root, folder, *args)

    with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as context:
        context.route("**/*", serve)
        page = context.new_page()

        def run():
            return preview(
                db, profile, page, collect_root=tmp_path, now=clock.now, sleep=clock.sleep
            )

        monkeypatch.setattr(recorded_save, "publish_response", fail_one_write)
        first = run()
        assert first["status"] == "collection_retry", first
        assert (first["saved_files"], first["pending_candidates"]) == (1, 1)
        assert first["image_save_counts"] == dict(
            body_saved=1, file_write_failed=1, name_unresolved=1, name_format_mismatch=1
        )
        monkeypatch.setattr(recorded_save, "publish_response", publish)
        second = run()
        assert second["status"] == "page_checked", second
        assert (second["saved_files"], second["excluded_images"], second["pending_candidates"]) == (
            1,
            1,
            0,
        )
        assert second["image_save_counts"] == dict(
            already_saved=1, body_saved=1, name_unresolved=1, name_format_mismatch=1
        )
        for url in [listing, post, *urls]:
            assert hits.count(url) == 2
        files = sorted(p for p in (tmp_path / "saved-images").rglob("*") if p.is_file())
        assert [(f.parent.name, f.name, f.read_bytes()) for f in files] == [
            ("image-1", filename, data),
            ("image-2", filename, data),
        ]
        assert db.execute("SELECT count(*) FROM image_name_checks").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM image_collection_results").fetchone() == (4,)
        assert second["response_filename_hints"] == 3
        assert run()["detail_pages"] == 0


@pytest.mark.parametrize(
    ("disk_full", "sharing"),
    [
        (False, "off"),
        (True, "off"),
        (False, "ready"),
        (True, "ready"),
        (False, "empty"),
    ],
)
def test_two_searches_collect_one_shared_file(browser, tmp_path, monkeypatch, disk_full, sharing):
    clock = Clock()
    first, second = [
        SearchProfile.parse(DEFAULTS | {"gallery": "fixture", "keyword": word})
        for word in ("그림", "사진")
    ]
    post = "https://gall.dcinside.com/board/view/?id=fixture&no=22"
    src = "https://images.example/shared.png"
    data = fixture_assets("trial")["/render-first.png"][1]
    stamp = "2026.11.29 09:00:10"
    html = (
        f'<table class="gall_list"><tr class="ub-content"><td class="gall_num">22</td>'
        f'<td class="gall_tit"><a href="{post}">그림 사진</a></td><td class="gall_writer">닉</td>'
        f'<td class="gall_date" title="{stamp}">09:00</td></tr></table>'
    )
    body = (
        f'<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
        f'<span class="gall_date" title="{stamp}"></span><span class="title_subject">글</span>'
        f'</div><div class="write_div"><img src="{src}"></div>'
    )
    observed = []

    def serve(route):
        url = route.request.url
        if url == second.url():
            (saved,) = (tmp_path / "saved-images").rglob("shared.png")
            observed.append((saved, saved.read_bytes(), saved.stat().st_mtime_ns))
        if url in (first.url(), second.url(), post):
            route.fulfill(
                content_type="text/html; charset=utf-8", body=body if url == post else html
            )
        elif url == src:
            route.fulfill(
                content_type="image/png",
                body=data,
                headers={"Content-Disposition": 'inline; filename="shared.png"'},
            )
        else:
            route.abort()

    def full(*_):
        raise OSError(errno.ENOSPC, "simulated disk full")

    with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as ctx:
        for profile in (first, second):
            start_search(db, profile, clock.now())
        if sharing == "ready":
            with db:
                for profile, private in ((first, "30"), (second, "31")):
                    for post_id in (private, "41", "42", "22"):
                        db.execute(
                            "INSERT INTO search_candidates(scope,post,first_seen,uncertain,"
                            "retry_after_utc,unavailable) VALUES(?,?,?,0,?,?)",
                            (
                                profile.identity(),
                                post_id,
                                clock.now().isoformat(),
                                "2099-01-01T00:00:00+00:00"
                                if profile == second and post_id == "41"
                                else "",
                                int(profile == first and post_id == "42"),
                            ),
                        )
        ctx.route("**/*", serve)
        page = ctx.new_page()
        action = PairedSearchTrial(second, collect=True, prefer_shared=sharing != "off")
        options = dict(work_root=tmp_path, now=clock.now, sleep=clock.sleep)
        if disk_full:
            with monkeypatch.context() as m:
                m.setattr(recorded_save, "publish_response", full)
                stopped = action.run(db, first, page, **options)
            assert stopped["status"] == "disk_full" and len(stopped["searches"]) == 1
            assert stopped["saved_files"] == 0 and not observed
            assert stopped["searches"][0]["pending_at_end"] == (3 if sharing == "ready" else 1)
            if sharing == "ready":
                assert stopped["shared_candidate_found"] and not stopped["shared_post_checked"]
        result = action.run(db, first, page, **options)
        assert result["mode"] == "paired_search_collection"
        assert result["status"] == "page_checked" and result["searches_completed"] == 2, result
        assert (result["saved_files"], result["already_saved"]) == (1, 1)
        assert [t["image_save_counts"] for t in result["searches"]] == [
            {"body_saved": 1},
            {"already_saved": 1},
        ]
        if sharing == "off":
            assert "shared_candidate_found" not in result
        else:
            assert result["shared_candidate_found"] is (sharing == "ready")
            assert result["shared_post_checked"] is (sharing == "ready")
        assert [t["pending_at_end"] for t in result["searches"]] == (
            [2, 3] if sharing == "ready" else [0, 0]
        )
        ((saved, before_bytes, before_time),) = observed
        assert list((tmp_path / "saved-images").rglob("shared.png")) == [saved]
        assert (
            saved.read_bytes() == before_bytes == data and saved.stat().st_mtime_ns == before_time
        )
        receipts = db.execute(
            "SELECT scope,relative_path,sha256 FROM saved_response_files WHERE post='22'"
        ).fetchall()
        assert {r[0] for r in receipts} == {first.identity(), second.identity()}
        assert len({r[1:] for r in receipts}) == 1
        assert "새로 저장 1장, 기존 파일 재확인 1장" in summary_ko(result)

    with closing(open_profiles(tmp_path / "db")) as reopened:
        history = SharedSaveHistory(second)
        root = tmp_path / "saved-images"
        report = history.run(reopened, first, root)
        assert report["search_record_counts"] == [1, 1] and report["matching_records"] == 1
        assert report["shared_files"] == 1
        assert report["file_checks"] == dict(verified=1, missing=0, changed=0, unverified=0)
        assert "내용 확인 1장" in summary_ko(report)
        assert (report["saved_files"], report["list_pages"], report["detail_pages"]) == (0, 0, 0)
        assert saved.stat().st_mtime_ns == before_time
        saved.write_bytes(b"modified")
        assert history.run(reopened, first, root)["file_checks"]["changed"] == 1
        saved.unlink()
        assert history.run(reopened, first, root)["file_checks"]["missing"] == 1
        reopened.execute(
            "UPDATE saved_response_files SET relative_path='../outside' WHERE scope=?",
            (second.identity(),),
        )
        mismatch = history.run(reopened, first, root)
        assert mismatch["shared_post_found"] and mismatch["matching_records"] == 0
        assert mismatch["shared_files"] == 0
        reopened.execute("UPDATE saved_response_files SET relative_path='../outside'")
        assert history.run(reopened, first, root)["file_checks"]["unverified"] == 1
        reopened.execute("DELETE FROM saved_response_files WHERE scope=?", (first.identity(),))
        assert not history.run(reopened, first, root)["shared_post_found"]


@pytest.mark.parametrize("post_count", [0, 1, 5, 6])
def test_recent_shared_files_count_distinct_posts_and_respect_limit(tmp_path, post_count):
    first, second = [SearchProfile.parse(DEFAULTS | {"keyword": k}) for k in ("first", "second")]
    with closing(open_profiles(tmp_path / "db")) as db:
        for post in range(1, post_count + 1):
            for profile in (first, second):
                for order in range(1, post + 1):
                    db.execute(
                        "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
                        (
                            profile.identity(),
                            str(post),
                            str(order),
                            "chrome",
                            order,
                            "p.png",
                            "0" * 64,
                        ),
                    )
        # A newer receipt belonging only to the first search cannot displace a common post.
        db.execute(
            "INSERT INTO saved_response_files VALUES(?,?,?,?,?,?,?)",
            (first.identity(), "9", "1", "chrome", 1, "p.png", "0" * 64),
        )
        result = SharedSaveHistory(second, recent=True).run(db, first, tmp_path)
        assert result["posts_checked"] == min(post_count, 5)
        assert result["more_posts"] is (post_count > 5)
        counts = list(range(post_count, max(post_count - 5, 0), -1))
        assert [p["shared_files"] for p in result["posts"]] == counts
        if counts:
            assert result["file_checks"]["missing"] == sum(counts)
            assert result["matching_records"] == result["shared_files"] == sum(counts)
            assert result["search_record_counts"] == [sum(counts)] * 2
            assert f"공통 글 {len(counts)}건" in summary_ko(result)


@pytest.mark.parametrize("interrupted", [False, True])
def test_batch_reads_list_once_and_resumes_queue(browser, tmp_path, interrupted):
    clock = Clock()
    profile = SearchProfile.parse(DEFAULTS | {"gallery": "fixture"})
    start = clock.now()
    prefix = "https://gall.dcinside.com/board/view/?id=fixture&no="
    listing = profile.url()
    stamp = "2026.11.29 09:00:10"
    ids = ["24", "23", "22", "21"]
    rows = "".join(
        f'<tr class="ub-content"><td class="gall_num">{n}</td>'
        f'<td class="gall_tit"><a href="{prefix}{n}">그림</a></td>'
        f'<td class="gall_writer">작성자</td><td class="gall_date" title="{stamp}">09:00</td></tr>'
        for n in ids
    )
    visits = []
    image = fixture_assets("trial")["/render-first.png"][1]

    def serve(route):
        url = route.request.url
        if route.request.resource_type == "document":
            visits.append((url, clock.now()))
        if url == listing:
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f'<table class="gall_list">{rows}</table>',
            )
        elif url == prefix + "23":
            if interrupted:
                route.fulfill(
                    status=429,
                    content_type="text/html",
                    body="wait",
                    headers={"Retry-After": "600"},
                )
            else:
                route.fulfill(status=404, content_type="text/html", body="gone")
        elif url.startswith(prefix):
            n = url.removeprefix(prefix)
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f"""
                <div class="gallview_head"><span class="gall_writer" data-nick="작성자"></span>
                <span class="gall_date" title="{stamp}">09:00</span>
                <span class="title_subject">그림</span></div>
                <div class="write_div"><img src="https://images.example/{n}"></div>""",
            )
        elif url.startswith("https://images.example/"):
            route.fulfill(
                body=image,
                content_type="image/png",
                headers={"Content-Disposition": 'inline; filename="same.PNG"'},
            )
        else:
            route.abort()

    with browser.new_context() as context:
        context.route("**/*", serve)

        def run():
            with closing(open_profiles(tmp_path / "search.db")) as db:
                page = context.new_page()
                try:
                    return preview(
                        db,
                        profile,
                        page,
                        accepted_at=start,
                        now=clock.now,
                        sleep=clock.sleep,
                        collect_root=tmp_path,
                        batch=True,
                    )
                finally:
                    page.close()

        first = run()
        attempted = 2 if interrupted else 3
        assert first["stage"] == "post", str(first)
        assert [url for url, _ in visits] == [listing, *(prefix + n for n in ids[:attempted])]
        assert [int((ts - start).total_seconds()) for _, ts in visits] == [
            i * 60 for i in range(attempted + 1)
        ]
        assert len(first["post_results"]) == attempted and first["list_pages"] == 1
        assert first["new_candidates"] == 4
        assert first["status"] == ("server_wait" if interrupted else "page_checked")
        if not interrupted:
            missing = first["post_results"][1]
            assert missing["missing_response_target"] == "same_post"
            assert missing["missing_post_outcome"] == "unavailable"
        saved = 1 if interrupted else 2
        assert first["saved_files"] == first["detail_pages"] == saved
        assert first["image_save_counts"] == {"body_saved": saved}
        assert first["pending_candidates"] == (3 if interrupted else 1)
        assert f"새로 저장 {saved}장" in summary_ko(first)
        if interrupted:
            assert run()["status"] == "waiting" and len(visits) == 3
            clock.sleep(600)
            interrupted = False
        second = run()
        assert second["new_candidates"] == second["pending_candidates"] == 0
        assert second["status"] == "page_checked"
        assert second["saved_files"] + first["saved_files"] == 3
        assert [url for url, _ in visits].count(prefix + "24") == 1
        assert len(list((tmp_path / "saved-images").rglob("same.PNG"))) == 3
        empty = run()
        assert empty["status"] == "page_checked" and empty["post_results"] == []
        assert empty["list_pages"] == 1 and empty["detail_pages"] == 0


@pytest.mark.parametrize(
    ("winerror", "expected"),
    [(39, "disk_full"), (112, "disk_full"), (5, "file_write_failed"), (19, "file_write_failed")],
)
def test_windows_write_error_controls_remaining_images(tmp_path, monkeypatch, winerror, expected):
    profile = SearchProfile.parse(DEFAULTS | {"gallery": "fixture"})
    images = [
        dict(stable_key=str(n), body_order=n, display_url=str(n), natural_width=8, natural_height=8)
        for n in (1, 2)
    ]

    def fail(*args):
        error = OSError(errno.EACCES, "simulated write failure")
        error.winerror = winerror
        raise error

    monkeypatch.setattr(recorded_save, "publish_response", fail)
    result = {"saved_files": 0}
    outcomes = recorded_save.collect_images(
        profile, "22", images, lambda _: (b"data", "test.png"), tmp_path, result
    )
    assert outcomes == {"1": expected}
    assert result["storage_stop_image_order"] == 1
    assert result["storage_unattempted_images"] == 1


@pytest.mark.parametrize(
    ("case", "wait_seconds", "expected_status"),
    [
        ("429", 600, 429),
        ("multiple", 900, 503),
        ("bare429", 60, 429),
        ("bare503", 60, 503),
        ("repeat503", 600, 503),
        ("ad_only", 0, None),
        ("ad503_only", 0, None),
    ],
)
def test_body_image_server_wait_across_restart(
    browser, tmp_path, case, wait_seconds, expected_status
):
    from datetime import datetime, timedelta
    from email.utils import format_datetime

    from test_search_backlog import Panel

    from image_monitor.search_monitor import monitor

    clock = Clock()
    start = clock.now()
    profile = SearchProfile.parse(DEFAULTS | {"gallery": "fixture"})
    base = "https://gall.dcinside.com/board/view/?id=fixture&no="
    image_url = "https://images.example/"
    png = fixture_assets("trial")["/render-first.png"][1]
    recovering = False
    repeat_without_header = False
    requests = []
    posts = []

    def serve(route):
        url = route.request.url
        requests.append((url, clock.now()))
        if url == profile.url():
            rows = "".join(
                f'<tr class="ub-content"><td class="gall_num">{n}</td><td class="gall_tit">'
                f'<a href="{base}{n}">글</a></td><td class="gall_writer">닉</td>'
                '<td class="gall_date" title="2026.11.29 09:00:01">09:00</td></tr>'
                for n in ("22", "21")
            )
            html = f'<table class="gall_list">{rows}</table>'
        elif url.startswith(base):
            post = url.removeprefix(base)
            posts.append(post)
            pictures = (
                (
                    f'<img src="{image_url}a"><img src="{image_url}b">'
                    f'<div data-ad><img src="{image_url}ad"></div>'
                )
                if post == "22"
                else ""
            )
            html = (
                '<div class="gallview_head"><span class="gall_writer" data-nick="닉"></span>'
                '<span class="gall_date" title="2026.11.29 09:00:01">09:00</span>'
                '<span class="title_subject">글</span></div>'
                f'<div class="write_div">{pictures}</div>'
            )
        elif url.startswith(image_url):
            name = url.removeprefix(image_url)
            if name == "ad" and case == "ad503_only":
                route.fulfill(status=503, body="wait")
            elif name == "ad":
                route.fulfill(status=429, headers={"Retry-After": "3600"}, body="wait")
            elif not recovering and name == "a" and case not in {"ad_only", "ad503_only"}:
                bare = case in {"bare429", "bare503"} or repeat_without_header
                headers = {} if bare else {"Retry-After": "600"}
                status = 503 if case in {"bare503", "repeat503"} else 429
                route.fulfill(status=status, headers=headers, body="wait")
            elif not recovering and name == "b" and case == "multiple":
                due = format_datetime(clock.now() + timedelta(seconds=900), usegmt=True)
                route.fulfill(status=503, headers={"Retry-After": due}, body="wait")
            else:
                route.fulfill(
                    content_type="image/png",
                    body=png,
                    headers={"Content-Disposition": f'inline; filename="{name}.png"'},
                )
            return
        else:
            route.abort()
            return
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    def run():
        with closing(open_profiles(tmp_path / "db")) as db, browser.new_context() as context:
            context.route("**/*", serve)
            return monitor(
                db,
                profile,
                context.new_page(),
                tmp_path,
                start,
                Panel(clock),
                now=clock.now,
                cycle_limit=1,
            )

    first = run()
    if not wait_seconds:
        assert first["status"] == "monitor_completed" and posts == ["22", "21"]
        assert first["saved_files"] == 2 and first["pending_candidates"] == 0
        return
    assert first["status"] == "server_wait" and first["image_http_status"] == expected_status, first
    assert str(expected_status) in summary_ko(first)
    assert first["saved_files"] == 0 and first["pending_candidates"] == 2 and posts == ["22"]
    due = datetime.fromisoformat(first["next_request_kst"])
    assert due == clock.now() + timedelta(seconds=wait_seconds)
    if wait_seconds > 60:
        before = len(requests)
        assert run()["status"] == "waiting" and len(requests) == before
    if case == "repeat503":
        repeat_without_header = True
        clock.sleep(wait_seconds)
        again = run()
        assert again["status"] == "server_wait" and again["image_http_status"] == 503
        assert posts == ["22", "22"] and again["pending_candidates"] == 2
        assert again["saved_files"] == 0
        wait_seconds = 60
        due = datetime.fromisoformat(again["next_request_kst"])
        assert due == clock.now() + timedelta(seconds=wait_seconds)
    recovering = True
    before = len(requests)
    clock.sleep(wait_seconds - 1)
    final = run()
    assert requests[before][1] >= due
    assert final["status"] == "monitor_completed" and final["pending_candidates"] == 0
    assert final["due_retry_completed"] == 1
    assert posts == (["22", "22", "22", "21"] if case == "repeat503" else ["22", "22", "21"])
    assert final["saved_files"] == 2
    if case in {"bare503", "repeat503"}:
        print(
            json.dumps(
                dict(
                    image_wait_case=case,
                    cooldown_seconds=wait_seconds,
                    post_visits=posts,
                    saved_after_recovery=final["saved_files"],
                )
            )
        )
