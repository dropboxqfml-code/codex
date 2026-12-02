"""Collect from the site-selected search window for the inclusive end date of a period."""

from datetime import UTC, datetime

from image_monitor import PUBLIC_VERSION
from image_monitor.configured_search import (
    INTERVAL,
    _queue_rows,
    _read_list,
    _response_ok,
    _start_request,
    collect_backlog,
    record_failure,
    set_due,
    start_search,
)
from image_monitor.list_links import build_list_url
from image_monitor.paths import SEOUL
from image_monitor.period_scan import (
    PAGE_LIMIT,
    advance_unlisted_day,
    pending_group_end,
    scan_date_pages,
)

# The public gallery's fast-move control posts this form in the current document.
# Keep the form token in that page. Return scheduling data and reviewed date-lookup outcomes.
DATE_LOOKUP = r"""async args => {
 const one=(root, selector)=>{
  const nodes=root?.querySelectorAll(selector);
  return nodes?.length===1?nodes[0]:null;
 };
 if(location.origin!=='https://gall.dcinside.com' || location.href!==args.document)return null;
 const table=one(document,'article > .gall_listwrap.list > table.gall_list');
 const article=table?.parentElement.parentElement;
 const pager=one(article,':scope > .bottom_paging_wrap.re');
 const move=one(pager,':scope > .bottom_movebox > button.btn_schmove');
 const form=one(pager,':scope > .fast_move_lyr');
 if(!move || !move.checkVisibility({visibilityProperty:true,opacityProperty:true}) ||
    move.textContent.trim()!=='빠른 이동' || !one(form,'#calendarInput[readonly]') ||
    !one(form,'button.fast_move_btn') || one(document,'#gallery_id')?.value!==args.gallery ||
    one(document,'#s_type')?.value!==args.search ||
    one(document,'#s_keyword')?.value!==args.keyword ||
    window._GALLERY_TYPE_!==args.kind || typeof window.get_cookie!=='function')return null;
 const token=window.get_cookie('ci_c');
 if(!token)return null;
 if(!args.submit)return true;
 const response=await fetch('/ajax/search_ajax/search_date/',{
  method:'POST',mode:'same-origin',credentials:'same-origin',redirect:'error',
  signal:AbortSignal.timeout(30000),
  headers:{'X-Requested-With':'XMLHttpRequest'},
  body:new URLSearchParams({ci_t:token,date:args.date,id:args.gallery,keyword:args.keyword,
                            s_type:args.search,_GALLTYPE_:args.kind})
 });
 const result={status:response.status,retry:response.headers.get('Retry-After'),position:null};
 if(response.status!==200)return result;
 const body=await response.text();
 if(location.href!==args.document)return null;
 if(body.length>4096)return result;
 let parsed;
 try{parsed=JSON.parse(body);}catch{return result;}
 const p=parsed?.data;
 if(parsed?.result==='success' && p &&
    (typeof p==='string' || Number.isSafeInteger(p)) && /^-?[0-9]{1,20}$/.test(String(p)))
  result.position=String(p);
 if(parsed?.result==='success' && p===null && Object.keys(parsed).length===2 && form.isConnected){
  const hint=one(form,':scope > .pop_content.schmove > .inner.fast > .hint_txt.font_red');
  result.no_results=hint?.textContent.trim()===
   '! 검색 결과가 없습니다. 게시물 작성일을 다시 선택해 주세요.';
 }
 return result;
}"""


def scan_date_position(
    db,
    profile,
    page,
    root,
    accepted_at,
    panel,
    *,
    continue_pages=False,
    now=lambda: datetime.now(UTC),
):
    if profile.mode != "period":
        raise ValueError("지정 기간을 선택하세요.")
    bounds = profile.bounds(start_search(db, profile, accepted_at))
    result = dict(
        version=PUBLIC_VERSION,
        browser=profile.browser,
        stage="date_position",
        status="waiting",
        target_date=profile.end,
        list_pages=0,
        date_lookups=0,
        detail_pages=0,
        saved_files=0,
        in_range=0,
        outside=0,
        before_start=0,
        unknown=0,
        new_candidates=0,
    )

    if profile.end > now().astimezone(SEOUL).date().isoformat():
        return result | {"status": "date_position_future"}

    target_day = profile.end
    if continue_pages:
        scope = profile.identity()
        with db:
            db.execute(
                "INSERT OR IGNORE INTO period_lookup_days(scope,lookup_day) VALUES(?,?)",
                (scope, profile.end),
            )
            (target_day,) = db.execute(
                "SELECT lookup_day FROM period_lookup_days WHERE scope=?", (scope,)
            ).fetchone()
        result.update(target_date=target_day, prior_date=target_day != profile.end)

    def read_list(url):
        listing = _read_list(
            db, profile, page, url, result, now, panel.wait, panel.stopped, scoped_pagination=True
        )
        if listing is not None:
            result["list_pages"] += 1
            if (
                listing["status"] not in {"observed", "empty"}
                or listing["counts"]["list_containers"] != 1
            ):
                result["status"] = "list_requires_review"
                return None
        return listing

    panel.update("갤러리의 빠른 이동 양식을 확인 중")
    lookup_head = read_list(profile.url())
    if lookup_head is None:
        return result
    args = {
        "document": page.url,
        "date": target_day,
        "gallery": profile.gallery,
        "search": profile.search,
        "keyword": profile.keyword,
        "kind": {"normal": "G", "minor": "M", "mini": "MI"}[profile.kind],
    }
    try:
        if not page.evaluate(DATE_LOOKUP, args):
            return result | {"status": "date_form_unavailable"}
        panel.update(f"{target_day} 작성일의 검색 위치를 확인 중")
        if panel.stopped():
            return result | {"status": "cancelled"}
        if not _start_request(db, result, now, panel.wait, True, panel.stopped):
            return result
        result["date_lookups"] = 1
        lookup = page.evaluate(DATE_LOOKUP, args | {"submit": True})
        if lookup is None:
            return result | {"status": "date_form_unavailable", "date_lookups": 0}
        if not _response_ok(db, result, lookup["status"], lookup["retry"], now()):
            return result
    except Exception as error:
        set_due(db, result, now() + INTERVAL)
        record_failure(result, error)
        return result
    if lookup["position"] is None:
        if not (continue_pages and lookup.get("no_results")):
            return result | {"status": "date_position_unconfirmed"}
        if panel.stopped():
            return result | {"status": "cancelled"}
        advancement = advance_unlisted_day(db, profile, target_day, lookup_head)
        if advancement:
            result["progress"] = dict(status="period_unconfirmed", list_pages=0, **advancement)
        else:
            result["status"] = "date_position_unconfirmed"
            if pair := pending_group_end(db, profile, target_day):
                result["held_group_end"] = pair
    elif continue_pages:
        progress = scan_date_pages(
            db,
            profile,
            page,
            panel,
            bounds,
            now,
            page_limit=PAGE_LIMIT,
            date_position=str(int(lookup["position"])),
            lookup_day=target_day,
            lookup_head=lookup_head,
        )
        result["progress"] = progress
        result["list_pages"] += progress["list_pages"]
        for key in (
            "before_start",
            "in_range",
            "outside",
            "unknown",
            "new_candidates",
            "status",
            "next_request_kst",
            "http_status",
        ):
            if key in progress:
                result[key] = progress[key]
        if progress["status"] not in {"period_page_limit", "period_unconfirmed", "period_restart"}:
            return result
    if continue_pages:
        if panel.stopped():
            return result | {"status": "cancelled"}
        collection = collect_backlog(
            db, profile, page, root, panel, date_position_only=True, now=now
        )
        if result["status"] == "date_position_unconfirmed":
            if not collection["initial_pending"]:
                return result
            result["progress"] = dict(status="date_position_unconfirmed", list_pages=0)
    else:
        url = build_list_url(
            profile.kind,
            profile.gallery,
            profile.keyword,
            search_pos=lookup["position"],
            search_type=profile.search,
        )
        panel.update(f"{profile.end} 빠른 이동 결과 한 쪽을 확인 중")
        listing = read_list(url)
        if listing is None:
            return result
        if not listing["rows_complete"]:
            return result | {"status": "partial_page"}
        result["search_pos"] = listing["search_pos"]
        rows = listing["rows"]
        _queue_rows(db, profile.identity(), rows, bounds, now().isoformat(), result)
        if panel.stopped():
            return result | {"status": "cancelled"}
        collection = collect_backlog(
            db, profile, page, root, panel, page_posts=[row["post_id"] for row in rows], now=now
        )
    result.update(
        collection=collection,
        saved_files=collection["saved_files"],
        detail_pages=collection["detail_pages"],
        status=collection["status"],
    )
    for key in ("http_status", "image_http_status", "next_request_kst"):
        if key in collection:
            result[key] = collection[key]
    return result
