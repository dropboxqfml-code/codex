"""Compare actual Chrome Save As files with the configured collector on loopback fixtures."""

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import quote

from PIL import Image, ImageDraw

from image_monitor import PUBLIC_VERSION
from image_monitor.configured_search import DEFAULTS, SearchProfile
from image_monitor.name_trial import isolated_browser
from image_monitor.recorded_save import MAX_BYTES, collect_images, displayed_responses, image_folder
from image_monitor.validation import verify_image

SAMPLES = (
    ("/body/landscape.png", "산 그림.png", "PNG", "image/png"),
    ("/body/moon.jpg", "Evening Moon.jpg", "JPEG", "image/jpeg"),
)

PAGE = """<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Chrome 저장 파일 비교</title>
<style>
*{box-sizing:border-box}body{font:16px/1.6 "Malgun Gothic",sans-serif;color:#162c38;
max-width:800px;margin:5vh auto;padding:0 20px}h1{font-size:1.6rem}section{display:flex;
flex-wrap:wrap;gap:24px;margin:24px 0}article{flex:1 1 245px}img{width:100%;display:block;
margin-bottom:10px}label,input{display:block}button{padding:8px 18px;font:inherit}
</style><h1>Chrome 저장 파일 비교</h1>
<p>두 그림을 각각 우클릭해 <b>이미지를 다른 이름으로 저장</b>을 선택하세요.
두 파일 모두 새 빈 폴더에 저장하고, Chrome이 제안한 파일 이름은 그대로 두세요.</p>
<p>아래에서 방금 저장한 파일을 각각 고른 뒤 비교를 누르세요. 파일은 이 PC에서 읽습니다.</p>
<form><section class="write_div">
<article><img src="/body/landscape.png" alt="초록 산 그림"><label>산 그림 저장본
<input type="file" required></label></article>
<article><img src="/body/moon.jpg" alt="밤하늘의 달 그림"><label>달 그림 저장본
<input type="file" required></label></article>
</section><button disabled>두 파일 비교</button><p role="status"></p></form>
<script>
const form=document.querySelector('form'), inputs=[...form.querySelectorAll('input')];
const button=form.querySelector('button'), statusText=form.querySelector('[role=status]');
form.onchange=()=>{
 const oversized=inputs.some(i=>i.files[0] && i.files[0].size>32*1024*1024);
 statusText.textContent=oversized?'시험용 그림 파일을 다시 선택하세요.':'';
 button.disabled=oversized || inputs.some(i=>!i.files.length);
};
form.onsubmit=e=>{
 e.preventDefault();
 if(button.disabled)return;
 button.disabled=true;
 inputs.forEach(i=>i.disabled=true);
 statusText.textContent='비교 중입니다. 완료하면 결과 TXT가 열립니다.';
 window.compareRequested=true;
};
</script></html>"""


@contextmanager
def fixture_server():
    assets = {"/": ("text/html; charset=utf-8", PAGE.encode(), None)}
    for url, name, fmt, mime in SAMPLES:
        canvas = Image.new("RGB", (320, 180), "#cee7dc" if fmt == "PNG" else "#17354e")
        draw = ImageDraw.Draw(canvas)
        if fmt == "PNG":
            draw.polygon([(0, 180), (110, 34), (210, 180)], fill="#39745d")
            draw.polygon([(120, 180), (248, 63), (320, 142), (320, 180)], fill="#558c65")
        else:
            draw.ellipse((195, 28, 259, 92), fill="#f4deb3")
            draw.polygon([(0, 180), (0, 140), (142, 103), (320, 170), (320, 180)], fill="#456375")
        stream = BytesIO()
        canvas.save(stream, format=fmt)
        assets[url] = (mime, stream.getvalue(), name)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in assets:
                self.send_error(404)
                return
            mime, data, name = assets[self.path]
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            if name:
                self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + quote(name))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def save_background(page, origin, root):
    profile = SearchProfile.parse(DEFAULTS | {"gallery": "fixture", "browser": "chrome"})
    with displayed_responses(page) as read:
        page.goto(origin, wait_until="load")
        inventory = page.locator(".write_div img").evaluate_all("""async images=>{
            await Promise.all(images.map(img=>img.decode()));
            return images.map((img,i)=>({body_order:i+1,stable_key:img.currentSrc,
                display_url:img.currentSrc,natural_width:img.naturalWidth,
                natural_height:img.naturalHeight}));
        }""")
        result = {"saved_files": 0}
        outcomes = collect_images(profile, "1", inventory, read, root, result)
    if result["saved_files"] != len(SAMPLES) or set(outcomes.values()) != {"body_saved"}:
        raise ValueError(f"Background collection did not finish: {result['image_save_counts']}")
    files = []
    for item in inventory:
        folder = root / "saved-images" / image_folder(profile, "1", item["body_order"])
        (saved,) = folder.iterdir()
        files.append((saved.name, verify_image(saved, writer_finished=True, max_bytes=MAX_BYTES)))
    return files


def compare_selected(page, background):
    selected = page.locator('input[type="file"]').evaluate_all("""async inputs=>
        Promise.all(inputs.map(async input=>{
            const f=input.files[0];
            const hash=await crypto.subtle.digest('SHA-256',await f.arrayBuffer());
            return {name:f.name,sha256:Array.from(new Uint8Array(hash),
                byte=>byte.toString(16).padStart(2,'0')).join('')};
        }))""")
    results = []
    for (name, saved), native in zip(background, selected, strict=True):
        results.append(
            {
                "format": saved.detected_format,
                "background_name": name,
                "native_name": native["name"],
                "background_sha256": saved.sha256,
                "native_sha256": native["sha256"],
                "filename_match": name == native["name"],
                "sha256_match": saved.sha256 == native["sha256"],
            }
        )
    return results


def main():
    from playwright.sync_api import sync_playwright

    report = {"version": PUBLIC_VERSION, "browser": "chrome", "fixture": "loopback"}
    stage = "launch"
    try:
        with (
            TemporaryDirectory() as directory,
            sync_playwright() as driver,
            fixture_server() as origin,
        ):
            root = Path(directory)
            with isolated_browser(driver, root, "chrome") as (page, _):
                report["browser_version"] = page.context.browser.version
                stage = "background_save"
                background = save_background(page, origin, root)
                stage = "select_two_native_files"
                page.wait_for_function("window.compareRequested === true", timeout=600_000)
                stage = "compare"
                rows = compare_selected(page, background)
                report["comparisons"] = rows
                report["status"] = (
                    "match"
                    if all(r["filename_match"] and r["sha256_match"] for r in rows)
                    else "different"
                )
    except Exception as error:
        report.update(status="incomplete", stage=stage, error_type=type(error).__name__)
        if stage == "background_save" and isinstance(error, ValueError):
            report["detail"] = str(error)
    print(json.dumps(report, ensure_ascii=False))
    # A measured difference is a completed comparison.
    return int(report["status"] == "incomplete")


if __name__ == "__main__":
    raise SystemExit(main())
