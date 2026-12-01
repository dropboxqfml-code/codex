"""Date searches in minor and mini galleries with survey/ad labels in the subject cell."""

import json
from contextlib import closing

import pytest
from test_configured_search import Clock
from test_period_empty import gallery, next_search
from test_period_recheck import previous
from test_search_backlog import Panel
from test_search_list import open_test_browser

from image_monitor.configured_search import DEFAULTS, SearchProfile, open_profiles
from image_monitor.period_scan import scan_period


def special(label, icon, href, *, attributes=""):
    return (
        '<tr class="ub-content empty_list"><td class="gall_num">-</td>'
        f'<td class="gall_subject"><b>{label}</b></td>'
        f'<td class="gall_tit"><a href="{href}" {attributes}>'
        f'<em class="icon_img {icon}"></em><b>{label}</b></a></td>'
        '<td class="gall_writer">운영자</td><td class="gall_date">26/11/30</td></tr>'
    )


SURVEY = special("설문", "icon_n_survey", "javascript:;")
AD = special("AD", "icon_ad", "https://ads.example/offer", attributes='target="_blank"')
TEMPLATE_AD = special("AD", "icon_ad", "#", attributes="data-dcads-link")
POST = "/mini/board/view/?id=fixture&no=81"


@pytest.mark.parametrize(
    ("kind", "case", "rows"),
    [
        ("minor", "survey", SURVEY),
        ("mini", "survey_and_ad", SURVEY + AD),
        ("mini", "ad_template", TEMPLATE_AD),
        ("normal", "unverified_layout", SURVEY),
        (
            "minor",
            "hidden_subject",
            SURVEY.replace('class="gall_subject"', 'class="gall_subject" hidden'),
        ),
        (
            "mini",
            "duplicate_subject",
            SURVEY.replace("</b></td>", "</b></td><td class=gall_subject>설문</td>", 1),
        ),
        ("minor", "wrong_icon", SURVEY.replace("icon_n_survey", "icon_pic")),
        ("mini", "numeric_row", SURVEY.replace(">-</td>", ">81</td>")),
        ("mini", "survey_post", SURVEY.replace("javascript:;", POST)),
        ("mini", "ad_post", AD.replace("https://ads.example/offer", POST)),
        ("mini", "extra_link", AD.replace("</tr>", f'<td><a href="{POST}">글</a></td></tr>')),
        ("mini", "unmarked_fragment", TEMPLATE_AD.replace("data-dcads-link", "")),
    ],
    ids=lambda x: None if "<" not in x else "rows",
)
def test_period_subject_rows(tmp_path, kind, case, rows):
    profile = SearchProfile.parse(
        DEFAULTS
        | {
            "kind": kind,
            "gallery": "fixture",
            "mode": "period",
            "start": "2026-11-27",
            "end": "2026-11-28",
        }
    )
    first = profile.url()
    middle, last = (first + "&search_pos=" + pos for pos in ("-10001", "-1"))
    pages = {
        first: gallery(rows, next_search(middle)),
        middle: gallery(rows, previous(first) + next_search(last)),
        last: gallery(rows, previous(middle)),
    }
    visits = []

    def serve(route):
        url = route.request.url
        visits.append(url)
        route.fulfill(content_type="text/html; charset=utf-8", body=pages[url])

    clock = Clock()
    with closing(open_profiles(tmp_path / "db")) as db, open_test_browser() as browser:
        ctx = browser.new_context()
        ctx.route("**/*", serve)
        result = scan_period(
            db, profile, ctx.new_page(), tmp_path, clock.now(), Panel(clock), now=clock.now
        )
    assert result["new_candidates"] == result["detail_pages"] == result["pending_candidates"] == 0
    if case in {"survey", "survey_and_ad", "ad_template"}:
        assert visits == [first, middle, last]
        assert result["empty_pages"] == 3 and result["status"] == "period_unconfirmed"
        assert result["history_recheck_kst"]
    else:
        assert visits == [first] and result["status"] == "list_requires_review"
        assert "history_recheck_kst" not in result
    print(
        json.dumps(
            {"kind": kind, "case": case, "list_pages": len(visits), "status": result["status"]}
        )
    )
