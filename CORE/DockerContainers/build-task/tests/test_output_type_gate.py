"""NB-OUTPUT-TYPE-GATE (12-02): a node declared to output a specific kind
(png, jpg, mp4, wav, ...) must produce a file of that kind.

Published v1.1.2 proof: a node declared ``png`` whose entrypoint only copied
the input to output.pdf was reported ``verified`` because "png" was an
unmapped output type and fell into the permissive gate. No docker.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "stages"))

from _synth_input import (  # noqa: E402
    _MINIMAL_PDF, _make_minimal_png, output_matches_declared_type,
)

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 20
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 "
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt "
MP4 = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 8


def _gate(tmp_path, files: dict, declared):
    listing = []
    for name, body in files.items():
        (tmp_path / name).write_bytes(body)
        listing.append({"name": name, "size": len(body)})
    return output_matches_declared_type(str(tmp_path), listing, declared)


def test_png_declared_but_only_pdf_produced_is_refused(tmp_path):
    ok, reason = _gate(tmp_path, {"output.pdf": _MINIMAL_PDF}, "png")
    assert ok is False
    assert "output.pdf" in reason and "png" in reason


def test_png_declared_with_real_png_passes(tmp_path):
    ok, _ = _gate(tmp_path, {"page-1.png": _make_minimal_png()}, "png")
    assert ok is True


def test_png_declared_error_log_renamed_png_is_refused(tmp_path):
    ok, reason = _gate(tmp_path, {"out.png": b"pdftoppm: command not found"}, "png")
    assert ok is False and "magic" in reason


def test_zero_outputs_refused_for_png_and_open_types(tmp_path):
    for declared in ("png", "image", "text", "other", ""):
        ok, _ = output_matches_declared_type(str(tmp_path), [], declared)
        assert ok is False, declared


@pytest.mark.parametrize("declared,name,body", [
    ("jpg", "a.jpg", JPEG), ("jpeg", "a.jpeg", JPEG), ("webp", "a.webp", WEBP),
    ("wav", "a.wav", WAV), ("mp4", "a.mp4", MP4), ("pdf", "a.pdf", _MINIMAL_PDF),
    ("image/png", "a.png", _make_minimal_png()), (".png", "a.png", _make_minimal_png()),
    ("PNG", "a.png", _make_minimal_png()),
])
def test_specific_kind_accepts_matching_file(tmp_path, declared, name, body):
    ok, reason = _gate(tmp_path, {name: body}, declared)
    assert ok is True, reason


@pytest.mark.parametrize("declared,name,body", [
    ("jpg", "a.png", _make_minimal_png()), ("png", "a.jpg", JPEG),
    ("mp4", "a.pdf", _MINIMAL_PDF), ("wav", "a.wav", b"not audio at all.."),
    ("webp", "a.webp", WAV), ("mp4", "a.mp4", b"plain text, not a video"),
])
def test_specific_kind_refuses_wrong_file(tmp_path, declared, name, body):
    ok, _ = _gate(tmp_path, {name: body}, declared)
    assert ok is False


def test_png_declared_one_good_png_among_a_stub_pdf_passes(tmp_path):
    ok, _ = _gate(tmp_path, {"output.pdf": _MINIMAL_PDF, "p.png": _make_minimal_png()}, "png")
    assert ok is True


def test_text_kinds_and_unknown_types_stay_permissive(tmp_path):
    assert _gate(tmp_path, {"out.txt": b"hello"}, "text")[0] is True
    assert _gate(tmp_path, {"x.bin": b"abc"}, "quantum-frob")[0] is True
