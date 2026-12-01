"""Calibration input generator — produces the sample file a calibration run measures against.

Runs as node 1 of a two-node calibration workflow:

    [calibration_input_generator]  ->  [node under test]     <- only this one is timed

Before this existed, calibration resolved its input from a pre-seeded object at
`tenant-{id}-files/calibration-data/{tier}/sample.{ext}`. That fixture set had to
be created by hand, kept in step with the node catalog's formats, and survive
every environment reset. It failed all three: the fixtures were seeded manually
in May 2026, lost when the database and object store were reset, and never
re-created — after which every file-consuming calibration task failed on
download for months.

Generating per run removes the stateful thing entirely.

DETERMINISM IS REQUIRED, not a nicety. Calibration measures duration, and
staleness detection later compares a node against its own earlier baseline. If
the input varied between runs the measurement would track the input rather than
the node. Every generator here is seeded from (format, tier) so the same request
always produces byte-identical output.

Contract:
  env  CALIBRATION_FORMAT   e.g. "jpg"      (required)
  env  CALIBRATION_TIER     small|medium|large (required)
  out  /data/output/sample.<format>
"""
from __future__ import annotations

import io
import json
import os
import struct
import sys
import zlib

OUTPUT_DIR = os.getenv("OUTPUT_DIR", "/data/output")

# Size knobs per tier. Mirrors CORE/ML/data_generator.py's SIZE_TIERS so a
# migrated deployment measures comparable workloads to the seeded-fixture era.
TIERS = {
    "small":  {"image_res": 1024, "video_sec": 10, "mesh_tris": 10_000,
               "audio_sec": 30, "text_mb": 1, "points": 100_000,
               "geom_entities": 0, "usd_prims": 1, "exr_res": 32,
               "ifc_walls": 4, "ifc_slabs": 1, "rows": 1_000},
    "medium": {"image_res": 4096, "video_sec": 30, "mesh_tris": 500_000,
               "audio_sec": 300, "text_mb": 50, "points": 5_000_000,
               "geom_entities": 800, "usd_prims": 600, "exr_res": 128,
               "ifc_walls": 40, "ifc_slabs": 2, "rows": 100_000},
    "large":  {"image_res": 8192, "video_sec": 60, "mesh_tris": 5_000_000,
               "audio_sec": 1800, "text_mb": 500, "points": 50_000_000,
               "geom_entities": 8000, "usd_prims": 6000, "exr_res": 512,
               "ifc_walls": 300, "ifc_slabs": 5, "rows": 1_000_000},
}


def _seed(fmt: str, tier: str) -> int:
    """Stable seed from the request. Same (format, tier) -> same bytes, on any
    host, in any order, forever. Uses zlib.crc32 rather than hash() because
    Python's hash() is randomised per process by PYTHONHASHSEED."""
    return zlib.crc32(f"{fmt}:{tier}".encode()) & 0xFFFFFFFF


def _rng(fmt: str, tier: str):
    import numpy as np
    return np.random.default_rng(_seed(fmt, tier))


# --- generators -------------------------------------------------------------
# Each returns raw bytes. Keep them dependency-light: this image should build
# fast and pull little, because it runs once per calibration task.

def gen_png(p, fmt, tier) -> bytes:
    from PIL import Image
    import numpy as np
    rng = _rng(fmt, tier)
    res = p["image_res"]
    arr = rng.integers(0, 255, (res, res, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def gen_jpg(p, fmt, tier) -> bytes:
    """30 nodes in the catalog declare jpg as their first accepted format —
    the single largest gap in the old fixture set, which only produced png."""
    from PIL import Image
    import numpy as np
    rng = _rng(fmt, tier)
    res = p["image_res"]
    arr = rng.integers(0, 255, (res, res, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def gen_obj(p, fmt, tier) -> bytes:
    """Wavefront OBJ. A tri-strip grid — cheap to emit, valid to parse."""
    import numpy as np
    rng = _rng(fmt, tier)
    tris = p["mesh_tris"]
    verts = max(3, tris // 2)
    coords = rng.random((verts, 3), dtype=np.float64) * 100.0
    out = io.StringIO()
    for x, y, z in coords:
        out.write(f"v {x:.4f} {y:.4f} {z:.4f}\n")
    for i in range(1, verts - 1):
        out.write(f"f {i} {i+1} {i+2}\n")
    return out.getvalue().encode()


def gen_ply(p, fmt, tier) -> bytes:
    import numpy as np
    rng = _rng(fmt, tier)
    n = p["points"]
    pts = (rng.random((n, 3), dtype=np.float32) * 100.0).astype("<f4")
    header = (
        "ply\nformat binary_little_endian 1.0\n"
        f"element vertex {n}\n"
        "property float x\nproperty float y\nproperty float z\n"
        "end_header\n"
    ).encode()
    return header + pts.tobytes()


def gen_wav(p, fmt, tier) -> bytes:
    import numpy as np
    rng = _rng(fmt, tier)
    rate = 44100
    n = rate * p["audio_sec"]
    samples = (rng.random(n, dtype=np.float32) * 2 - 1) * 32767
    pcm = samples.astype("<i2").tobytes()
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) +
            b"data" + struct.pack("<I", len(pcm)) + pcm)


def gen_mp3(p, fmt, tier) -> bytes:
    """Real MP3 frames via ffmpeg if present, else a WAV body under an .mp3
    name. Decoders that sniff content still load it; the point is a file of
    representative size for timing, not audio fidelity."""
    import shutil
    import subprocess
    import tempfile
    wav = gen_wav(p, fmt, tier)
    if not shutil.which("ffmpeg"):
        return wav
    with tempfile.TemporaryDirectory() as d:
        src, dst = os.path.join(d, "in.wav"), os.path.join(d, "out.mp3")
        with open(src, "wb") as fh:
            fh.write(wav)
        r = subprocess.run(
            ["ffmpeg", "-nostdin", "-y", "-i", src, "-codec:a", "libmp3lame",
             "-b:a", "128k", dst],
            capture_output=True,
        )
        if r.returncode != 0 or not os.path.exists(dst):
            return wav
        with open(dst, "rb") as fh:
            return fh.read()


def gen_json(p, fmt, tier) -> bytes:
    import numpy as np
    rng = _rng(fmt, tier)
    target = p["text_mb"] * 1024 * 1024
    rows, size = [], 0
    i = 0
    while size < target:
        row = {"id": i, "v": float(rng.random()), "label": f"row-{i:08d}"}
        rows.append(row)
        size += 60
        i += 1
    return json.dumps({"rows": rows}).encode()


def gen_xlsx(p, fmt, tier) -> bytes:
    """5 nodes declare xlsx first; the old fixture set had no generator.

    xlsx is a ZIP, so raw openpyxl output is NOT reproducible — entry mtimes
    and docProps timestamps move every run. Both are normalised below, because
    a drifting input would make calibration measure the input rather than the
    node."""
    import datetime as _dt
    import zipfile
    import openpyxl
    rng = _rng(fmt, tier)

    wb = openpyxl.Workbook(write_only=True)
    fixed = _dt.datetime(2020, 1, 1, 0, 0, 0)
    wb.properties.created = fixed
    wb.properties.modified = fixed
    wb.properties.creator = "mod-calibration"
    wb.properties.lastModifiedBy = "mod-calibration"

    ws = wb.create_sheet("calibration")
    ws.append(["id", "value", "label"])
    for i in range(p["rows"]):
        ws.append([i, float(rng.random()), f"row-{i:08d}"])
    raw = io.BytesIO()
    wb.save(raw)

    # Repack with a constant timestamp and a stable entry order. docProps
    # core.xml also needs rewriting: openpyxl stamps dcterms:modified with
    # wall-clock time at save, overwriting wb.properties.modified.
    import re
    out = io.BytesIO()
    with zipfile.ZipFile(raw, "r") as src, \
         zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for name in sorted(src.namelist()):
            body = src.read(name)
            if name == "docProps/core.xml":
                body = re.sub(
                    rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:)",
                    rb"\g<1>2020-01-01T00:00:00Z\g<2>",
                    body,
                )
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            dst.writestr(info, body)
    return out.getvalue()


def gen_ifc(p, fmt, tier) -> bytes:
    walls, slabs = p["ifc_walls"], p["ifc_slabs"]
    lines = [
        "ISO-10303-21;", "HEADER;",
        "FILE_DESCRIPTION((''),'2;1');",
        "FILE_NAME('calibration.ifc','',(''),(''),'','','');",
        "FILE_SCHEMA(('IFC4'));", "ENDSEC;", "DATA;",
        "#1=IFCPROJECT('0aBcDeFgHiJkLmNoPqRsTu',$,'Calibration',$,$,$,$,$,$);",
    ]
    eid = 100
    for i in range(walls):
        lines.append(f"#{eid}=IFCWALL('{i:022d}',$,'Wall{i}',$,$,$,$,$,$);")
        eid += 1
    for i in range(slabs):
        lines.append(f"#{eid}=IFCSLAB('{i:022d}',$,'Slab{i}',$,$,$,$,$,$);")
        eid += 1
    lines += ["ENDSEC;", "END-ISO-10303-21;"]
    return "\n".join(lines).encode()


def gen_step(p, fmt, tier) -> bytes:
    n = max(1, p["geom_entities"])
    lines = [
        "ISO-10303-21;", "HEADER;",
        "FILE_DESCRIPTION((''),'2;1');",
        "FILE_NAME('calibration.step','',(''),(''),'','','');",
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));", "ENDSEC;", "DATA;",
    ]
    for i in range(n):
        lines.append(f"#{i+1}=CARTESIAN_POINT('',({i%100}.,{(i//100)%100}.,0.));")
    lines += ["ENDSEC;", "END-ISO-10303-21;"]
    return "\n".join(lines).encode()


def gen_usd(p, fmt, tier) -> bytes:
    n = max(1, p["usd_prims"])
    out = io.StringIO()
    out.write('#usda 1.0\n(\n    defaultPrim = "root"\n)\n\ndef Xform "root"\n{\n')
    for i in range(n):
        out.write(f'    def Cube "cube_{i}" {{ double size = 1 }}\n')
    out.write("}\n")
    return out.getvalue().encode()


def gen_exr(p, fmt, tier) -> bytes:
    """Real OpenEXR via OpenCV, which carries its own codec — no libopenexr-dev
    and no runtime plugin download. A previous fixture here was a 4-byte magic
    plus zeros, which produced 225 hdr_converter failures of the form
    'Invalid or missing attribute when attempting to open <path>.exr'."""
    import cv2
    import numpy as np
    os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")
    res = p["exr_res"]
    rng = _rng(fmt, tier)
    pix = rng.random((res, res, 3), dtype=np.float32)
    # Must end in .exr — cv2 selects its writer from the extension.
    path = os.path.join(OUTPUT_DIR, "_tmp_calibration.exr")
    if not cv2.imwrite(path, pix):
        raise RuntimeError("cv2 failed to encode EXR")
    with open(path, "rb") as fh:
        data = fh.read()
    os.remove(path)
    return data


def gen_mp4(p, fmt, tier) -> bytes:
    """Deterministic H.264 via ffmpeg's testsrc — no random input, so byte
    output is stable for a given duration."""
    import shutil
    import subprocess
    import tempfile
    if not shutil.which("ffmpeg"):
        raise RuntimeError("mp4 generation requires ffmpeg in the image")
    with tempfile.TemporaryDirectory() as d:
        dst = os.path.join(d, "out.mp4")
        r = subprocess.run(
            ["ffmpeg", "-nostdin", "-y", "-f", "lavfi",
             "-i", f"testsrc=size=1280x720:rate=30:duration={p['video_sec']}",
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", dst],
            capture_output=True,
        )
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg failed: {r.stderr.decode()[-500:]}")
        with open(dst, "rb") as fh:
            return fh.read()


GENERATORS = {
    "png": gen_png, "jpg": gen_jpg, "jpeg": gen_jpg,
    "obj": gen_obj, "ply": gen_ply,
    "wav": gen_wav, "mp3": gen_mp3,
    "json": gen_json, "xlsx": gen_xlsx,
    "ifc": gen_ifc, "step": gen_step, "stp": gen_step, "usd": gen_usd,
    "exr": gen_exr, "mp4": gen_mp4,
}


def main() -> int:
    fmt = (os.getenv("CALIBRATION_FORMAT") or "").strip().lower().lstrip(".")
    tier = (os.getenv("CALIBRATION_TIER") or "").strip().lower()

    if not fmt:
        print("ERROR: CALIBRATION_FORMAT is required", file=sys.stderr)
        return 2
    if tier not in TIERS:
        print(f"ERROR: CALIBRATION_TIER must be one of {sorted(TIERS)}, got {tier!r}",
              file=sys.stderr)
        return 2
    if fmt not in GENERATORS:
        # Loud and specific: the dispatcher preflight is supposed to catch this
        # before a task is ever queued, so reaching here means the preflight
        # and this table have drifted apart.
        print(f"ERROR: no generator for format {fmt!r}. "
              f"Supported: {', '.join(sorted(GENERATORS))}", file=sys.stderr)
        return 3

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    data = GENERATORS[fmt](TIERS[tier], fmt, tier)

    path = os.path.join(OUTPUT_DIR, f"sample.{fmt}")
    with open(path, "wb") as fh:
        fh.write(data)

    print(f"generated {path} ({len(data) / 1048576:.2f} MB, "
          f"format={fmt} tier={tier} seed={_seed(fmt, tier)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
