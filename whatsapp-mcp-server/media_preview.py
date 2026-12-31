"""Render WhatsApp media as image content a client can actually look at.

``download_media`` only hands back a local file path. A client that speaks MCP
but has no filesystem — Claude Desktop, a claude.ai chat — cannot open that
path, so images and videos are unreachable for it even though the server has
full access to the messages.

This module turns a media file into JPEG bytes with ffmpeg: an image as itself, a
video as its first frame. Everything is downscaled first, because a single modern
phone photo is several megabytes and would flood the context of whatever asked for
it. Without ffmpeg the bridge shrinks the picture instead (whatsapp.preview_media).
"""

import shutil
import subprocess
from pathlib import Path

import audio

# Voice notes are handled by transcription, not by rendering.
AUDIO_SUFFIXES = frozenset({".ogg", ".opus", ".m4a", ".mp3", ".wav", ".aac", ".amr"})

DEFAULT_MAX_DIMENSION = 1024
MIN_MAX_DIMENSION = 1
MAX_MAX_DIMENSION = 2048
FFMPEG_TIMEOUT_SECONDS = 60
# Pictures and video. Not image2, which takes a "%d" in a sender's file name to mean other files.
_INPUT_FORMATS = "jpeg_pipe,png_pipe,webp_pipe,webp,webp_anim,gif,bmp_pipe,tiff_pipe,mov,matroska,avi,asf,mpegts"


class PreviewError(RuntimeError):
    """Media cannot be rendered as an image, with a reason worth showing."""


def is_audio(path: str | Path) -> bool:
    """True when the file is a voice note or other audio rather than a picture."""
    return Path(path).suffix.lower() in AUDIO_SUFFIXES


def is_pdf(path: str | Path) -> bool:
    """True when the file is a PDF. Readers accept other bytes before its header."""
    try:
        with open(path, "rb") as file:
            return b"%PDF-" in file.read(1024)
    except OSError:
        return False


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def check_viewable(path: str | Path) -> None:
    """Refuse audio, and a video where ffmpeg is missing: the bridge shrinks only pictures."""
    if is_audio(path):
        raise PreviewError(
            "This message is audio, not an image. Use transcribe_audio, then read "
            "its stored transcript with list_messages."
        )
    if Path(path).suffix.lower() == ".mp4" and not ffmpeg_available():
        raise PreviewError("This message is a video. Showing its first frame needs ffmpeg, which is not installed.")


def validate_max_dimension(max_dimension: int) -> None:
    """Reject preview dimensions outside the bounded, context-safe range."""
    if (
        not isinstance(max_dimension, int)
        or isinstance(max_dimension, bool)
        or not (MIN_MAX_DIMENSION <= max_dimension <= MAX_MAX_DIMENSION)
    ):
        raise PreviewError(f"max_dimension must be an integer from {MIN_MAX_DIMENSION} to {MAX_MAX_DIMENSION} pixels")


def scale_filter(max_dimension: int) -> str:
    """An ffmpeg filter that shrinks to fit a box but never enlarges."""
    return f"scale='min({max_dimension},iw)':'min({max_dimension},ih)':force_original_aspect_ratio=decrease"


def _jpeg_reader(source: Path) -> list[str]:
    """Name the reader of a JPEG: ffmpeg takes some, by their ending, for image2, which is not allowed."""
    try:
        with open(source, "rb") as file:
            head = file.read(3)
    except OSError:
        return []
    return ["-f", "jpeg_pipe"] if head == b"\xff\xd8\xff" else []


def ffmpeg_command(source: Path, destination: Path, max_dimension: int) -> list[str]:
    """Build the render command.

    ``-frames:v 1`` takes the only frame a still image has and the first frame
    of a video, so one command covers both.
    """
    return [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        *audio.input_limits(_INPUT_FORMATS),
        *_jpeg_reader(source),
        "-i",
        str(source),
        "-frames:v",
        "1",
        "-vf",
        scale_filter(max_dimension),
        "-q:v",
        "4",
        str(destination),
    ]


def render_preview(
    path: str | Path,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    work_dir: str | Path | None = None,
) -> tuple[bytes, str]:
    """Return ``(image_bytes, image_format)`` for a media file.

    Raises:
        PreviewError: for audio, and for media ffmpeg cannot read.
    """
    source = Path(path)
    validate_max_dimension(max_dimension)
    check_viewable(source)
    if not source.is_file():
        raise PreviewError(f"Media file not found: {source}")

    destination = Path(work_dir or source.parent) / f"{source.stem}.preview.jpg"
    try:
        result = subprocess.run(
            ffmpeg_command(source, destination, max_dimension),
            capture_output=True,
            check=False,
            shell=False,
            stdin=subprocess.DEVNULL,
            timeout=FFMPEG_TIMEOUT_SECONDS,
        )
        if result.returncode != 0 or not destination.exists():
            detail = result.stderr.decode(errors="replace").strip()[:200]
            raise PreviewError(f"Could not render this media as an image: {detail}")
        return destination.read_bytes(), "jpeg"
    except subprocess.TimeoutExpired as exc:
        raise PreviewError(f"Could not render this media within {FFMPEG_TIMEOUT_SECONDS} seconds") from exc
    finally:
        destination.unlink(missing_ok=True)
