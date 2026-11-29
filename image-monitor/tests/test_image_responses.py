from types import SimpleNamespace

import pytest

from image_monitor.image_responses import disposition_name, name_evidence, observe_image_responses


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("inline", None),
        ('inline; filename="disk; name.jpg"', "disk; name.jpg"),
        ("inline; filename=other.png; filename*=UTF-8''%EA%B7%B8%EB%A6%BC.png", "그림.png"),
        ('inline; filename="../other.png"', None),
        ('inline; filename="CON.png"', None),
        ('inline; filename="a.png"; filename="b.png"', None),
        ("inline; filename*=UTF-8''%ff.png", None),
    ],
)
def test_disposition_name(header, expected):
    assert disposition_name(header) == expected


def test_response_hints_require_matching_display_url_frame_and_consistent_name():
    listeners = {}
    page = SimpleNamespace(
        main_frame=object(),
        on=listeners.__setitem__,
        remove_listener=lambda event, cb: listeners.pop(event),
    )
    url = "https://images.example/view?image=1"
    response = SimpleNamespace(
        url=url,
        status=200,
        frame=page.main_frame,
        request=SimpleNamespace(resource_type="image", url=url, redirected_from=None),
        headers={"content-type": "image/png"},
    )
    image = {"display_url": url + "#image"}
    with observe_image_responses(page) as seen:
        emit = listeners["response"]
        emit(SimpleNamespace(**(vars(response) | {"frame": object()})))
        assert name_evidence(image, seen) == ("response_not_seen", None)
        emit(response)
        assert name_evidence(image, seen) == ("no_usable_name", None)
        response.headers["content-disposition"] = "inline; filename=test.png"
        emit(response)
        assert name_evidence(image, seen) == ("ambiguous", None)
    assert not listeners


def test_redirect_terminal_image_response_belongs_to_initial_display_url():
    listeners = {}
    frame = object()
    page = SimpleNamespace(
        main_frame=frame,
        on=listeners.__setitem__,
        remove_listener=lambda event, callback: listeners.pop(event),
    )
    first = SimpleNamespace(
        resource_type="image", url="https://img.test/show", redirected_from=None
    )
    last = SimpleNamespace(
        resource_type="image", url="https://img.test/display.png", redirected_from=first
    )
    with observe_image_responses(page) as seen:
        for req, status, headers in [(first, 302, {}), (last, 200, {"content-type": "image/png"})]:
            listeners["response"](
                SimpleNamespace(
                    request=req, status=status, url=req.url, frame=frame, headers=headers
                )
            )
    assert seen[first.url] == seen[last.url]
    assert seen[first.url].url == last.url
