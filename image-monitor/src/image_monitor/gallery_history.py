"""Browse a snapshot of a gallery's recorded save paths in a local window."""

import json

from image_monitor import PUBLIC_VERSION
from image_monitor.gallery_storage import record_scopes


def gallery_history_rows(db, profile):
    scopes = record_scopes(db).get((profile.kind, profile.gallery), [])
    return db.execute(
        """SELECT post,body_order,relative_path,COUNT(DISTINCT scope)
           FROM saved_response_files WHERE scope IN (SELECT value FROM json_each(?))
           GROUP BY post,body_order,relative_path ORDER BY MAX(rowid) DESC""",
        (json.dumps(scopes),),
    ).fetchall()


_VIEW = """<!doctype html><html lang="ko"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline';
script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>갤러리 저장 기록 검색</title><style>
body{font:16px/1.5 'Malgun Gothic',system-ui,sans-serif;color:#202a37;margin:2rem}
label,button{display:inline-block;margin:.25rem} input,select,button{font:inherit;padding:.4rem}
table{border-collapse:collapse;width:100%} td,th{padding:.5rem;text-align:left;
border-bottom:1px solid #bbb;overflow-wrap:anywhere} output{display:block;margin:1rem 0}
</style><h1>갤러리 저장 기록 검색</h1><p id="gallery"></p>
<label>검색 기준 <select id="field"><option value="filename">파일명 포함</option>
<option value="post">글번호 일치</option></select></label>
<label>검색어 <input id="term" type="search"></label><output id="status"></output>
<table><thead><tr><th>글번호</th><th>본문 순번</th><th>저장 파일 (순번 폴더 기준)</th>
<th>기록한 검색 수</th></tr></thead><tbody></tbody></table>
<button id="prev">이전</button><button id="next">다음</button>
<button id="done">결과 저장 및 종료</button></html>"""

_INIT = """([label,rows])=>{
document.querySelector('#gallery').textContent=label;
const term=document.querySelector('#term'), field=document.querySelector('#field');
const prev=document.querySelector('#prev'), next=document.querySelector('#next');
const body=document.querySelector('tbody'), size=50;
const fold=s=>s.normalize('NFC').toLowerCase();
let matches=rows, offset=0, mode='all';
function render(){
  const visible=matches.slice(offset,offset+size);
  body.replaceChildren();
  for(const row of visible){
    const tr=body.insertRow();
    for(const value of row)tr.insertCell().textContent=value;
  }
  prev.disabled=offset===0;next.disabled=offset+size>=matches.length;
  document.querySelector('#status').textContent=matches.length
    ? '저장 경로 '+matches.length+'개 중 '+(offset+1)+'–'+(offset+visible.length)+'번째'
    : '일치하는 저장 경로가 없습니다.';
  window.historyCounts={filter_mode:mode, matching_paths:matches.length,
    displayed_paths:visible.length, page_number:matches.length ? 1+offset/size : 0};
}
function search(){
  const q=term.value.trim();
  mode=q ? field.value : 'all';
  const needle=fold(q);
  matches=!q ? rows : rows.filter(([post,,path])=>mode==='post' ? post===q :
    fold(path.slice(path.lastIndexOf('/')+1)).includes(needle));
  offset=0;render();
}
term.oninput=field.onchange=search;
prev.onclick=()=>{offset-=size;render()};next.onclick=()=>{offset+=size;render()};
document.querySelector('#done').onclick=e=>{
  window.finishedCounts={...window.historyCounts};e.target.disabled=true;
};
render();
}"""


def show_gallery_history(driver, executable, label, rows):
    from playwright.sync_api import Error

    browser = driver.chromium.launch(executable_path=str(executable), headless=False)
    try:
        page = browser.new_page(viewport={"width": 960, "height": 680})
        page.set_content(_VIEW)
        page.evaluate(_INIT, [label, rows])
        try:
            page.wait_for_selector("#done:disabled", state="attached", timeout=0)
            counts = page.evaluate("window.finishedCounts")
        except Error:
            if page.is_closed() or not browser.is_connected():
                return {"version": PUBLIC_VERSION, "status": "cancelled"}
            raise
        return {
            "version": PUBLIC_VERSION,
            "mode": "gallery_save_history",
            "status": "gallery_history_checked",
            "recorded_paths": len(rows),
            **counts,
            "list_pages": 0,
            "detail_pages": 0,
            "saved_files": 0,
        }
    finally:
        browser.close()
