"""Connector photos: file names, storage, missing list, and the image placed on the schematic."""

import io
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from pcb_pipeline import photos  # noqa: E402
from pcb_pipeline import schematic_draft as sd  # noqa: E402

KICAD_CLI = shutil.which("kicad-cli") or next(
    (str(p) for p in Path("C:/Program Files/KiCad").glob("*/bin/kicad-cli.exe")), None)


def _jpg(tmp_path, w=900, h=600) -> Path:
    f = tmp_path / "src.jpg"
    Image.new("RGB", (w, h), (200, 50, 50)).save(f, "JPEG")
    return f


def test_photo_name_and_find(tmp_path):
    assert photos.photo_name("B2B-XH-A(LF)(SN)") == "B2B-XH-A_LF_SN"
    assert photos.photo_name("39-28-1183") == "39-28-1183"
    (tmp_path / "B04B-PASK-1.png").write_bytes(b"x")
    assert photos.find_photo(tmp_path, "B04B-PASK-1(LF)(SN)").name == "B04B-PASK-1.png"   # packaging suffix dropped
    assert photos.find_photo(tmp_path, "B10B-PASK-1") is None


def test_add_photo_from_file_resizes_and_records(tmp_path):
    d = tmp_path / "photos"
    p = photos.add_photo(d, "B2B-XH-A(LF)(SN)", str(_jpg(tmp_path)))
    assert p.name == "B2B-XH-A_LF_SN.png"
    w, h = photos.png_size(p.read_bytes())
    assert max(w, h) == photos.MAX_PX and abs(w / h - 1.5) < 0.01
    im = Image.open(io.BytesIO(p.read_bytes()))
    assert round(im.info["dpi"][0]) == photos.DPI
    assert "B2B-XH-A(LF)(SN)" in (d / "sources.yaml").read_text(encoding="utf-8")


def test_missing_reads_connectors_from_the_schematic(tmp_path):
    sch = tmp_path / "x.kicad_sch"
    sch.write_text('(kicad_sch\n\t(symbol (lib_id "Connector_Generic:Conn_01x02")\n'
                   '\t\t(property "Reference" "J1")\n\t\t(property "MPN" "B2B-XH-A(LF)(SN)")\n\t)\n'
                   '\t(symbol (lib_id "Device:R")\n\t\t(property "Reference" "R1")\n\t\t(property "MPN" "R")\n\t)\n)\n',
                   encoding="utf-8")
    assert photos.missing(sch, tmp_path / "photos") == {"B2B-XH-A(LF)(SN)": ["J1"]}
    photos.add_photo(tmp_path / "photos", "B2B-XH-A(LF)(SN)", str(_jpg(tmp_path)))
    assert photos.missing(sch, tmp_path / "photos") == {}


def test_connector_photo_is_placed_boxed_and_missing_listed(tmp_path):
    prj = sd.Project(tmp_path, "P", power_nets={"GND": "power:GND"}, paper="A4")
    photos.add_photo(prj.photos_dir, "B2B-XH-A(LF)(SN)", str(_jpg(tmp_path)))
    s = prj.page()
    s.block("Valve")
    s.part("Connector_Generic:Conn_01x02", "J1", "Valve", (101.6, 101.6), "", mpn="B2B-XH-A(LF)(SN)")
    s.pins("J1", {"1": "A", "2": "GND"})
    box = s.connector_photo("J1", "B2B-XH-A(LF)(SN)", width=15.24)
    assert box and abs((box[2] - box[0]) - 15.24) < 0.01 and box[0] > 101.6     # right of the symbol
    s.part("Connector_Generic:Conn_01x02", "J3", "Clean tank level board", (101.6, 125), "", mpn="B2B-XH-A(LF)(SN)",
           fields="top")                                                   # long centred value above the body
    s.pins("J3", {"1": "C", "2": "GND"})
    s.connector_photo("J3", "B2B-XH-A(LF)(SN)")
    s.part("Connector_Generic:Conn_01x02", "J2", "Other", (101.6, 150), "", mpn="NOPHOTO")
    s.pins("J2", {"1": "B", "2": "GND"})
    assert s.connector_photo("J2", "NOPHOTO") is None
    assert prj.missing_photos == {"NOPHOTO": ["J2"]}
    prj.save()
    t = (tmp_path / "P.kicad_sch").read_text(encoding="utf-8")
    m = re.search(r'\(image\s+\(at ([\d.]+) ([\d.]+)\)\s+\(scale ([\d.]+)\)\s+\(uuid "[^"]+"\)\s+\(data\s+"iVBOR', t)
    assert m, "image block with PNG data"
    assert t.index("(image") < t.index("(sheet_instances")
    assert "B2B-XH-A(LF)(SN)" in t                                         # caption
    assert not prj.issues()


@pytest.mark.skipif(not KICAD_CLI, reason="KiCad not installed")
def test_kicad_reads_the_image(tmp_path):
    prj = sd.Project(tmp_path, "K", power_nets={"GND": "power:GND"}, paper="A4")
    photos.add_photo(prj.photos_dir, "X1", str(_jpg(tmp_path)))
    s = prj.page()
    s.part("Connector_Generic:Conn_01x02", "J1", "J", (101.6, 101.6), "", mpn="X1")
    s.pins("J1", {"1": "A", "2": "GND"})
    s.connector_photo("J1", "X1")
    prj.save()
    rpt = tmp_path / "erc.rpt"
    r = subprocess.run([KICAD_CLI, "sch", "erc", "-o", str(rpt), str(tmp_path / "K.kicad_sch")],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr                  # the file (with its image) loads in KiCad
    svg = tmp_path / "svg"
    subprocess.run([KICAD_CLI, "sch", "export", "svg", "-o", str(svg), str(tmp_path / "K.kicad_sch")],
                   check=True, capture_output=True)
    assert "<image" in next(svg.glob("*.svg")).read_text(encoding="utf-8")


def test_crop_keeps_the_centre(tmp_path):
    f = tmp_path / "c.png"
    im = Image.new("RGB", (1000, 1000), (255, 255, 255))
    im.paste((0, 0, 0), (400, 400, 600, 600))                  # part in the centre
    im.save(f)
    p = photos.add_photo(tmp_path / "ph", "X", str(f), crop=0.5)
    out = Image.open(p)
    assert out.size == (photos.MAX_PX, photos.MAX_PX)
    px = out.getpixel((photos.MAX_PX // 2, photos.MAX_PX // 2))
    assert px == (0, 0, 0) and out.getpixel((5, 5)) == (255, 255, 255)
    assert "crop: 0.5" in (tmp_path / "ph" / "sources.yaml").read_text(encoding="utf-8")
