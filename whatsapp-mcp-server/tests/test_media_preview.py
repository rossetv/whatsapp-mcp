"""Tests for rendering media as image content.

The gap these cover: download_media hands back a file path, which a client
without filesystem access cannot open, so media was unreachable for it. The
rendering path has to stay honest about what it cannot do — silently returning
nothing would look identical to "there is no media".
"""

import base64
import shutil
import subprocess

import pytest

import media_preview


def _write(path, data=b"x"):
    path.write_bytes(data)
    return path


def test_audio_is_rejected_with_a_pointer_to_the_transcript(tmp_path):
    voice_note = _write(tmp_path / "audio_1.ogg")
    with pytest.raises(media_preview.PreviewError) as excinfo:
        media_preview.render_preview(voice_note)
    assert "transcribe_audio" in str(excinfo.value)


def test_missing_file_is_reported(tmp_path):
    with pytest.raises(media_preview.PreviewError) as excinfo:
        media_preview.render_preview(tmp_path / "gone.jpg")
    assert "not found" in str(excinfo.value).lower()


def test_scale_filter_never_enlarges():
    assert "force_original_aspect_ratio=decrease" in media_preview.scale_filter(800)
    assert "min(800,iw)" in media_preview.scale_filter(800)


def test_command_takes_a_single_frame_so_video_and_image_share_one_path(tmp_path):
    command = media_preview.ffmpeg_command(tmp_path / "in.mp4", tmp_path / "out.jpg", 640)
    assert command[:2] == ["ffmpeg", "-v"]
    assert "-frames:v" in command and command[command.index("-frames:v") + 1] == "1"
    assert media_preview.scale_filter(640) in command


def test_rendered_bytes_are_returned_and_the_temp_file_is_cleaned_up(tmp_path, monkeypatch):
    monkeypatch.setattr(media_preview.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    source = _write(tmp_path / "video_1.mp4")
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    def fake_run(command, **kwargs):
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["timeout"] == media_preview.FFMPEG_TIMEOUT_SECONDS
        assert kwargs["shell"] is False
        destination = media_preview.Path(command[-1])
        destination.write_bytes(b"rendered-jpeg")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(media_preview.subprocess, "run", fake_run)
    data, image_format = media_preview.render_preview(source, work_dir=work_dir)
    assert (data, image_format) == (b"rendered-jpeg", "jpeg")
    assert list(work_dir.iterdir()) == []


def test_render_timeout_is_reported_and_the_temp_file_is_cleaned_up(tmp_path, monkeypatch):
    monkeypatch.setattr(media_preview.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    source = _write(tmp_path / "video_1.mp4")
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    def fake_run(command, **_kwargs):
        media_preview.Path(command[-1]).write_bytes(b"partial-preview")
        raise subprocess.TimeoutExpired(command, media_preview.FFMPEG_TIMEOUT_SECONDS)

    monkeypatch.setattr(media_preview.subprocess, "run", fake_run)
    with pytest.raises(media_preview.PreviewError, match="within 60 seconds"):
        media_preview.render_preview(source, work_dir=work_dir)
    assert list(work_dir.iterdir()) == []


@pytest.mark.parametrize("max_dimension", [0, -1, 2049, 1.5, True])
def test_invalid_max_dimension_is_rejected(max_dimension):
    with pytest.raises(media_preview.PreviewError, match="1 to 2048"):
        media_preview.validate_max_dimension(max_dimension)


def test_ffmpeg_failure_surfaces_its_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(media_preview.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    source = _write(tmp_path / "document_1.pdf")

    def fake_run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 1, b"", b"Invalid data found")

    monkeypatch.setattr(media_preview.subprocess, "run", fake_run)
    with pytest.raises(media_preview.PreviewError) as excinfo:
        media_preview.render_preview(source)
    assert "Invalid data found" in str(excinfo.value)


needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")


def test_ffmpeg_reads_pictures_and_video_from_local_files_only(tmp_path):
    command = media_preview.ffmpeg_command(tmp_path / "in.jpg", tmp_path / "out.jpg", 640)
    before_input = command[: command.index("-i")]
    assert before_input[before_input.index("-protocol_whitelist") + 1] == "file"
    formats = before_input[before_input.index("-format_whitelist") + 1].split(",")
    assert not {"image2", "hls", "concat", "dash"} & set(formats)


def make(path, *options):
    command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=128x96:duration=0.2", *options, str(path)]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=30)
    return path


@needs_ffmpeg
@pytest.mark.parametrize(
    ("name", "options"),
    [
        ("a.jpg", ["-frames:v", "1"]),
        ("a.png", ["-frames:v", "1"]),
        ("a.gif", []),
        ("a.mp4", ["-c:v", "mpeg4"]),
        ("a.3gp", ["-c:v", "h263"]),
        ("a.mov", ["-c:v", "mpeg4"]),
        ("a.wmv", ["-c:v", "wmv2"]),
        ("a.ts", ["-c:v", "mpeg2video"]),
    ],
)
def test_what_whatsapp_sends_can_still_be_shown(tmp_path, name, options):
    data, _ = media_preview.render_preview(make(tmp_path / name, *options), work_dir=tmp_path)
    assert data.startswith(b"\xff\xd8\xff")


@needs_ffmpeg
def test_a_webp_picture_can_still_be_shown(tmp_path):
    # A 1x1 WebP, written out here since not every ffmpeg can make one.
    source = _write(tmp_path / "a.webp", base64.b64decode("UklGRhoAAABXRUJQVlA4TA0AAAAvAAAAEAcQERGIiP4HAA=="))
    data, _ = media_preview.render_preview(source, work_dir=tmp_path)
    assert data.startswith(b"\xff\xd8\xff")


@needs_ffmpeg
@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("list.m3u8", "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n{other}\n#EXT-X-ENDLIST\n"),
        ("list.mp4", "ffconcat version 1.0\nfile 'other/secret.mp4'\n"),
    ],
)
def test_a_list_of_files_shows_no_other_file(tmp_path, name, content):
    (tmp_path / "other").mkdir()
    other = make(tmp_path / "other" / "secret.mp4", "-c:v", "mpeg4")
    source = _write(tmp_path / name, content.format(other=other).encode())

    with pytest.raises(media_preview.PreviewError):
        media_preview.render_preview(source, work_dir=tmp_path)
