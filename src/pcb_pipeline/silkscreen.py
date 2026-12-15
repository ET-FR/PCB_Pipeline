"""Silkscreen of a board: what plugs into each connector, the company logo, the board name and revision.

Spec inputs (design/spec.yaml):
- `connectors[].silk_label`: short text printed next to the connector (what plugs into it, e.g.
  "DRAIN PUMP", "VALVE 12V", "P1 SUCTION"). By default (`mechanical.silkscreen.labels_at_edge`) the
  label goes between the connector and the nearest board edge, centred on the connector, along the
  edge (user rule, FRONT_BOARD 2026-12-15); when the strip is too narrow the report gives the room
  missing (`edge_room`, mm to move the connector inwards) and the label falls back to the nearest
  free spot;
- `mechanical.silkscreen`: `{logo: <PNG path relative to the repo>, logo_width_mm: 18, labels_knockout: true}`;
  connector labels are printed in negative by default (letters cut out of a filled box, user rule
  FRONT_BOARD 2026-12-15); the title
  "<project.name> Rev <project.revision>" is always printed.

    pcb-pipeline silkscreen [--kicad kicad] [--spec design/spec.yaml]

writes the logo footprint `<BOARD>.pretty/LOGO_<stem>.kicad_mod` (board-only, F.SilkS polygons traced
from the PNG) and runs PLACE_SCRIPT with KiCad's Python: the items it made before (group
"silkscreen (pcb-pipeline)" and footprint LOGO1) are removed, then each label goes to the nearest free
spot around its connector (below first), the title and the logo to the largest free area. A spot is
free when it overlaps no pad, no courtyard of another part, no other silkscreen and keeps 0.5 mm from
the board edge and 3.6 mm from the mounting holes. `layout-check` checks the result (LAY-SILK).
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

GROUP = "silkscreen (pcb-pipeline)"
TEXT_MM = 1.0          # label height (JLCPCB: >= 0.8 mm, 0.15 mm stroke)
STROKE_MM = 0.15


def logo_footprint(png: Path, width_mm: float, name: str, threshold: int = 200, max_px: int = 600) -> str:
    """KiCad footprint of a logo: dark pixels of the PNG (luminance < threshold, not transparent) as
    F.SilkS rectangles (runs merged over identical rows), centred on the origin, `width_mm` wide."""
    from PIL import Image

    im = Image.open(png).convert("RGBA")
    # crop to the logo, then scale so one pixel is about width_mm / max_px
    px = im.load()
    W, H = im.size
    on = [[px[x, y][3] > 128 and (0.299 * px[x, y][0] + 0.587 * px[x, y][1] + 0.114 * px[x, y][2]) < threshold
           for x in range(W)] for y in range(H)]
    ys = [y for y in range(H) if any(on[y])]
    xs = [x for x in range(W) if any(on[y][x] for y in ys)]
    if not ys:
        raise ValueError(f"{png}: no pixel darker than {threshold}")
    x0, x1, y0, y1 = min(xs), max(xs) + 1, min(ys), max(ys) + 1
    im = im.crop((x0, y0, x1, y1))
    scale = min(1.0, max_px / im.size[0])
    im = im.resize((max(1, round(im.size[0] * scale)), max(1, round(im.size[1] * scale))), Image.LANCZOS)
    px = im.load()
    W, H = im.size
    pitch = width_mm / W
    on = [[px[x, y][3] > 128 and (0.299 * px[x, y][0] + 0.587 * px[x, y][1] + 0.114 * px[x, y][2]) < threshold
           for x in range(W)] for y in range(H)]
    rects, open_runs = [], {}
    for y in range(H + 1):
        runs, x = set(), 0
        while y < H and x < W:
            if on[y][x]:
                s = x
                while x < W and on[y][x]:
                    x += 1
                runs.add((s, x))
            x += 1
        for r in list(open_runs):
            if r not in runs:
                rects.append((r[0], open_runs.pop(r), r[1], y))
        for r in runs:
            open_runs.setdefault(r, y)
    ox, oy = width_mm / 2, H * pitch / 2
    polys = []
    for a, t, b, bt in rects:
        xa, xb, ya, yb = a * pitch - ox, b * pitch - ox, t * pitch - oy, bt * pitch - oy
        polys.append(f'\t(fp_poly (pts (xy {xa:.4f} {ya:.4f}) (xy {xb:.4f} {ya:.4f}) (xy {xb:.4f} {yb:.4f}) '
                     f'(xy {xa:.4f} {yb:.4f})) (stroke (width 0) (type solid)) (fill yes) (layer "F.SilkS"))\n')
    h = H * pitch
    return (f'(footprint "{name}"\n\t(version 20241229)\n\t(generator "pcb_pipeline")\n\t(layer "F.Cu")\n'
            f'\t(descr "Logo traced from {png.name}, {width_mm:g} x {h:.2f} mm, silkscreen")\n'
            f'\t(attr board_only exclude_from_pos_files exclude_from_bom)\n'
            f'\t(property "Reference" "LOGO1" (at 0 {-oy - 1.5:.2f} 0) (layer "F.Fab") (hide yes)\n'
            f'\t\t(effects (font (size 1 1) (thickness 0.15))))\n'
            f'\t(property "Value" "{name}" (at 0 {oy + 1.5:.2f} 0) (layer "F.Fab") (hide yes)\n'
            f'\t\t(effects (font (size 1 1) (thickness 0.15))))\n'
            f'\t(fp_rect (start {-ox - 0.3:.2f} {-oy - 0.3:.2f}) (end {ox + 0.3:.2f} {oy + 0.3:.2f}) '
            f'(stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))\n'
            + "".join(polys) + ")\n")


PLACE_SCRIPT = r'''
import json, math, sys
import pcbnew
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
b = pcbnew.LoadBoard(cfg["pcb"])
mm, to = pcbnew.FromMM, pcbnew.ToMM
GROUP = cfg["group"]
# ---- remove what an earlier run made
for g in list(b.Groups()):
    if g.GetName() == GROUP:
        for it in list(g.GetItems()):
            b.Delete(it)
        b.Delete(g)
old = b.FindFootprintByReference("LOGO1")
if old:
    b.Delete(old)
bb = b.GetBoardEdgesBoundingBox()
X0, Y0, X1, Y1 = to(bb.GetLeft()) + 0.5, to(bb.GetTop()) + 0.5, to(bb.GetRight()) - 0.5, to(bb.GetBottom()) - 0.5
holes = [(to(f.GetPosition().x), to(f.GetPosition().y)) for f in b.GetFootprints()
         if f.GetReference().startswith("H") and any(p.GetDrillSize().x > mm(2.5) for p in f.Pads())]
def box(it, grow=0.0):
    r = it.GetBoundingBox()
    return (to(r.GetLeft()) - grow, to(r.GetTop()) - grow, to(r.GetRight()) + grow, to(r.GetBottom()) + grow)
def crt(f, grow=0.0):
    c = f.GetCourtyard(pcbnew.F_CrtYd).BBox()
    if c.GetWidth() == 0:
        c = f.GetBoundingBox(False)
    return (to(c.GetLeft()) - grow, to(c.GetTop()) - grow, to(c.GetRight()) + grow, to(c.GetBottom()) + grow)
if cfg.get("references"):                  # references are re-placed last: they must not block the labels
    for f in b.GetFootprints():
        f.Reference().SetVisible(False)
pads = [box(p, 0.25) for f in b.GetFootprints() for p in f.Pads()]
silk = [box(g, 0.15) for f in b.GetFootprints() for g in f.GraphicalItems() if g.GetLayer() == pcbnew.F_SilkS]
silk += [box(f.Reference(), 0.15) for f in b.GetFootprints() if f.Reference().IsVisible()]
silk += [box(d, 0.15) for d in b.GetDrawings() if d.GetLayer() == pcbnew.F_SilkS]
courts = {f.GetReference(): crt(f, 0.1) for f in b.GetFootprints() if not f.GetReference().startswith("H")}
def hit(a, bs):
    return any(a[0] < c[2] and c[0] < a[2] and a[1] < c[3] and c[1] < a[3] for c in bs)
def free(r, owner=None):
    if r[0] < X0 or r[1] < Y0 or r[2] > X1 or r[3] > Y1:
        return False
    cx, cy = (r[0] + r[2]) / 2, (r[1] + r[3]) / 2
    if any(max(r[0] - hx, 0, hx - r[2]) ** 2 + max(r[1] - hy, 0, hy - r[3]) ** 2 < 3.6 ** 2 for hx, hy in holes):
        return False
    others = [c for k, c in courts.items() if k != owner]
    return not (hit(r, pads) or hit(r, silk) or hit(r, others))
g = pcbnew.PCB_GROUP(b)
g.SetName(GROUP)
b.Add(g)
def text(s, x, y, size):
    t = pcbnew.PCB_TEXT(b)
    t.SetText(s)
    t.SetLayer(pcbnew.F_SilkS)
    t.SetTextSize(pcbnew.VECTOR2I(mm(size), mm(size)))
    t.SetTextThickness(mm(max(cfg["stroke"], cfg["stroke"] * size / cfg["size"])))
    t.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
    b.Add(t)
    return t
report = {"labels": {}, "missing": [], "title": None, "logo": None, "edge_room": {}, "at_edge": []}
EX0, EY0, EX1, EY1 = to(bb.GetLeft()), to(bb.GetTop()), to(bb.GetRight()), to(bb.GetBottom())
SILK_EDGE = cfg.get("silk_edge", 0.3)     # silkscreen to board edge
SILK_CRT = 0.15                           # label to its connector courtyard
def edge_label(ref, label):
    """Label between the connector and its nearest board edge, centred on it; None and the room missing."""
    f = b.FindFootprintByReference(ref)
    l, tp, r, bt = crt(f)
    gaps = {"top": tp - EY0, "bottom": EY1 - bt, "left": l - EX0, "right": EX1 - r}
    side = min(gaps, key=gaps.get)
    t = text(label, 0, 0, cfg["size"])
    if cfg.get("knockout", True):
        t.SetIsKnockout(True)
    t.SetTextAngleDegrees(0 if side in ("top", "bottom") else 90)
    q = box(t)
    depth = (q[3] - q[1]) if side in ("top", "bottom") else (q[2] - q[0])
    need = depth + SILK_EDGE + SILK_CRT
    if gaps[side] < need:
        b.Delete(t)
        return None, round(need - gaps[side] + 0.05, 2)
    mx, my = (l + r) / 2, (tp + bt) / 2
    x, y = {"top": (mx, (EY0 + SILK_EDGE + tp - SILK_CRT) / 2), "bottom": (mx, (bt + SILK_CRT + EY1 - SILK_EDGE) / 2),
            "left": ((EX0 + SILK_EDGE + l - SILK_CRT) / 2, my), "right": ((r + SILK_CRT + EX1 - SILK_EDGE) / 2, my)}[side]
    t.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
    rb = box(t, 0.05)
    clash = hit(rb, pads) or hit(rb, silk) or any(
        max(rb[0] - hx, 0, hx - rb[2]) ** 2 + max(rb[1] - hy, 0, hy - rb[3]) ** 2 < 3.6 ** 2 for hx, hy in holes)
    if clash:
        b.Delete(t)
        return None, 0.0
    silk.append(box(t, 0.15))
    g.AddItem(t)
    return (round(x, 2), round(y, 2), side), 0.0
# ---- connector labels: around the courtyard, below first. A spot never touches a pad, other silkscreen,
#      the board edge or a hole keepout; spots clear of other parts' courtyards win, else the text may sit
#      over a small part body (between parts). Horizontal first, then vertical; 1.0 mm text, then 0.8 mm.
def ok(r, owner, strict):
    if r[0] < X0 or r[1] < Y0 or r[2] > X1 or r[3] > Y1:
        return False
    if any(max(r[0] - hx, 0, hx - r[2]) ** 2 + max(r[1] - hy, 0, hy - r[3]) ** 2 < 3.6 ** 2 for hx, hy in holes):
        return False
    if hit(r, pads) or hit(r, silk):
        return False
    return not (strict and hit(r, [c for k, c in courts.items() if k != owner]))
for ref, label in cfg["labels"].items():
    f = b.FindFootprintByReference(ref)
    if f is None:
        report["missing"].append(ref)
        continue
    if cfg.get("at_edge", True):
        where, room = edge_label(ref, label)
        if where:
            report["labels"][ref] = [where[0], where[1], 0.0]
            report["at_edge"].append(ref)
            continue
        report["edge_room"][ref] = room       # 0.0: room enough but something in the way
    l, tp, r, bt = crt(f)
    mx, my = (l + r) / 2, (tp + bt) / 2
    best = None
    t = text(label, 0, 0, cfg["size"])
    for strict in (True, False):
        for size in sorted({cfg["size"], max(0.8, cfg["min_text"])}, reverse=True):
            t.SetTextSize(pcbnew.VECTOR2I(mm(size), mm(size)))
            t.SetTextThickness(mm(max(cfg["stroke"], cfg["stroke"] * size / cfg["size"])))
            for ang in (0, 90):
                t.SetTextAngleDegrees(ang)
                t.SetPosition(pcbnew.VECTOR2I(0, 0))
                w, h = (lambda q: (q[2] - q[0], q[3] - q[1]))(box(t))
                for d in [0.3 + 0.4 * k for k in range(25)]:
                    cands = [(mx, bt + d + h / 2), (mx, tp - d - h / 2), (l - d - w / 2, my), (r + d + w / 2, my),
                             (l + w / 2, bt + d + h / 2), (r - w / 2, bt + d + h / 2),
                             (l + w / 2, tp - d - h / 2), (r - w / 2, tp - d - h / 2),
                             (l - d - w / 2, tp + h / 2), (l - d - w / 2, bt - h / 2),
                             (r + d + w / 2, tp + h / 2), (r + d + w / 2, bt - h / 2)]
                    for x, y in cands:
                        t.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
                        rb = box(t, 0.05)
                        if ok(rb, ref, strict):
                            best = (x, y, d, size, ang)
                            break
                    if best:
                        break
                if best:
                    break
            if best:
                break
        if best:
            break
    if best is None:
        b.Delete(t)
        report["missing"].append(ref)
        continue
    x, y, d, size, ang = best
    t.SetTextSize(pcbnew.VECTOR2I(mm(size), mm(size)))
    t.SetTextThickness(mm(max(cfg["stroke"], cfg["stroke"] * size / cfg["size"])))
    t.SetTextAngleDegrees(ang)
    t.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
    if cfg.get("knockout", True):
        t.SetIsKnockout(True)          # negative label: letters cut out of a filled silkscreen box
    silk.append(box(t, 0.15))
    g.AddItem(t)
    report["labels"][ref] = [round(x, 2), round(y, 2), round(d, 2)]
# ---- title and logo: first free spot on a grid, larger items first
def place_block(w, h):
    best = None
    y = Y0 + 4.0
    while y + h < Y1 - 1.0:
        x = X0 + 4.0
        while x + w < X1 - 1.0:
            r = (x, y, x + w, y + h)
            if free(r):
                # prefer the spot farthest from parts (centre of the free room)
                return r
            x += 0.5
        y += 0.5
    return best
items = []
if cfg.get("logo_lib"):
    lf = pcbnew.FootprintLoad(cfg["logo_lib"], cfg["logo_name"])
    lb = crt(lf)
    lw, lh = lb[2] - lb[0], lb[3] - lb[1]
    title = text(cfg["title"], 0, 0, cfg["title_size"])
    tw, th = (lambda r: (r[2] - r[0], r[3] - r[1]))(box(title))
    W_, H_ = max(lw, tw) + 0.6, lh + th + 1.6
    r = place_block(W_, H_)
    if r:
        cx = (r[0] + r[2]) / 2
        lf.SetPosition(pcbnew.VECTOR2I(mm(cx), mm(r[1] + 0.3 + lh / 2)))
        lf.SetReference("LOGO1")
        b.Add(lf)
        title.SetPosition(pcbnew.VECTOR2I(mm(cx), mm(r[3] - 0.3 - th / 2)))
        g.AddItem(title)
        report["logo"] = report["title"] = [round(cx, 2), round((r[1] + r[3]) / 2, 2)]
    else:
        b.Delete(title)
else:
    title = text(cfg["title"], 0, 0, cfg["title_size"])
    tw, th = (lambda r: (r[2] - r[0], r[3] - r[1]))(box(title))
    r = place_block(tw + 0.6, th + 0.6)
    if r:
        title.SetPosition(pcbnew.VECTOR2I(mm((r[0] + r[2]) / 2), mm((r[1] + r[3]) / 2)))
        g.AddItem(title)
        report["title"] = [round((r[0] + r[2]) / 2, 2), round((r[1] + r[3]) / 2, 2)]
    else:
        b.Delete(title)
# ---- reference texts at the minimum height, in the spots left
report["refs_hidden"] = []
if cfg.get("references"):
    silk = [x for x in silk]
    silk = [box(g2, 0.15) for f in b.GetFootprints() for g2 in f.GraphicalItems() if g2.GetLayer() == pcbnew.F_SilkS]
    silk += [box(d, 0.15) for d in b.GetDrawings() if d.GetLayer() == pcbnew.F_SilkS]
    for gg in b.Groups():
        if gg.GetName() == GROUP:
            silk += [box(it, 0.15) for it in gg.GetItems()]
    lf = b.FindFootprintByReference("LOGO1")
    if lf:
        silk.append(crt(lf, 0.2))
    size = cfg["min_text"]
    for f in sorted(b.GetFootprints(), key=lambda f: f.GetReference()):
        ref = f.GetReference()
        if ref.startswith(("H", "LOGO")):
            continue
        t = f.Reference()
        t.SetTextSize(pcbnew.VECTOR2I(mm(size), mm(size)))
        t.SetTextThickness(mm(cfg["stroke"]))
        t.SetTextAngleDegrees(0)
        t.SetKeepUpright(True)
        t.SetVisible(True)
        l, tp, r, bt = crt(f)
        mx, my = (l + r) / 2, (tp + bt) / 2
        placed = False
        for d in (0.2, 0.6, 1.0, 1.6, 2.4):
            w, h = (lambda q: (q[2] - q[0], q[3] - q[1]))(box(t))
            for x, y in ((mx, tp - d - h / 2), (mx, bt + d + h / 2), (l - d - w / 2, my), (r + d + w / 2, my),
                         (l + w / 2, tp - d - h / 2), (r - w / 2, tp - d - h / 2), (l + w / 2, bt + d + h / 2),
                         (r - w / 2, bt + d + h / 2)):
                t.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
                rb = box(t, 0.05)
                if ok(rb, ref, False):
                    silk.append(box(t, 0.15))
                    placed = True
                    break
            if placed:
                break
        if not placed:
            t.SetVisible(False)
            report["refs_hidden"].append(ref)
pcbnew.SaveBoard(cfg["pcb"], b)
json.dump(report, open(cfg["report"], "w", encoding="utf-8"))
'''


def board_title(spec: dict) -> str:
    pr = spec.get("project", {})
    return f'{pr.get("name", "")} Rev {pr.get("revision", "")}'.strip()


def labels(spec: dict) -> dict[str, str]:
    return {c["id"].upper(): c["silk_label"] for c in spec.get("connectors", []) if c.get("silk_label")}


def run_silkscreen(kdir: Path, name: str, spec: dict, repo: Path, kicad_python: str, references: bool = False) -> dict:
    """Write the logo footprint, place labels, title and logo on <kdir>/<name>.kicad_pcb; return the report.
    With references, the reference texts are then set to the manufacturer minimum text height and placed
    in the spots left (hidden when there is none: they stay in the assembly drawing)."""
    ss = spec.get("mechanical", {}).get("silkscreen", {}) or {}
    mf = spec.get("design_rules", {}).get("manufacturer", {}) or {}
    cfg = {"pcb": str(kdir / f"{name}.kicad_pcb"), "group": GROUP, "labels": labels(spec),
           "title": board_title(spec), "size": TEXT_MM, "stroke": STROKE_MM,
           "title_size": ss.get("title_mm", 1.5), "knockout": ss.get("labels_knockout", True),
           "at_edge": ss.get("labels_at_edge", True), "silk_edge": mf.get("silk_edge_mm", 0.3),
           "min_text": mf.get("silk_min_text_mm", 0.8), "references": references}
    cfg["size"] = max(cfg["size"], cfg["min_text"])
    cfg["stroke"] = max(cfg["stroke"], mf.get("silk_min_line_mm", STROKE_MM))
    if ss.get("logo"):
        png = (repo / ss["logo"]).resolve()
        lib = kdir / f"{name}.pretty"
        lib.mkdir(exist_ok=True)
        lname = f"LOGO_{png.stem}"
        (lib / f"{lname}.kicad_mod").write_text(logo_footprint(png, float(ss.get("logo_width_mm", 18)), lname),
                                                 encoding="utf-8", newline="\n")
        cfg.update(logo_lib=str(lib), logo_name=lname)
    tmp = Path(tempfile.mkdtemp(prefix="pcbpipe_silk_"))
    (tmp / "cfg.json").write_text(json.dumps({**cfg, "report": str(tmp / "report.json")}), encoding="utf-8")
    (tmp / "place.py").write_text(PLACE_SCRIPT, encoding="utf-8")
    r = subprocess.run([kicad_python, str(tmp / "place.py"), str(tmp / "cfg.json")], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"silkscreen placement failed:\n{r.stderr[-2000:]}")
    return json.loads((tmp / "report.json").read_text(encoding="utf-8"))
