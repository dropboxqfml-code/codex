"""Read-only validation of a completed local staging file; never downloads or rewrites."""

import hashlib
import os
import stat
import time
import warnings
from dataclasses import asdict, dataclass
from pathlib import Path

from PIL import Image, UnidentifiedImageError

EXTENSIONS = {
    "PNG": "png",
    "JPEG": "jpg",
    "WEBP": "webp",
    "GIF": "gif",
    "BMP": "bmp",
    "TIFF": "tiff",
}


class VerificationError(ValueError):
    pass


class VerificationContentMismatch(VerificationError):
    """The file bytes differ from the expected browser response."""


class VerificationAccessDenied(VerificationError):
    """The local file could not be read to determine its contents."""


class VerificationIncomplete(VerificationError):
    """Limits or unsupported formats need review, not an automatic corruption label."""


@dataclass(frozen=True)
class VerifiedImage:
    detected_format: str
    extension: str
    file_size: int
    sha256: str
    width: int
    height: int
    frames: int

    def to_dict(self) -> dict:
        return asdict(self)


def _file_state(info: os.stat_result) -> tuple[int, ...]:
    """Metadata whose meaning is shared by path stat and descriptor stat.

    On CPython 3.12 Windows, path stat retains creation time in st_ctime, while
    descriptor stat can expose metadata change time. Never compare those across
    APIs. atime is also excluded because our own reads can change it.
    """
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
    )


def _descriptor_state(info: os.stat_result) -> tuple[int, ...]:
    """Retain change-time checks when comparing two stats of the same descriptor."""
    return (*_file_state(info), info.st_ctime_ns)


def verify_image(
    path: Path,
    *,
    writer_finished: bool,
    expected_sha256: str | None = None,
    max_bytes: int = 256 * 1024 * 1024,
    max_pixels: int = 80_000_000,
    max_frames: int = 300,
    max_seconds: float = 30,
) -> VerifiedImage:
    """writer_finished must come from the saver, not just a stable size or closed dialog.

    This verifies local bytes only. It cannot establish correspondence to a body element.
    The deadline is checked between Pillow operations, not a hard decoder process limit.
    """
    if not writer_finished:
        raise VerificationIncomplete("Writer completion has not been confirmed")
    if min(max_bytes, max_pixels, max_frames, max_seconds) <= 0:
        raise ValueError("Verification limits must be positive")
    start = time.monotonic()
    try:
        initial_path = path.lstat()
        if stat.S_ISLNK(initial_path.st_mode):
            raise VerificationError("Staging file must not be a symbolic link")
        if not stat.S_ISREG(initial_path.st_mode):
            raise VerificationError("Staging file must be a regular file")
        with path.open("rb") as stream, warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            before = os.fstat(stream.fileno())
            if _file_state(before) != _file_state(initial_path):
                raise VerificationIncomplete("File changed before verification")
            if not before.st_size:
                raise VerificationError("Empty file")
            if before.st_size > max_bytes:
                raise VerificationIncomplete("File exceeds byte limit")
            digest = hashlib.sha256()
            while block := stream.read(1024 * 1024):
                if time.monotonic() - start > max_seconds:
                    raise VerificationIncomplete("Verification time budget exceeded")
                digest.update(block)
            checksum = digest.hexdigest()
            if expected_sha256 is not None and checksum != expected_sha256:
                raise VerificationContentMismatch("Staged bytes differ from browser response")
            stream.seek(0)
            with Image.open(stream) as image:
                fmt = image.format
                if fmt not in EXTENSIONS:
                    raise VerificationIncomplete("Unsupported image format")
                image.verify()
            # Reopen for decoding, because verify invalidates the first Image object.
            stream.seek(0)
            with Image.open(stream) as image:
                width, height = image.size
                frames = getattr(image, "n_frames", 1)
                if frames > max_frames or width * height * frames > max_pixels:
                    raise VerificationIncomplete("Frame/pixel budget exceeded")
                pixels = 0
                for index in range(frames):
                    image.seek(index)
                    pixels += image.width * image.height
                    if pixels > max_pixels or time.monotonic() - start > max_seconds:
                        raise VerificationIncomplete("Decode budget exceeded")
                    image.load()
            after = os.fstat(stream.fileno())
            final_path = path.lstat()
            if _descriptor_state(before) != _descriptor_state(after) or _file_state(
                after
            ) != _file_state(final_path):
                raise VerificationIncomplete("File changed during verification")
            return VerifiedImage(
                fmt, EXTENSIONS[fmt], after.st_size, checksum, width, height, frames
            )
    except UnidentifiedImageError as error:
        raise VerificationIncomplete(
            "Unrecognized image data; review format or error response"
        ) from error
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise VerificationIncomplete("Image exceeds Pillow safety budget") from error
    except SyntaxError as error:
        raise VerificationError("Image structure verification failed") from error
    except PermissionError as error:
        raise VerificationAccessDenied("File access denied during verification") from error
    except OSError as error:
        raise VerificationError("File access or image decoding failed") from error
