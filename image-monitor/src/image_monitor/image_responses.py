"""Read filename hints from the displayed image's response during a single post visit."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from email.utils import collapse_rfc2231_value
from urllib.parse import urldefrag

from image_monitor.paths import RESERVED
from image_monitor.retry import retry_after


def disposition_name(header):
    if not header or len(header) > 4096 or any(ord(char) < 32 for char in header):
        return None
    message = Message()
    message["Content-Disposition"] = header
    try:
        params = message.get_params(header="Content-Disposition")[1:]
    except (TypeError, ValueError):
        # Malformed MIME continuations have no usable name.
        return None
    names = [value for key, value in params if key == "filename"]
    extended = [item for item in names if isinstance(item, tuple)]
    plain = [item for item in names if isinstance(item, str)]
    if len(extended) > 1 or len(plain) > 1 or not names:
        return None
    if extended:
        charset = (extended[0][0] or "").lower()
        if charset not in {"utf-8", "iso-8859-1"}:
            return None
        try:
            value = collapse_rfc2231_value(extended[0], errors="strict")
        except UnicodeError:
            return None
    else:
        value = plain[0]
    return value if usable_name(value) else None


def usable_name(value):
    return not (
        not value
        or len(value) > 255
        or any(ord(char) < 32 or char in '<>:"/\\|?*\x7f' for char in value)
        or value.endswith((" ", "."))
        or value.split(".")[0].upper() in RESERVED
    )


@dataclass(frozen=True)
class ImageResponse:
    status: str
    name: str | None = None
    url: str | None = None
    mime: str | None = None
    http_status: int | None = None
    has_disposition: bool = False


def _image_wait(status, header, now):
    if status not in (429, 503):
        return None
    observed = now()
    try:
        due = retry_after(header, observed)
    except ValueError:
        due = None
    # Both statuses stop this batch. The caller also applies its shared minimum interval.
    return due or observed, status


def body_server_wait(post, waits):
    """Match waits only to regular or still-loading images in the verified body."""
    deadlines = (
        waits.get(urldefrag(image["display_url"]).url)
        for group in ("images", "pending_images")
        for image in post.get(group, ())
        if image.get("display_url")
    )
    return max((entry for entry in deadlines if entry is not None), default=None)


class BodyImageServerWait(Exception):
    def __init__(self, deadline, status):
        super().__init__(status, deadline)
        self.deadline = deadline
        self.status = status


def check_body_server_wait(post, waits):
    if waits and (signal := body_server_wait(post, waits)):
        raise BodyImageServerWait(*signal)


@contextmanager
def observe_image_responses(page, *, waits=None, now=lambda: datetime.now(UTC)):
    # Playwright dispatches image responses while goto and DOM inspection run.
    # Hold only response evidence for this one navigation, with a bounded URL index.
    responses = {}

    def capture(response):
        if response.request.resource_type != "image":
            return
        try:
            frame = response.frame
        except Exception:
            # Playwright cannot always associate a service worker response with a frame.
            return
        if frame != page.main_frame:
            return
        if response.status in {301, 302, 303, 307, 308}:
            return
        headers = response.headers
        mime = headers.get("content-type", "").partition(";")[0].strip().lower()
        if response.status == 200:
            header = headers.get("content-disposition")
            name = disposition_name(header)
            current = ImageResponse(
                "header_name"
                if name
                else ("no_usable_name" if mime.startswith("image/") else "unconfirmed_response"),
                name,
                response.url,
                mime,
                response.status,
                has_disposition=header is not None,
            )
        else:
            current = ImageResponse(
                "unconfirmed_response",
                http_status=response.status,
            )
        wait = (
            _image_wait(response.status, headers.get("retry-after"), now)
            if waits is not None
            else None
        )
        request = response.request
        while request is not None:
            url = urldefrag(request.url).url
            if len(responses) < 1024 or url in responses:
                if wait is not None and (url not in waits or wait > waits[url]):
                    waits[url] = wait
                previous = responses.setdefault(url, current)
                if previous != current:
                    responses[url] = ImageResponse("ambiguous")
            request = request.redirected_from

    page.on("response", capture)
    try:
        yield responses
    finally:
        page.remove_listener("response", capture)


def name_evidence(image, responses):
    url = urldefrag(image["display_url"]).url
    evidence = responses.get(url, ImageResponse("response_not_seen"))
    return evidence.status, evidence.name


def direct_image_mime(source, responses):
    """Identify an unambiguous direct image response without a disposition header."""
    url = urldefrag(source).url
    response = responses.get(url)
    if (
        response
        and response.status == "no_usable_name"
        and response.http_status == 200
        and response.url == url
        and not response.has_disposition
    ):
        return response.mime
    return None
