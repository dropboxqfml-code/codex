"""Check read-only image inspection in Chrome with real layout, loading and decode."""

from types import SimpleNamespace

import pytest
from test_dcinside import HEADER, NOW, URL
from test_dcinside import page as page
from test_search_list import browser as browser

from image_monitor import dcinside

ORIGIN = "https://fixture.invalid/"


def inspect(page, **options):
    return dcinside.inspect_post(page, expected_url=URL, observed_at=NOW, **options)


def record_scrolls(monkeypatch):
    from playwright.sync_api import ElementHandle

    scroll = ElementHandle.scroll_into_view_if_needed
    calls = []

    def record(handle, **options):
        calls.append(handle.get_attribute("src"))
        return scroll(handle, **options)

    monkeypatch.setattr(ElementHandle, "scroll_into_view_if_needed", record)
    return calls


def test_ten_loaded_images_decode_without_waiting_for_layout_stability(page, monkeypatch):
    urls = [f"{ORIGIN}{n}.png" for n in range(10)]
    pictures = "".join(f'<img src="{url}">' for url in urls)
    current = page(
        "<!doctype html>"
        + HEADER
        + "<style>@keyframes shift{from{left:0}to{left:5px}}"
        + ".write_div img{position:relative;width:120px;height:90px;"
        + "animation:shift .3s linear infinite alternate}</style>"
        + f'<div class="write_div">{pictures}</div>'
    )
    current.evaluate("""async () => {
        await Promise.all([...document.images].map(i=>i.decode()));
        window.decoded=[];
        for(const img of document.images){
            const decode=img.decode.bind(img);
            img.decode=async()=>{await decode();window.decoded.push(img.currentSrc);};
        }
    }""")
    scrolls = record_scrolls(monkeypatch)
    result = inspect(current, timeout_ms=5000)
    assert result["pending_images"] == []
    assert [img["display_url"] for img in result["images"]] == urls
    assert [img["body_order"] for img in result["images"]] == list(range(1, 11))
    assert all((i["natural_width"], i["natural_height"]) == (4, 3) for i in result["images"])
    assert current.evaluate("window.decoded") == urls
    assert scrolls == []


@pytest.mark.parametrize("layout", ["below_fold", "clipped", "covered", "lazy"])
def test_images_that_need_position_or_loading_use_scroll(page, monkeypatch, layout):
    source = ORIGIN + "start.png"
    actual = ORIGIN + "actual.png"
    fragment = f'<img id="target" width="80" height="50" src="{source}">'
    if layout == "below_fold":
        fragment = '<div style="height:2000px"></div>' + fragment
    elif layout == "clipped":
        fragment = f'<div style="width:40px;overflow:auto">{fragment}</div>'
    elif layout == "covered":
        fragment += '<div style="position:fixed;inset:0;background:black"></div>'
    elif layout == "lazy":
        fragment = (
            '<div style="height:2000px"></div>'
            + fragment.replace("<img ", f'<img data-original="{actual}" ')
            + "<script>window.addEventListener('scroll',()=>{const i=document.querySelector("
            + "'#target');i.src=i.dataset.original;},{once:true})</script>"
        )
    current = page("<!doctype html>" + HEADER + f'<div class="write_div">{fragment}</div>')
    current.evaluate("document.querySelector('#target').decode()")
    scrolls = record_scrolls(monkeypatch)
    result = inspect(current, timeout_ms=5000)
    assert scrolls == [source]
    assert result["pending_images"] == []
    assert [i["display_url"] for i in result["images"]] == [actual if layout == "lazy" else source]


@pytest.mark.parametrize("change", ["reject", "source", "lazy_target"])
def test_decode_evidence_still_has_to_match_the_visible_image(page, change):
    current = page(
        "<!doctype html>" + HEADER + f'<div class="write_div"><img src="{ORIGIN}first.png"></div>'
    )
    current.evaluate(
        """async change=>{
        const img=document.images[0], decode=img.decode.bind(img);
        await decode();
        img.decode=async()=>{
            await decode();
            if(change==='reject')throw new Error();
            if(change==='source'){
                img.src='https://fixture.invalid/next.png';
                await decode();
            } else img.dataset.original='https://fixture.invalid/next.png';
        };
    }""",
        change,
    )
    result = inspect(current)
    assert result["images"] == []
    assert [i["reason"] for i in result["pending_images"]] == ["image_decode_failed"]


@pytest.mark.parametrize("exhaust_at", ["guard", "scroll"])
def test_spent_post_budget_stops_before_the_next_browser_operation(page, monkeypatch, exhaust_at):
    from playwright.sync_api import ElementHandle

    current = page(
        "<!doctype html>"
        + HEADER
        + f'<div class="write_div"><img src="{ORIGIN}one.png">'
        + f'<img src="{ORIGIN}two.png"></div>'
    )
    clock = 0
    calls = []
    monkeypatch.setattr(dcinside, "time", SimpleNamespace(monotonic=lambda: clock))
    scroll = ElementHandle.scroll_into_view_if_needed

    def guard():
        nonlocal clock
        calls.append("guard")
        if exhaust_at == "guard":
            clock += 6

    def slow_scroll(image, **options):
        nonlocal clock
        calls.append("scroll")
        scroll(image, **options)
        clock += 6

    monkeypatch.setattr(ElementHandle, "scroll_into_view_if_needed", slow_scroll)
    current.evaluate("""async ()=>{
        await Promise.all([...document.images].map(i=>i.decode()));
        window.decodeCalls=0;
        for(const img of document.images)img.decode=async()=>{window.decodeCalls++};
    }""")
    result = inspect(current, before_interaction=guard, timeout_ms=5000)
    assert calls == (["guard"] if exhaust_at == "guard" else ["guard", "scroll"])
    assert current.evaluate("window.decodeCalls") == 0
    assert [i["reason"] for i in result["pending_images"]] == ["inspection_budget_exhausted"] * 2
