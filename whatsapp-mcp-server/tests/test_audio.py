import shutil
import subprocess

import pytest

import audio

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")


def make(path, codec):
    command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.2", "-c:a", codec, str(path)]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=30)
    return path


def test_ffmpeg_is_held_to_plain_formats_and_local_files(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(audio.subprocess, "run", lambda command, **_: ran.append(command))

    audio.convert_to_opus_ogg(str(make_empty(tmp_path / "a.mp3")), str(tmp_path / "a.ogg"))

    before_input = ran[0][: ran[0].index("-i")]
    assert before_input[before_input.index("-protocol_whitelist") + 1] == "file"
    formats = before_input[before_input.index("-format_whitelist") + 1].split(",")
    assert set(formats) == {"aac", "aiff", "amr", "asf", "caf", "flac", "matroska", "mov", "mp3", "ogg", "wav"}


def make_empty(path):
    path.write_bytes(b"")
    return path


@needs_ffmpeg
@pytest.mark.parametrize(
    ("ending", "codec"),
    [
        ("mp3", "libmp3lame"),
        ("m4a", "aac"),
        ("mp4", "aac"),
        ("aac", "aac"),
        ("wav", "pcm_s16le"),
        ("ogg", "libopus"),
        ("flac", "flac"),
        ("webm", "libopus"),
        ("amr", None),
        ("aiff", "pcm_s16be"),
        ("caf", "pcm_s16le"),
        ("wma", "wmav2"),
    ],
)
def test_ordinary_audio_still_converts(tmp_path, ending, codec):
    source = tmp_path / f"in.{ending}"
    if codec:
        make(source, codec)
    else:
        # Not every ffmpeg can write AMR, and every one reads it: the header and ten silent frames.
        source.write_bytes(b"#!AMR\n" + (b"\x3c" + bytes(31)) * 10)

    audio.convert_to_opus_ogg(str(source), str(tmp_path / "out.ogg"))

    assert (tmp_path / "out.ogg").read_bytes().startswith(b"OggS")


@needs_ffmpeg
@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("list.m3u8", "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n{other}\n#EXT-X-ENDLIST\n"),
        ("list.mp3", "ffconcat version 1.0\nfile 'other/secret.mp3'\n"),
    ],
)
def test_a_list_of_files_brings_no_other_file_into_the_audio(tmp_path, name, content):
    (tmp_path / "other").mkdir()
    other = make(tmp_path / "other" / "secret.mp3", "libmp3lame")
    source = tmp_path / name
    source.write_text(content.format(other=other))

    with pytest.raises(RuntimeError):
        audio.convert_to_opus_ogg(str(source), str(tmp_path / "out.ogg"))
