"""A local settings form; the selected site's first request is made after submission."""

import json
from datetime import UTC, datetime

from image_monitor.configured_search import (
    DEFAULTS,
    MODES,
    MONITOR_LIMITS,
    SCOPE_FIELDS,
    PairedSearchTrial,
    SearchProfile,
    recent_galleries,
)
from image_monitor.gallery_storage import GalleryStorageAlert
from image_monitor.list_links import SEARCH_TYPES
from image_monitor.paths import SEOUL
from image_monitor.shared_save_history import SharedSaveHistory

FORM = """<!doctype html><html lang="ko"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline';
 script-src 'unsafe-inline'; form-action 'none'; base-uri 'none'">
<title>Image Monitor · 검색 설정</title>
<style>
* {box-sizing:border-box} body {background:#f5f6f8;color:#202a37;margin:0;
font:16px/1.5 'Malgun Gothic',system-ui,sans-serif} main {max-width:640px;margin:5vh auto;
background:white;padding:28px 36px;border:1px solid #d6dce3;border-radius:12px}
h1 {font-size:26px;margin:0 0 6px} p {margin:0 0 20px} label {display:block;font-weight:600}
input,select,button {font:inherit;padding:8px 10px}
input:not([type=checkbox]),select {width:100%;margin:4px 0 12px;
border:1px solid #8994a2;border-radius:4px;background:white;color:inherit}
.row {display:grid;grid-template-columns:1fr 1.7fr;gap:12px} [hidden]{display:none}
button {background:#204c8d;color:white;border:0;border-radius:5px;cursor:pointer}
#selection {display:block;overflow-wrap:anywhere;margin:6px 0 16px}
#error {color:#9a2730} #error:empty {display:none}
@media(max-width:560px){main{margin:0;padding:20px}.row{display:block}}
</style><main><h1>검색 설정</h1>
<p>연속 감시는 검색 첫 쪽을 확인하고 한 주기에 최대 세 글의 본문 이미지를 수집합니다.</p>
<form><label>브라우저<select name="browser"></select></label>
<label id="saved-row" hidden>저장된 검색 조건<select id="saved-search">
<option value="">검색 조건 선택</option></select></label>
<div id="pair-row" hidden><label>두 번째 저장 검색<select id="second-search">
<option value="">검색 조건 선택</option></select></label>
<span id="pair-actions" hidden><button value="pair">두 검색 첫 페이지 시험</button>
<label><input type="checkbox" id="prefer-shared"> 수집 시 공통 대기 글 우선</label>
<button value="collect_pair">두 검색에서 다음 글 1건씩 수집</button>
<button value="shared_history">공통 저장 파일 확인</button>
<button value="recent_history">최근 공통 글 5건 확인</button></span></div>
<div id="gallery-storage" hidden><button value="gallery_history">갤러리 저장 기록 검색</button>
<button value="export_queue_issues">재시도·열람 불가 글 내보내기</button>
<button value="gallery_storage">갤러리 저장 용량 확인</button>
<label>조회 시 용량 알림 기준 (MiB, 0은 해제)
<input id="storage-alert" inputmode="numeric" maxlength="13" value="0"></label>
<button value="set_storage_alert">용량 알림 기준 저장 및 확인</button></div>
<button value="export_all_queue_issues" formnovalidate>
전체 검색의 재시도·열람 불가 글 내보내기</button>
<button value="all_gallery_history" formnovalidate>전체 갤러리 저장 기록 검색</button>
<button value="storage_overview" formnovalidate>전체 갤러리 용량 현황</button>
<label id="recent-row" hidden>최근 사용한 갤러리<select id="recent">
<option value="">목록에서 선택</option></select></label>
<div class="row"><label>갤러리 종류<select name="kind"><option value="normal">일반 갤러리</option>
<option value="minor">마이너 갤러리</option>
<option value="mini">미니 갤러리</option></select></label>
<label>갤러리 ID 또는 목록 주소<input name="gallery" required maxlength="4096"></label></div>
<div class="row"><label>검색 범위<select name="search"></select></label>
<label>키워드<input name="keyword" required maxlength="200"></label></div>
<label>조사 방식<select name="mode"></select></label>
<div class="row"><label id="from">시작일 (한국 시간)<input type="date" name="start"></label>
<label id="until">종료일 (포함)<input type="date" name="end"></label></div>
<label for="selection">시작 전 확인</label><output id="selection"></output>
<p id="error" role="alert"></p><button value="1">첫 페이지 시험</button>
<button value="2">두 주기 시험</button>
<button value="check_saved_name">최근 저장 파일명 대조</button>
<button value="compare_name">우클릭 저장명 비교</button>
<button value="save_recorded">확인한 이름으로 한 장 저장</button>
<button value="collect_post">다음 글 이미지 수집</button>
<button value="collect_batch">대기 글 최대 3건 수집</button>
<button id="period-scan" value="scan_period" hidden>지정 기간 목록 이어서 수집</button>
<button id="date-position" value="scan_date_position" hidden>
종료일 빠른 이동으로 한 쪽 수집</button>
<button id="date-resume" value="resume_date_position" hidden>종료일 위치부터 이어서 수집</button>
<button value="recover_gap">미확인 구간 재확인</button>
<button value="recover_names">보류 이미지 저장명 복구</button>
<button value="recover_names_batch">최대 3개 글의 저장명 복구</button>
<div style="margin-top:16px"><label>감시 종료<select id="monitor-end">
<option value="monitor">직접 중지</option>
<option value="monitor_twice">두 회차 후 자동 종료</option>
<option value="monitor_ten">10회차 후 자동 종료</option>
<option value="monitor_until_save">새 글 이미지를 저장한 회차 후 종료 (최대 10회)</option>
</select></label>
<label><input type="checkbox" id="session-only"> 이번 실행 후 작성된 글만 수집</label>
<button value="monitor">연속 감시 시작</button>
<button id="beta" value="beta_monitor">실사이트 운용 점검 (5회 + 재시작 + 5회)</button>
<button id="beta-load" value="beta_load">
실사이트 부하 점검 (대기 1,001건 준비 · 저장 사이 65초 대기)</button></div>
<div style="margin-top:16px"><label>대기 글 수집 범위<select id="backlog-scope">
<option value="collect_backlog">전체 대기 글</option>
<option value="collect_gap_backlog">최근 연결한 구간</option>
<option value="collect_gap_retries">최근 연결한 구간의 재시도 글</option></select></label>
<button value="collect_backlog">저장된 대기 글만 최대 10건 수집</button></div></form></main>
<script>
const form=document.querySelector('form'), f=form.elements;
function dates(){for(const [key,id,show] of [['start','from',f.mode.value!=='new'],
 ['end','until',f.mode.value==='period']]){
 document.getElementById(id).hidden=!show; f[key].disabled=!show;f[key].required=show;
}f.end.min=f.start.value;
 for(const id of ['period-scan','date-position','date-resume']){
  document.getElementById(id).hidden=f.mode.value!=='period';
 }}
f.mode.onchange=dates;f.start.onchange=dates;
const recent=document.querySelector('#recent');
const savedSearch=document.querySelector('#saved-search');
const secondSearch=document.querySelector('#second-search');
function pairAvailability(){
 document.querySelector('#gallery-storage').hidden=!savedSearch.value;
 const enabled=Boolean(savedSearch.value)&&savedSearch.options.length>2;
 document.querySelector('#pair-row').hidden=!enabled;
 if(!enabled || secondSearch.value===savedSearch.value)secondSearch.selectedIndex=0;
 document.querySelector('#pair-actions').hidden=!enabled || !secondSearch.value;
}
savedSearch.onchange=()=>{
 secondSearch.selectedIndex=0;
 for(const option of secondSearch.options){
  option.disabled=Boolean(option.value)&&option.value===savedSearch.value;
 }
 const fields=savedSearch.selectedOptions[0].scopeFields;
 if(!fields)return;
 document.querySelector('#storage-alert').value=savedSearch.selectedOptions[0].alertMib;
 for(const [name,value] of Object.entries(fields)) f[name].value=value;
 recent.selectedIndex=0;
 dates();
};
form.addEventListener('input',event=>{
 if(event.target.name && event.target.name!=='browser')savedSearch.selectedIndex=0;
});
recent.onchange=()=>{
 const option=recent.selectedOptions[0];
 if(option.value){savedSearch.selectedIndex=0;f.kind.value=option.dataset.kind;f.gallery.value=option.value;}
};
f.kind.addEventListener('change',()=>recent.selectedIndex=0);
f.gallery.addEventListener('input',()=>recent.selectedIndex=0);
const monitorEnd=document.querySelector('#monitor-end');
const sessionOnly=document.querySelector('#session-only');
let previousSessionOnly=false;
monitorEnd.onchange=()=>{
 if(monitorEnd.value==='monitor_until_save'){
  previousSessionOnly=sessionOnly.checked;sessionOnly.checked=true;sessionOnly.disabled=true;
 }else if(sessionOnly.disabled){
  sessionOnly.disabled=false;sessionOnly.checked=previousSessionOnly;
 }
};
function betaAvailability(){
 document.querySelector('#beta').hidden=sessionOnly.checked||f.mode.value==='period';
 document.querySelector('#beta-load').hidden=document.querySelector('#beta').hidden;
}
form.addEventListener('change',betaAvailability);
function selectedFields(){
 const fields=Object.fromEntries(new FormData(form));
 fields.start ||= '';fields.end ||= '';
 return fields;
}
let revision=0;
async function previewSelection(){
 betaAvailability();pairAvailability();
 const current=++revision;
 const output=document.querySelector('#selection');
 const summary=await window.describeSelection(selectedFields(),sessionOnly.checked);
 if(current===revision) output.textContent=summary;
}
form.addEventListener('input',previewSelection);
form.addEventListener('change',previewSelection);
form.onsubmit=e=>{e.preventDefault();window.submission=selectedFields();
 window.submission.savedScope=savedSearch.value;
 window.submission.cycles=e.submitter?.value || '1';
 if(['pair','collect_pair','shared_history','recent_history'].includes(window.submission.cycles))
  window.submission.secondScope=secondSearch.value;
 if(window.submission.cycles==='set_storage_alert')
  window.submission.alertMib=document.querySelector('#storage-alert').value;
 if(window.submission.cycles==='collect_pair')
  window.submission.preferShared=document.querySelector('#prefer-shared').checked;
 if(window.submission.cycles==='monitor'){
  if(monitorEnd.value==='monitor_until_save')window.submission.cycles=monitorEnd.value;
  else window.submission.cycles=(sessionOnly.checked?'monitor_session':'monitor')+
    monitorEnd.value.slice('monitor'.length);
 }
 if(window.submission.cycles==='collect_backlog')
  window.submission.cycles=document.querySelector('#backlog-scope').value;
 for(const b of form.querySelectorAll('button'))b.disabled=true;};
</script></html>"""


def gallery_label(db, kind, gallery):
    row = db.execute(
        "SELECT name FROM gallery_names WHERE kind=? AND gallery=?", (kind, gallery)
    ).fetchone()
    category = {"normal": "일반", "minor": "마이너", "mini": "미니"}[kind]
    return f"{row[0]} ({category} · {gallery})" if row else f"{category} 갤러리 {gallery}"


def saved_search_options(db):
    options = []
    for scope, pending in db.execute(
        """SELECT p.scope, (SELECT COUNT(*) FROM search_candidates c
                            WHERE c.scope=p.scope AND c.unavailable=0)
           FROM search_profiles p ORDER BY p.started DESC, p.rowid DESC"""
    ):
        values = json.loads(scope)
        fields = dict(zip(SCOPE_FIELDS, values, strict=True))
        label = gallery_label(db, fields["kind"], fields["gallery"])
        period = MODES[fields["mode"]]
        if fields["start"]:
            period += f" {fields['start']}"
        if fields["end"]:
            period += f" ~ {fields['end']}"
        label += f" · {SEARCH_TYPES[fields['search']]} ‘{fields['keyword']}’ · {period}"
        options.append((f"{label} · 대기 {pending}건", scope, fields))
    return options


def selection_summary(fields, session_only, db, image_root):
    """Describe the same search and output directory that the submitted action will use."""
    if not fields.get("keyword", "").strip():
        return "키워드를 입력하세요."
    try:
        profile = SearchProfile.parse(fields)
    except ValueError as error:
        return str(error)
    if profile.mode == "new":
        row = db.execute(
            "SELECT started FROM search_profiles WHERE scope=?", (profile.identity(),)
        ).fetchone()
        if row:
            started = datetime.fromisoformat(row[0]).astimezone(SEOUL)
            period = f"기존 감시 {started:%Y-%m-%d %H:%M:%S}부터 재개 (한국 시간)"
        else:
            period = "지금부터 새 글만 (시작 시각 기준)"
    elif profile.mode == "period":
        period = f"{profile.start} ~ {profile.end} (종료일 포함, 한국 시간)"
    else:
        period = f"{profile.start}부터 계속 (한국 시간)"
        if not session_only:
            period += " · 연속 감시에서 새 글을 먼저 확인하고 과거 목록을 이어서 조사"
    if session_only:
        period += " · 연속 감시에서는 이번 실행 후 작성된 글만 수집"
    gallery = gallery_label(db, profile.kind, profile.gallery)
    return (
        f"{profile.browser.title()} · {gallery} · "
        f"{SEARCH_TYPES[profile.search]} ‘{profile.keyword}’ · {period} · "
        f"이미지 저장 위치 {image_root}"
    )


def choose_profile(driver, executables, settings, db, image_root):
    from playwright.sync_api import Error

    preferred = (
        settings["browser"] if settings["browser"] in executables else next(iter(executables))
    )
    browser = driver.chromium.launch(executable_path=str(executables[preferred]), headless=False)
    try:
        page = browser.new_page(viewport={"width": 880, "height": 720})
        page.expose_function(
            "describeSelection",
            lambda fields, only: selection_summary(fields, only, db, image_root),
        )
        page.set_content(FORM)
        searches = saved_search_options(db)
        by_scope = {scope: fields for _, scope, fields in searches}
        alerts = {
            (kind, gallery): mib
            for kind, gallery, mib in db.execute(
                "SELECT kind,gallery,mib FROM gallery_storage_alerts"
            )
        }
        page.evaluate(
            """({fields,choices,galleries,searches})=>{
          for(const [key,items] of Object.entries(choices))
            for(const [value,label] of Object.entries(items))
              form.elements[key].add(new Option(label,value));
          for(const [key,value] of Object.entries(fields)) form.elements[key].value=value;
          for(const [kind,id,label] of galleries){
            const option=new Option(label,id);
            option.dataset.kind=kind;
            recent.add(option);
          }
          document.querySelector('#recent-row').hidden=!galleries.length;
          for(const [label,scope,scopeFields,alertMib] of searches){
            const option=new Option(label,scope);
            option.scopeFields=scopeFields;option.alertMib=alertMib;
            savedSearch.add(option);
            secondSearch.add(new Option(label,scope));
          }
          document.querySelector('#saved-row').hidden=!searches.length;
          dates();
          return previewSelection();
        }""",
            {
                "searches": [
                    (label, scope, fields, alerts.get((fields["kind"], fields["gallery"]), 0))
                    for label, scope, fields in searches
                ],
                "galleries": [
                    (kind, gid, gallery_label(db, kind, gid)) for kind, gid in recent_galleries(db)
                ],
                "fields": settings | {"browser": preferred},
                "choices": {
                    "browser": {name: name.title() for name in executables},
                    "search": SEARCH_TYPES,
                    "mode": MODES,
                },
            },
        )
        while True:
            try:
                page.wait_for_selector("form button:disabled", state="attached", timeout=0)
                fields = page.evaluate("window.submission")
            except Error:
                if page.is_closed() or not browser.is_connected():
                    return None
                raise
            try:
                cycles = fields.pop("cycles")
                saved_scope = fields.pop("savedScope")
                second_scope = fields.pop("secondScope", "")
                prefer_shared = fields.pop("preferShared", False)
                alert_text = fields.pop("alertMib", None)
                if cycles in {"storage_overview", "export_all_queue_issues", "all_gallery_history"}:
                    profile = SearchProfile.parse(DEFAULTS | {"browser": fields["browser"]})
                    return profile, datetime.now(UTC), cycles, False
                profile = SearchProfile.parse(fields)
                restored = profile.identity() == saved_scope and saved_scope in by_scope
                if (
                    cycles
                    in {
                        "gallery_storage",
                        "set_storage_alert",
                        "gallery_history",
                        "export_queue_issues",
                    }
                    and not restored
                ):
                    raise ValueError("저장된 검색 조건을 선택하세요.")
                if cycles == "set_storage_alert":
                    return profile, datetime.now(UTC), GalleryStorageAlert.parse(alert_text), True
                if cycles in {"pair", "collect_pair", "shared_history", "recent_history"}:
                    if not restored or second_scope == saved_scope or second_scope not in by_scope:
                        raise ValueError("서로 다른 저장 검색 두 개를 선택하세요.")
                    second = SearchProfile.parse(
                        by_scope[second_scope] | {"browser": profile.browser}
                    )
                    if cycles in {"shared_history", "recent_history"}:
                        history = SharedSaveHistory(second, recent=cycles == "recent_history")
                        return profile, datetime.now(UTC), history, True
                    return (
                        profile,
                        datetime.now(UTC),
                        PairedSearchTrial(
                            second, collect=cycles == "collect_pair", prefer_shared=prefer_shared
                        ),
                        True,
                    )
                if (
                    cycles in {"scan_period", "scan_date_position", "resume_date_position"}
                    and fields.get("mode") != "period"
                ):
                    raise ValueError("지정 기간을 선택하세요.")
                if cycles in {"beta_monitor", "beta_load"} and fields.get("mode") == "period":
                    raise ValueError("연속 감시할 조사 방식을 선택하세요.")
                if cycles in ("1", "2"):
                    cycles = int(cycles)
                elif cycles not in {
                    "gallery_history",
                    "export_queue_issues",
                    "gallery_storage",
                    "beta_monitor",
                    "beta_load",
                    "scan_period",
                    "scan_date_position",
                    "resume_date_position",
                    "recover_names",
                    "recover_names_batch",
                    "compare_name",
                    "check_saved_name",
                    "save_recorded",
                    "collect_post",
                    "collect_batch",
                    "recover_gap",
                    "collect_backlog",
                    "collect_gap_backlog",
                    "collect_gap_retries",
                    *MONITOR_LIMITS,
                }:
                    raise ValueError("시험 횟수를 선택하세요.")
                return profile, datetime.now(UTC), cycles, restored
            except ValueError as error:
                page.evaluate(
                    """message=>{window.submission=null;
                  document.querySelector('#error').textContent=message;
                  for(const b of form.querySelectorAll('button'))b.disabled=false;}""",
                    str(error),
                )
    finally:
        if browser.is_connected():
            browser.close()


def show_storage_overview(driver, executable, labels, report):
    from html import escape

    from playwright.sync_api import Error

    states = {
        "reached": "기준 도달",
        "below": "기준 미만",
        "incomplete": "판정 보류",
        "off": "꺼짐",
    }
    rows = []
    for label, usage in zip(labels, report["galleries"], strict=True):
        threshold = f"{usage['alert_mib']:,} MiB" if usage["alert_mib"] else "—"
        rows.append(
            f"<tr><th scope='row'>{escape(label)}</th><td>{usage['existing_files']:,}</td>"
            f"<td>{usage['existing_bytes']:,}</td><td>{threshold}</td>"
            f"<td>{states[usage['alert_state']]}</td><td>{usage['missing_paths']:,}</td>"
            f"<td>{usage['unreadable_paths']:,}</td></tr>"
        )
    if not rows:
        rows.append("<tr><td colspan='7'>저장된 검색이 없습니다.</td></tr>")
    browser = driver.chromium.launch(executable_path=str(executable), headless=False)
    try:
        page = browser.new_page(viewport={"width": 960, "height": 640})
        page.set_content(
            """<!doctype html><html lang="ko"><meta charset="utf-8">
            <meta http-equiv="Content-Security-Policy" content="default-src 'none';
            style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
            <title>갤러리별 저장 용량</title><style>
            body{font:16px/1.5 'Malgun Gothic',system-ui,sans-serif;margin:2rem;color:#202a37}
            table{width:100%;border-collapse:collapse} th,td{padding:.55rem;text-align:right;
            border-bottom:1px solid #bbb} th:first-child{text-align:left;overflow-wrap:anywhere}
            button{font:inherit;margin-top:1rem;padding:.45rem 1rem}</style>
            <h1>갤러리별 저장 용량</h1><table><thead><tr><th>갤러리</th><th>파일 수</th>
            <th>사용량 (바이트)</th><th>알림 기준</th><th>상태</th><th>누락</th><th>확인 불가</th>
            </tr></thead><tbody>"""
            + "".join(rows)
            + "</tbody></table><button>결과 저장 및 종료</button></html>"
        )
        page.evaluate(
            "() => {document.querySelector('button').onclick = e => {e.target.disabled=true}}"
        )
        try:
            page.wait_for_selector("button:disabled", state="attached", timeout=0)
        except Error:
            if not page.is_closed() and browser.is_connected():
                raise
    finally:
        browser.close()
