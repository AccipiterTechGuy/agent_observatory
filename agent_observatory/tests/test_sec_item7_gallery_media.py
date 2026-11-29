"""Security audit 2026-11-14, item 7 — gallery video uploads.

The MP4 "magic" check was ``b"ftyp" in data[:16]``: any text that mentions ``ftyp`` early — an
HLS playlist (``#EXTM3U``) for one — passed, ``.mov``/``.mkv`` were not checked at all, and
ffprobe/ffmpeg then ran with no ``-f`` and no ``-protocol_whitelist``. ffmpeg picks the demuxer by
CONTENT, so a playlist/script named like a video is opened by a demuxer that reads the files or
URLs it names (older ffmpeg builds sniff HLS from any extension; every build sniffs ``ffconcat`` —
the real-ffmpeg test below shows a 54-byte concat script named ``.mov`` accepted as the 480x480
video it points at).

Now: the ISO-BMFF box header is checked for real (box size + ``ftyp`` at offset 4 + a printable
major brand; a ``.mov`` may also open with a classic QuickTime atom), EBML for ``.webm``/``.mkv``,
and every ffprobe/ffmpeg call on a gallery file pins the demuxer for the file's suffix and allows
the ``file`` protocol only. The real-ffmpeg tests run when ffmpeg + ffprobe are on PATH.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from gallery_store import importer, store

_FTYP = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"          # a real 24-byte ftyp box
_HLS = b"#EXTM3U\n#ftyp\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:1.0,\nfile:///etc/passwd\n"


class _Ran(Exception):
    pass


@pytest.fixture
def runs(monkeypatch):
    """Record every subprocess.run the importer makes; answer like a 480x480 2 s video."""
    calls = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        out = json.dumps({"streams": [{"codec_type": "video", "width": 480, "height": 480,
                                       "codec_name": "vp9"}],
                          "format": {"duration": "2.0"}})
        if argv[0] == "ffmpeg" and "image2pipe" in argv:
            import io
            from PIL import Image
            buf = io.BytesIO()
            Image.new("RGB", (480, 480), "navy").save(buf, "PNG")
            return subprocess.CompletedProcess(argv, 0, stdout=buf.getvalue(), stderr=b"")
        if argv[0] == "ffmpeg":
            dest = Path(argv[-1])
            if dest.suffix == ".webm" and "-f" not in argv[-3:]:
                dest.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
    monkeypatch.setattr(importer.subprocess, "run", fake_run)
    return calls


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "V2_INBOX_DIR", tmp_path / "inbox")
    monkeypatch.setattr(store, "V2_STAGING_DIR", tmp_path / "staging")
    return tmp_path


def _input_opts(argv):
    """The options given before the first ``-i`` (ffmpeg) / before the input path (ffprobe)."""
    if "-i" in argv:
        i = argv.index("-i")
        return argv[:i], argv[i + 1]
    return argv[:-1], argv[-1]


def _assert_pinned(argv, fmt):
    opts, _src = _input_opts(argv)
    assert "-protocol_whitelist" in opts, argv
    assert opts[opts.index("-protocol_whitelist") + 1] == "file", argv
    assert "-f" in opts, argv
    assert opts[opts.index("-f") + 1] == fmt, argv


# ---- the magic check ------------------------------------------------------------------------

@pytest.mark.parametrize("data", [
    _HLS,
    b"ftyp" + b"\x00" * 60,                        # 'ftyp' at offset 0, not 4
    b"\x00\x00\x00\x00ftypisom" + b"\x00" * 40,    # box size 0
    b"\x00\x00\x00\x08ftypisom" + b"\x00" * 40,    # box too small for major+minor brand
    b"\x7f\xff\xff\xffftypisom" + b"\x00" * 40,    # box claims 2 GB
    b"\x00\x00\x00\x01ftypisom" + b"\x00" * 40,    # 64-bit "largesize" ftyp — never real
    b"\x00\x00\x00\x18ftyp\x00\x01\x02\x03" + b"\x00" * 40,   # binary major brand
    b"\x00\x00\x00\x18moovisom" + b"\x00" * 40,    # first box is not ftyp
])
def test_inbox_refuses_non_mp4_before_any_ffmpeg(inbox, runs, data):
    with pytest.raises(store.GalleryError):
        store.inbox_add_v2(data, "clip.mp4")
    assert runs == []
    assert not list((inbox / "inbox").glob("*")) if (inbox / "inbox").exists() else True


def test_probe_video_refuses_a_playlist_named_mp4(tmp_path, runs):
    p = tmp_path / "clip.mp4"
    p.write_bytes(_HLS)
    with pytest.raises(importer.ManifestError):
        importer._probe_video(p)
    assert runs == []


@pytest.mark.parametrize("suffix,data", [
    (".mkv", _HLS),
    (".mov", _HLS),
    (".avi", _FTYP + b"\x00" * 64),
])
def test_other_suffixes_are_checked_too(tmp_path, runs, suffix, data):
    p = tmp_path / f"clip{suffix}"
    p.write_bytes(data)
    with pytest.raises(importer.ManifestError):
        importer._probe_video(p)
    assert runs == []


# ---- every ffprobe / ffmpeg call is pinned --------------------------------------------------

@pytest.mark.parametrize("suffix,head,fmt", [
    (".mp4", _FTYP, "mp4"),
    (".mov", _FTYP, "mov"),
    (".webm", b"\x1a\x45\xdf\xa3", "webm"),
    (".mkv", b"\x1a\x45\xdf\xa3", "matroska"),
])
def test_ffprobe_is_pinned(tmp_path, runs, suffix, head, fmt):
    p = tmp_path / f"clip{suffix}"
    p.write_bytes(head + b"\x00" * 128)
    info = importer._probe_video(p)
    assert info["width"] == 480
    assert len(runs) == 1 and runs[0][0] == "ffprobe"
    _assert_pinned(runs[0], fmt)


def test_first_frame_is_pinned(tmp_path, runs):
    p = tmp_path / "clip.mp4"
    p.write_bytes(_FTYP + b"\x00" * 64)
    importer._first_frame(p)
    assert runs[0][0] == "ffmpeg"
    _assert_pinned(runs[0], "mp4")


def test_transcode_is_pinned_on_both_runs(tmp_path, runs):
    src = tmp_path / "clip.mp4"
    src.write_bytes(_FTYP + b"\x00" * 64)
    dest = tmp_path / "out" / "canonical.webm"
    importer._transcode_webm(src, dest)
    assert [r[0] for r in runs] == ["ffmpeg", "ffmpeg"]
    _assert_pinned(runs[0], "mp4")       # the untrusted source
    _assert_pinned(runs[1], "webm")      # the verification decode of our own output


def test_valid_mp4_upload_still_goes_through(inbox, runs):
    out = store.inbox_add_v2(_FTYP + b"\x00" * 256, "clip.mp4")
    assert out["ok"] and out["kind"] == "video"
    probes = [r for r in runs if r[0] == "ffprobe"]
    assert probes and all("-protocol_whitelist" in r for r in runs)


# ---- real ffmpeg / ffprobe ------------------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                  reason="needs ffmpeg + ffprobe on PATH")


def _make(dest: Path, *mux):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", "testsrc=size=480x480:rate=24:duration=2", *mux, str(dest)],
                   check=True, capture_output=True, timeout=120)
    return dest


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("needs ffmpeg + ffprobe on PATH")
    d = tmp_path_factory.mktemp("media")
    h264 = ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    return {
        "isom.mp4": _make(d / "isom.mp4", *h264),                               # ftyp isom
        "mp42.mp4": _make(d / "mp42.mp4", *h264, "-brand", "mp42"),
        "m4v.mp4": _make(d / "m4v.mp4", *h264, "-f", "ipod"),                   # ftyp "M4V "
        "qt.mov": _make(d / "qt.mov", *h264),                                    # ftyp "qt  "
        "qt_named.mp4": _make(d / "qt_named.mp4", *h264, "-f", "mov"),          # mov in .mp4
        "vp9.webm": _make(d / "vp9.webm", "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "45"),
        "h264.mkv": _make(d / "h264.mkv", *h264),
    }


@needs_ffmpeg
@pytest.mark.parametrize("name", ["isom.mp4", "mp42.mp4", "m4v.mp4", "qt.mov", "qt_named.mp4",
                                  "vp9.webm", "h264.mkv"])
def test_real_videos_still_pass_the_header_check_and_the_pinned_probe(media, name):
    p = media[name]
    info = importer._probe_video(p)                 # header check + pinned ffprobe
    assert (info["width"], info["height"]) == (480, 480) and info["duration_s"] == 2.0
    assert importer._first_frame(p).size == (480, 480)


@needs_ffmpeg
@pytest.mark.parametrize("name", ["isom.mp4", "vp9.webm"])
def test_real_upload_is_transcoded_through_the_pinned_ffmpeg(media, inbox, name):
    out = store.inbox_add_v2(media[name].read_bytes(), name)
    assert out["ok"] and out["kind"] == "video" and out["media_type"] == "video/webm"
    assert (out["width"], out["height"], out["duration_s"]) == (480, 480, 2.0)
    assert (inbox / "inbox" / out["stored_name"]).read_bytes()[:4] == b"\x1a\x45\xdf\xa3"


@needs_ffmpeg
@pytest.mark.parametrize("suffix", [".mov", ".mkv"])
def test_a_concat_script_named_like_a_video_reads_nothing(media, tmp_path, suffix):
    """A 54-byte text file that names ANOTHER file: plain ffprobe sniffs it as ffconcat and
    reports that other file's 480x480 2 s video — the importer accepted it as a clip."""
    shutil.copy(media["isom.mp4"], tmp_path / "other_file.mp4")
    evil = tmp_path / f"clip{suffix}"
    evil.write_text("ffconcat version 1.0\nfile other_file.mp4\nduration 2\n", encoding="utf-8")
    plain = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(evil)],
                           capture_output=True, text=True)
    assert plain.returncode == 0 and '"width": 480' in plain.stdout, "precondition: ffconcat sniffed"
    with pytest.raises(importer.ManifestError):
        importer._probe_video(evil)                 # refused by the header check ...
    with pytest.raises(importer.ManifestError):
        importer._ffprobe(evil)                     # ... and by the pinned demuxer on its own
    with pytest.raises(importer.ManifestError):
        importer._first_frame(evil)


@needs_ffmpeg
def test_the_pin_refuses_a_real_video_of_another_container(media, tmp_path):
    """The demuxer comes from the suffix, never from sniffing: Matroska bytes named .mov are not
    opened as Matroska."""
    p = tmp_path / "clip.mov"
    shutil.copy(media["h264.mkv"], p)
    with pytest.raises(importer.ManifestError):
        importer._ffprobe(p)
