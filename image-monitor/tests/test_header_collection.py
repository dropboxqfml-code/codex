from contextlib import closing
from urllib.parse import quote

from test_configured_search import Clock
from test_search_list import browser as browser
from test_windows_post_pipeline import fixture_assets

from image_monitor import recorded_save
from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles, preview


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
