"""Connector photos for the schematic (one photo next to each connector symbol).

Photos live in the KiCad folder of the board, `kicad/photos/<MPN>.png`, one per part number.
`photos/sources.yaml` records where each one came from (URL or "user"), so a photo can be
checked or fetched again. The schematic drafter places them with `Sheet.connector_photo()`;
the ones still missing are listed by `Project.missing_photos` and by `pcb-pipeline photo missing`.

    pcb-pipeline photo add <MPN> <url-or-file> [--dir kicad/photos] [--crop 0.7]
    pcb-pipeline photo missing [--sch kicad/FRONT_BOARD.kicad_sch] [--dir kicad/photos]

Sources, in this order: the manufacturer page, then a distributor that serves the image file
directly (LCSC assets.lcsc.com, Mouser, TME). DigiKey and some manufacturer sites refuse
automated downloads: the user then drops the file in the folder (`photo add <MPN> <file>`).
"""

from __future__ import annotations

import datetime as _dt
import io
import re
import urllib.request
from pathlib import Path

import yaml

MAX_PX = 320          # longest side of the stored PNG: sharp at 15-25 mm on the page, small file
DPI = 300             # written in the PNG, so KiCad sizes the image from it (scale 1 = px / 300 in)
EXTS = (".png", ".jpg", ".jpeg", ".webp")
UA = "Mozilla/5.0 (pcb-pipeline photo fetch)"


def photo_name(mpn: str) -> str:
    """File stem for a part number: B2B-XH-A(LF)(SN) -> B2B-XH-A_LF_SN."""
    s = re.sub(r"[^A-Za-z0-9.\-]+", "_", mpn.strip()).strip("_")
    return re.sub(r"_+", "_", s)


def find_photo(photos_dir: Path, mpn: str) -> Path | None:
    """Photo of a part: exact stem first, then the stem without a packaging suffix ((LF)(SN), -TR...)."""
    photos_dir = Path(photos_dir)
    stems = [photo_name(mpn)]
    base = re.sub(r"\(.*$", "", mpn).strip()
    if base and photo_name(base) not in stems:
        stems.append(photo_name(base))
    for stem in stems:
        for ext in EXTS:
            p = photos_dir / f"{stem}{ext}"
            if p.exists():
                return p
    return None


def to_png(data: bytes, max_px: int = MAX_PX, crop: float = 1.0) -> bytes:
    """Any image to an RGB PNG, longest side max_px, DPI tag set (needs Pillow).

    crop < 1 keeps that centred fraction of the picture (distributor photos show a small part on
    a large background, e.g. LCSC's cm grid: 0.7 keeps the part and some of the grid for scale).
    """
    from PIL import Image

    im = Image.open(io.BytesIO(data))
    if crop < 1:
        w, h = im.size
        cw, ch = w * crop, h * crop
        im = im.crop((round((w - cw) / 2), round((h - ch) / 2), round((w + cw) / 2), round((h + ch) / 2)))
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    else:
        im = im.convert("RGB")
    im.thumbnail((max_px, max_px))
    out = io.BytesIO()
    im.save(out, "PNG", dpi=(DPI, DPI), optimize=True)
    return out.getvalue()


def png_size(data: bytes) -> tuple[int, int]:
    """Width and height of a PNG from its IHDR chunk."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def _read_source(source: str) -> bytes:
    if re.match(r"https?://", source):
        req = urllib.request.Request(source, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            ctype = r.headers.get("Content-Type", "")
            if not ctype.startswith("image/"):
                raise ValueError(f"{source} is {ctype or 'not an image'}, not an image file")
            return r.read()
    return Path(source).read_bytes()


def add_photo(photos_dir: Path, mpn: str, source: str, page: str = "", crop: float = 1.0) -> Path:
    """Store the photo of `mpn` from a URL or a local file as <photos_dir>/<MPN>.png; record its source."""
    photos_dir = Path(photos_dir)
    photos_dir.mkdir(parents=True, exist_ok=True)
    png = to_png(_read_source(source), crop=crop)
    path = photos_dir / f"{photo_name(mpn)}.png"
    path.write_bytes(png)
    idx = photos_dir / "sources.yaml"
    data = (yaml.safe_load(idx.read_text(encoding="utf-8")) if idx.exists() else None) or {}
    entry = {"file": path.name,
             "source": source if re.match(r"https?://", source) else "user",
             "added": _dt.date.today().isoformat()}
    if page:
        entry["page"] = page
    if crop < 1:
        entry["crop"] = crop
    data[mpn] = entry
    idx.write_text("# Connector photos shown on the schematic: part number -> file and source.\n"
                   + yaml.safe_dump(data, sort_keys=True, allow_unicode=True), encoding="utf-8")
    return path


def connector_mpns(sch_path: Path) -> dict[str, str]:
    """Connector reference -> MPN, read from a .kicad_sch (references starting with J or P)."""
    text = Path(sch_path).read_text(encoding="utf-8")
    out = {}
    for m in re.finditer(r'\(property "Reference" "((?:J|P)\d+)"', text):
        a = text.rfind("(symbol", 0, m.start())
        b = text.find("(instances", m.start())
        block = text[a:b if b > 0 else m.start() + 4000]
        mp = re.search(r'\(property "MPN" "([^"]*)"', block)
        if mp and mp.group(1):
            out[m.group(1)] = mp.group(1)
    return out


def missing(sch_path: Path, photos_dir: Path) -> dict[str, list[str]]:
    """MPN -> connector references that have no photo in photos_dir."""
    res: dict[str, list[str]] = {}
    for ref, mpn in connector_mpns(sch_path).items():
        if not find_photo(photos_dir, mpn):
            res.setdefault(mpn, []).append(ref)
    return res
