"""Phase 3 layout checks: KiCad DRC plus placement and current-path rules from the spec.

The board is read with KiCad's own Python (positions of pads and tracks), the netlist and the
schematic blocks give the intent. Every finding cites its rule and the measured value.

Rules (parameters in `LayoutRules`):
- LAY decoupling: a capacitor of a block, between a supply pin net of an IC of the same block
  and a ground, sits within `decoupling_mm` of that IC supply pin.
- LAY esd: an ESD diode sharing a net with a connector pin sits within `esd_mm` of that pin.
- LAY width: a track of a net class with `max_current_a` is at least the class width, except
  the track chains that end on an IC pin (sense lines such as a shunt Kelvin pair) or on a small
  one- or two-pad part (test point, 0603 pull-down, SOD-523 clamp): those branches carry no path
  current.
- LAY placement: parts still outside the board outline (info, placement progress).
- LAY angle: no track bend sharper than `max_bend_deg` (45 degrees: no 90 degree corner) where two
  segments of one net meet away from a pad or via, and no zone or rule-area outline corner sharper
  than 45 degrees (zones are drawn with chamfered corners). User rule, FRONT_BOARD 2026-12-15.
- LAY silk: every connector with a `silk_label` in the spec has that text on the silkscreen within
  `silk_mm` of its courtyard; the board name and revision ("<name> Rev <revision>") are printed;
  a logo footprint (reference LOGO*) is on the board when the spec gives `mechanical.silkscreen.logo`.
- LAY analog: on the nets of a net class with `analog: true`, every filter capacitor, clamp, pull-down
  and test point sits on the routed path (no branch: antenna), and the buffer of a connector input is
  next to that connector (user rule, FRONT_BOARD 2026-12-15). See `check_analog`.
- LAY rules: the net class patterns of the .kicad_pro match the spec net classes (KiCad 10 on
  Windows rewrote the project file with stale patterns when it closed; fix: layout-init --rules-only).
- DRC: the KiCad DRC violations, grouped by type.
"""

from __future__ import annotations

import json
import math
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .findings import Findings
from .layout_draft import drc_summary, kicad_python, read_netlist, run_drc, schematic_blocks

DUMP_SCRIPT = r'''
import json, sys
import pcbnew
b = pcbnew.LoadBoard(sys.argv[1])
to = pcbnew.ToMM
bb = b.GetBoardEdgesBoundingBox()
out = {"outline": [to(bb.GetLeft()), to(bb.GetTop()), to(bb.GetRight()), to(bb.GetBottom())],
       "footprints": {}, "tracks": [], "classes": {}, "vias": [], "zones": [], "texts": []}
for fp in b.GetFootprints():
    pads = {}
    for p in fp.Pads():
        pos, size = p.GetPosition(), p.GetBoundingBox()
        pads.setdefault(p.GetNumber(), []).append({"x": to(pos.x), "y": to(pos.y), "net": p.GetNetname(),
                                                   "r": to(max(size.GetWidth(), size.GetHeight())) / 2})
    pos = fp.GetPosition()
    c = fp.GetCourtyard(pcbnew.F_CrtYd).BBox()
    if c.GetWidth() == 0:
        c = fp.GetBoundingBox(False)
    out["footprints"][fp.GetReference()] = {"x": to(pos.x), "y": to(pos.y), "pads": pads,
                                            "value": fp.GetValue(),
                                            "courtyard": [to(c.GetLeft()), to(c.GetTop()), to(c.GetRight()), to(c.GetBottom())]}
def _texts(items):
    for d in items:
        if d.GetClass() in ("PCB_TEXT", "PCB_TEXTBOX") and d.GetLayer() == pcbnew.F_SilkS:
            r = d.GetBoundingBox()
            out["texts"].append({"text": d.GetShownText(True), "box": [to(r.GetLeft()), to(r.GetTop()), to(r.GetRight()), to(r.GetBottom())]})
_texts(b.GetDrawings())
for g in b.Groups():
    _texts(g.GetItems())
for t in b.GetTracks():
    if t.GetClass() == "PCB_VIA":
        q = t.GetPosition()
        out["vias"].append([to(q.x), to(q.y)])
    if t.GetClass() != "PCB_TRACK":
        continue
    s, e = t.GetStart(), t.GetEnd()
    out["tracks"].append({"net": t.GetNetname(), "w": to(t.GetWidth()), "layer": t.GetLayerName(),
                          "a": [to(s.x), to(s.y)], "b": [to(e.x), to(e.y)], "cls": t.GetNetClassName()})
for z in b.Zones():
    ol = z.Outline()
    for i in range(ol.OutlineCount()):
        o = ol.Outline(i)
        pts = [[to(o.CPoint(k).x), to(o.CPoint(k).y)] for k in range(o.PointCount())]
        out["zones"].append({"net": z.GetNetname(), "layer": z.GetLayerName(), "rule_area": z.GetIsRuleArea(),
                             "pts": pts})
json.dump(out, open(sys.argv[2], "w", encoding="utf-8"))
'''


@dataclass
class LayoutRules:
    decoupling_mm: float = 5.0      # capacitor pad to the IC supply pin it decouples
    esd_mm: float = 15.0            # ESD diode pad to the connector pin it protects
    max_bend_deg: float = 45.0      # sharpest track bend / zone corner turn allowed
    silk_mm: float = 8.0            # connector label to the connector courtyard
    analog_front_mm: float = 15.0   # connector pin to the pin of its buffer / amplifier
    analog_span_mm: float = 35.0    # connector pin to the converter pin (minor beyond)


def read_board(pcb: Path, kicad_cli: str) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="pcbpipe_"))
    script, out = tmp / "dump.py", tmp / "board.json"
    script.write_text(DUMP_SCRIPT, encoding="utf-8")
    r = subprocess.run([kicad_python(kicad_cli), str(script), str(pcb), str(out)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"board read failed:\n{r.stderr}")
    return json.loads(out.read_text(encoding="utf-8"))


def _is_ground(net: str) -> bool:
    return net.lstrip("/").upper().endswith("GND")


def _dist(a, b) -> float:
    return math.hypot(a["x"] - b["x"], a["y"] - b["y"])


def _inside(fp, outline) -> bool:
    x0, y0, x1, y1 = outline
    return x0 <= fp["x"] <= x1 and y0 <= fp["y"] <= y1


def check_layout(board: dict, comps: dict, pintypes: dict, blocks: dict, spec: dict, findings: Findings,
                 rules: LayoutRules = LayoutRules()):
    fps, outline = board["footprints"], board["outline"]
    placed = {r for r, fp in fps.items() if _inside(fp, outline) and not r.startswith("H")}
    # ---- placement progress
    unplaced = sorted(r for r in comps if r in fps and r not in placed)
    if unplaced:
        findings.add("LAY", "info", f"{len(unplaced)} of {len(comps)} parts not on the board yet", unplaced[:40],
                     [{"kind": "rule", "rule_id": "LAY-PLACEMENT",
                       "summary": f"footprint origin outside the outline {outline}"}], "layout")
    # ---- decoupling
    for cref, c in comps.items():
        if not cref.startswith("C") or cref not in placed or len(c.pads) != 2:
            continue
        nets = set(c.pads.values())
        if not any(_is_ground(n) for n in nets):
            continue
        supply = next((n for n in nets if not _is_ground(n)), None)
        blk = blocks.get(cref)
        ics = [u for u in comps if u.startswith("U") and blocks.get(u) == blk and u in placed]
        best = None
        for u in ics:
            for num, net in comps[u].pads.items():
                if net != supply or pintypes.get((u, num)) not in ("power_in", "power_out"):
                    continue
                for up in fps[u]["pads"].get(num, []):
                    for cp in (p for ps in fps[cref]["pads"].values() for p in ps if p["net"] == supply):
                        d = _dist(up, cp)
                        if best is None or d < best[0]:
                            best = (d, u, num)
        if best and best[0] > rules.decoupling_mm:
            d, u, num = best
            findings.add("LAY", "major", f"{cref} is {d:.1f} mm from {u} pin {num} ({supply})", [cref, u],
                         [{"kind": "calculation", "rule_id": "LAY-DECOUPLING", "net": supply,
                           "calculation": f"pad to pad {d:.2f} mm > {rules.decoupling_mm} mm"}], "layout",
                         block=blk, nets=[supply],
                         suggestion=f"move {cref} next to {u} pin {num}, short loop to its ground pin")
    # ---- ESD at the connector
    for dref, d in comps.items():
        if not dref.startswith("D") or dref not in placed:
            continue
        mpn = d.fields.get("MPN", "") + " " + d.value
        if "ESD" not in mpn.upper():
            continue
        sig = next((n for n in d.pads.values() if not _is_ground(n)), None)
        best = None
        for jref, j in comps.items():
            if not jref.startswith("J") or jref not in placed:
                continue
            for num, net in j.pads.items():
                if net != sig:
                    continue
                for jp in fps[jref]["pads"].get(num, []):
                    for dp in (p for ps in fps[dref]["pads"].values() for p in ps if p["net"] == sig):
                        dist = _dist(jp, dp)
                        if best is None or dist < best[0]:
                            best = (dist, jref, num)
        if best and best[0] > rules.esd_mm:
            dist, jref, num = best
            findings.add("LAY", "major", f"ESD {dref} is {dist:.1f} mm from {jref} pin {num} ({sig})", [dref, jref],
                         [{"kind": "calculation", "rule_id": "LAY-ESD", "net": sig,
                           "calculation": f"pad to pad {dist:.2f} mm > {rules.esd_mm} mm"}], "layout",
                         nets=[sig], suggestion=f"place {dref} at {jref}, before any other part on {sig}")
    # ---- current path width
    classes = {nc["name"]: nc for nc in spec.get("design_rules", {}).get("net_classes", []) if nc.get("max_current_a")}
    ic_pads = [(p, u) for u, fp in fps.items() if u.startswith("U") for ps in fp["pads"].values() for p in ps]
    # branches to small parts (test point, 0603 pull-down, SOD-523 clamp) carry no path current
    ic_pads += [(p, r) for r, fp in fps.items() if len(fp["pads"]) <= 2
                for ps in fp["pads"].values() for p in ps if 2 * p["r"] < 1.6]
    by_net: dict[str, list] = {}
    for t in board["tracks"]:
        if t["cls"] in classes:
            by_net.setdefault(t["net"], []).append(t)
    for net, tracks in by_net.items():
        for chain in _chains(tracks):
            ends = [pt for t in chain for pt in (t["a"], t["b"])]
            if any(math.hypot(x - p["x"], y - p["y"]) <= p["r"] + 0.05 and p["net"] == net
                   for x, y in ends for p, _ in ic_pads):
                continue                                # sense line to an IC pin (Kelvin pair)
            nc = classes[chain[0]["cls"]]
            thin = [t for t in chain if t["w"] + 1e-6 < nc["track_width_mm"]]
            if thin:
                w = min(t["w"] for t in thin)
                findings.add("LAY", "major", f"{net}: track {w:.2f} mm in the {nc['name']} path "
                             f"(class {nc['track_width_mm']} mm, {nc['max_current_a']} A)", ["board"],
                             [{"kind": "spec", "rule_id": "LAY-WIDTH", "net": net,
                               "spec_path": f"design_rules/net_classes/{nc['name']}",
                               "summary": f"{len(thin)} segment(s) narrower than the class width"}], "layout",
                             nets=[net], suggestion="widen the tracks or use a pour on this net")


def _turn(a, c, d) -> float:
    """Direction change in degrees at c going a -> c -> d (0 = straight on)."""
    v1, v2 = (c[0] - a[0], c[1] - a[1]), (d[0] - c[0], d[1] - c[1])
    l1, l2 = math.hypot(*v1), math.hypot(*v2)
    if l1 < 1e-6 or l2 < 1e-6:
        return 0.0
    cos = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)))
    return math.degrees(math.acos(cos))


def check_angles(board: dict, findings: Findings, rules: LayoutRules = LayoutRules()):
    """LAY angle: sharp track bends (not at a pad or via) and sharp zone outline corners."""
    lim = rules.max_bend_deg + 5.0                      # tolerance for rounding of the end points
    key = lambda p: (round(p[0], 3), round(p[1], 3))
    pads = [p for fp in board["footprints"].values() for ps in fp["pads"].values() for p in ps]
    vias = board.get("vias", [])
    ends: dict[tuple, list] = {}
    for t in board["tracks"]:
        for here, far in ((t["a"], t["b"]), (t["b"], t["a"])):
            ends.setdefault((key(here), t["layer"], t["net"]), []).append(far)
    bends = []
    for (k, layer, net), fars in ends.items():
        if len(fars) != 2 or any(math.hypot(k[0] - v[0], k[1] - v[1]) <= 0.1 for v in vias):
            continue                                    # a bend on a via is no corner
        if any(math.hypot(k[0] - p["x"], k[1] - p["y"]) <= p["r"] for p in pads):
            continue
        ang = _turn(fars[0], k, fars[1])
        if ang > lim:
            bends.append((net, layer, k, ang))
    if bends:
        nets = sorted({b_[0] for b_ in bends})
        net, layer, k, ang = max(bends, key=lambda x: x[3])
        findings.add("LAY", "major", f"{len(bends)} track bend(s) sharper than {rules.max_bend_deg:g} degrees",
                     ["board"], [{"kind": "calculation", "rule_id": "LAY-ANGLE",
                                  "calculation": f"worst {ang:.0f} degrees on {net} ({layer}) at {k[0]:.2f}, {k[1]:.2f}"}],
                     "layout", nets=nets[:20], suggestion="cut each corner into two 45 degree bends")
    corners = []
    for z in board.get("zones", []):
        pts = z["pts"]
        for i in range(len(pts)):
            ang = _turn(pts[i - 1], pts[i], pts[(i + 1) % len(pts)])
            if ang > lim:
                corners.append((z["net"] or "rule area", z["layer"], pts[i], ang))
    if corners:
        net, layer, pt, ang = max(corners, key=lambda x: x[3])
        findings.add("LAY", "major", f"{len(corners)} zone corner(s) sharper than {rules.max_bend_deg:g} degrees",
                     ["board"], [{"kind": "calculation", "rule_id": "LAY-ANGLE",
                                  "calculation": f"worst {ang:.0f} degrees, {net} ({layer}) at {pt[0]:.2f}, {pt[1]:.2f}"}],
                     "layout", suggestion="draw zone outlines with 45 degree chamfered corners")


def check_silkscreen(board: dict, spec: dict, findings: Findings, rules: LayoutRules = LayoutRules()):
    """LAY silk: connector labels next to their connector, board name and revision, logo."""
    texts = {}
    for t in board.get("texts", []):
        texts.setdefault(t["text"].strip(), []).append(t["box"])
    fps = board["footprints"]
    at_edge = (spec.get("mechanical", {}).get("silkscreen") or {}).get("labels_at_edge", True)
    missing, far = [], []
    for c in spec.get("connectors", []):
        lab, ref = c.get("silk_label"), c["id"].upper()
        if not lab or ref not in fps or "courtyard" not in fps[ref]:
            continue
        l, tp, r, bt = fps[ref]["courtyard"]
        boxes = texts.get(lab, [])
        if not boxes:
            missing.append(f"{ref} '{lab}'")
            continue
        d = min(math.hypot(max(l - b_[2], 0, b_[0] - r), max(tp - b_[3], 0, b_[1] - bt)) for b_ in boxes)
        if d > rules.silk_mm:
            far.append(f"{ref} {d:.1f} mm")
        elif at_edge and board.get("outline"):
            ex0, ey0, ex1, ey1 = board["outline"]
            gaps = {"top": tp - ey0, "bottom": ey1 - bt, "left": l - ex0, "right": ex1 - r}
            side = min(gaps, key=gaps.get)
            def between(b_):
                cx, cy = (b_[0] + b_[2]) / 2, (b_[1] + b_[3]) / 2
                return {"top": ey0 <= cy <= tp and l <= cx <= r, "bottom": bt <= cy <= ey1 and l <= cx <= r,
                        "left": ex0 <= cx <= l and tp <= cy <= bt, "right": r <= cx <= ex1 and tp <= cy <= bt}[side]
            if not any(between(b_) for b_ in boxes):
                far.append(f"{ref} not between the connector and the {side} edge")
    if missing or far:
        findings.add("LAY", "minor", f"{len(missing) + len(far)} connector label(s) missing or far from their connector",
                     ["board"], [{"kind": "spec", "rule_id": "LAY-SILK", "spec_path": "connectors[].silk_label",
                                  "summary": "; ".join(missing + far)[:300]}], "layout",
                     suggestion="run pcb-pipeline silkscreen, or place the label next to the connector by hand")
    pr = spec.get("project", {})
    title = f'{pr.get("name", "")} Rev {pr.get("revision", "")}'
    if not any(title in t for t in texts):
        findings.add("LAY", "minor", f"board name and revision '{title}' not on the silkscreen", ["board"],
                     [{"kind": "spec", "rule_id": "LAY-SILK", "spec_path": "project.name, project.revision",
                       "summary": "no silkscreen text with the board name and the spec revision"}], "layout",
                     suggestion="run pcb-pipeline silkscreen after each revision change")
    if (spec.get("mechanical", {}).get("silkscreen") or {}).get("logo") and not any(r.startswith("LOGO") for r in fps):
        findings.add("LAY", "minor", "company logo not on the board", ["board"],
                     [{"kind": "spec", "rule_id": "LAY-SILK", "spec_path": "mechanical.silkscreen.logo",
                       "summary": "no LOGO footprint"}], "layout", suggestion="run pcb-pipeline silkscreen")


def _analog_nets(board: dict, spec: dict) -> list[str]:
    import fnmatch
    pats = [p for nc in spec.get("design_rules", {}).get("net_classes", []) if nc.get("analog") for p in nc.get("nets", [])]
    names = sorted({p["net"] for fp in board["footprints"].values() for ps in fp["pads"].values() for p in ps if p["net"]})
    return [n for n in names if any(fnmatch.fnmatchcase(n, q) or fnmatch.fnmatchcase(n.lstrip("/"), q.lstrip("/")) for q in pats)]


def check_analog(board: dict, spec: dict, findings: Findings, rules: LayoutRules = LayoutRules()):
    """LAY analog (user rule, FRONT_BOARD 2026-12-15), for the nets of a net class with `analog: true`:
    - in line: every shunt part on the net (filter capacitor, ESD clamp, pull-down, test point: one pad,
      or two pads with the other on a ground or a power-class rail) sits on the routed path, not on a
      branch (its pad is a cut point of the track graph). A filter capacitor on a branch is major (the
      filter is no longer between the line and the converter: an antenna), the others minor;
    - front end at the connector: from a connector pin, through at most one series part, the first IC
      that is not a converter (a converter takes four or more inputs through RC filters) is within
      `analog_front_mm` of the connector pin (a buffer or amplifier far from its connector leaves a long
      high-impedance line), major; a converter farther than `analog_span_mm` is reported minor.
    The fix for both: place the chain in signal order, then `pcb-pipeline route-inline` before the autorouter."""
    nets = _analog_nets(board, spec)
    if not nets:
        return
    dr = spec.get("design_rules", {})
    rails = {n.lstrip("/") for nc in dr.get("net_classes", []) if nc.get("name", "").lower() == "power" for n in nc.get("nets", [])}
    fps = board["footprints"]
    on: dict[str, list] = {}
    for ref, fp in fps.items():
        for num, ps in fp["pads"].items():
            for p in ps:
                on.setdefault(p["net"], []).append((ref, num, p))

    def rail(n):
        return _is_ground(n) or n.lstrip("/") in rails

    def shunt(ref, num):
        pads = fps[ref]["pads"]
        if ref.startswith(("J", "U")):
            return False
        if len(pads) == 1:
            return True
        if len(pads) == 2:
            other = [p for k, ps in pads.items() if k != num for p in ps]
            return bool(other) and rail(other[0]["net"])
        return False

    def filter_caps(u):
        return sum(1 for n in {p["net"] for ps in fps[u]["pads"].values() for p in ps} if n in nets
                   and any(r.startswith("C") and shunt(r, k) for r, k, _ in on.get(n, [])))

    antennas, side, far, long_ = [], [], [], []
    key = lambda pt: (round(pt[0], 3), round(pt[1], 3))
    for net in nets:
        pads = on.get(net, [])
        tracks = [t for t in board["tracks"] if t["net"] == net]
        # ---- in line
        if len(pads) >= 3 and tracks:
            adj: dict = {}
            def link(a, c):
                adj.setdefault(a, set()).add(c)
                adj.setdefault(c, set()).add(a)
            for t in tracks:
                link(key(t["a"]), key(t["b"]))
            for t in tracks:                                   # a track end on the middle of a segment (T)
                for e in list(adj):
                    if e in (key(t["a"]), key(t["b"])):
                        continue
                    ax, ay, bx, by = *t["a"], *t["b"]
                    dx, dy = bx - ax, by - ay
                    L = dx * dx + dy * dy or 1e-12
                    u = max(0.0, min(1.0, ((e[0] - ax) * dx + (e[1] - ay) * dy) / L))
                    if math.hypot(e[0] - ax - u * dx, e[1] - ay - u * dy) <= t["w"] / 2:
                        link(e, key(t["a"]))
                        link(e, key(t["b"]))
            ends = list(adj)
            inside: dict = {}
            for ref, num, p in pads:
                for e in ends:
                    if math.hypot(e[0] - p["x"], e[1] - p["y"]) <= p["r"] + 0.02:
                        link(("pad", ref, num), e)
                        inside.setdefault(("pad", ref, num), {("pad", ref, num)}).add(e)

            def reach(src, banned):
                banned = inside.get(banned, {banned})          # the pad and every track end on it
                seen, todo = {src}, [src]
                while todo:
                    n = todo.pop()
                    for m in adj.get(n, ()):
                        if m not in banned and m not in seen:
                            seen.add(m)
                            todo.append(m)
                return seen
            ids = [("pad", r, k) for r, k, _ in pads]
            if all(i in reach(ids[0], None) for i in ids):                  # the net is routed
                has_ic = any(r.startswith("U") for r, _, _ in pads)
                for r, k, _ in pads:
                    if not shunt(r, k):
                        continue
                    me, others = ("pad", r, k), [i for i in ids if i != ("pad", r, k)]
                    if all(i in reach(others[0], me) for i in others[1:]):
                        (antennas if r.startswith("C") and has_ic else side).append(f"{r} on {net}")
        # ---- front end near the connector
        for jref, jnum, jp in pads:
            if not jref.startswith("J"):
                continue
            reached = [(r, k, p) for r, k, p in pads if r.startswith("U")]
            for r, k, _ in pads:                                             # through one series part
                fp = fps[r]["pads"]
                if r.startswith(("J", "U")) or shunt(r, k) or len(fp) != 2:
                    continue
                for k2, ps in fp.items():
                    if k2 != k:
                        reached += [(u, kk, pp) for u, kk, pp in on.get(ps[0]["net"], []) if u.startswith("U")]
            for u, k, up in reached:
                d = math.hypot(up["x"] - jp["x"], up["y"] - jp["y"])
                if filter_caps(u) >= 4:
                    if d > rules.analog_span_mm:
                        long_.append(f"{jref}.{jnum} to {u}.{k} {d:.0f} mm")
                elif d > rules.analog_front_mm:
                    far.append(f"{u}.{k} {d:.0f} mm from {jref}.{jnum} ({net})")
    if antennas:
        findings.add("LAY", "major", f"{len(antennas)} filter capacitor(s) on a branch of their analog line (antenna)",
                     ["board"], [{"kind": "calculation", "rule_id": "LAY-ANALOG",
                                  "summary": "pad not on the track path between the other pads: " + "; ".join(antennas)[:300]}],
                     "layout", suggestion="route the line into the capacitor pad, then on to the converter pin: "
                                          "pcb-pipeline route-inline before the autorouter")
    if side:
        findings.add("LAY", "minor", f"{len(side)} clamp / pull-down / test point(s) on a branch of their analog line",
                     ["board"], [{"kind": "calculation", "rule_id": "LAY-ANALOG", "summary": "; ".join(side)[:300]}],
                     "layout", suggestion="route the line through the part pad (pcb-pipeline route-inline)")
    if far:
        findings.add("LAY", "major", f"{len(far)} analog front-end pin(s) far from their connector", ["board"],
                     [{"kind": "calculation", "rule_id": "LAY-ANALOG",
                       "calculation": "; ".join(far)[:300] + f" > {rules.analog_front_mm} mm"}], "layout",
                     suggestion="place the buffer / amplifier and its parts next to the connector it serves")
    if long_:
        findings.add("LAY", "minor", f"{len(long_)} analog input(s) far from their converter", ["board"],
                     [{"kind": "calculation", "rule_id": "LAY-ANALOG",
                       "calculation": "; ".join(long_)[:300] + f" > {rules.analog_span_mm} mm"}], "layout",
                     suggestion="move the converter and its RC filters toward the sources it serves")


def check_project_rules(pro: Path, spec: dict, findings: Findings):
    """LAY rules: every spec net class member is assigned to its class in the project file."""
    if not pro.exists():
        return
    pats = {(p["pattern"].lstrip("/"), p["netclass"])
            for p in json.loads(pro.read_text(encoding="utf-8")).get("net_settings", {}).get("netclass_patterns", []) or []}
    want = {(n.lstrip("/"), nc["name"]) for nc in spec.get("design_rules", {}).get("net_classes", [])
            if nc.get("name") != "Default" for n in nc.get("nets", [])}       # Default is not a pattern
    missing, extra = sorted(want - pats), sorted(p for p in pats - want if p[1] in {w[1] for w in want})
    if missing or extra:
        findings.add("LAY", "major", f"project net classes differ from the spec ({len(missing)} missing, {len(extra)} unknown)",
                     ["board"], [{"kind": "spec", "rule_id": "LAY-RULES", "spec_path": "design_rules/net_classes",
                                  "summary": ("missing " + ", ".join(f"{n}->{c}" for n, c in missing[:6]) +
                                              ("; unknown " + ", ".join(f"{n}->{c}" for n, c in extra[:6]) if extra else ""))[:300]}],
                     "layout", suggestion="pcb-pipeline layout-init --rules-only (close KiCad first, it rewrites the file)")


def _chains(tracks: list[dict]) -> list[list[dict]]:
    """Connected groups of track segments (shared end points)."""
    key = lambda p: (round(p[0], 3), round(p[1], 3))
    parent = list(range(len(tracks)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    at: dict[tuple, int] = {}
    for i, t in enumerate(tracks):
        for p in (t["a"], t["b"]):
            k = key(p)
            if k in at:
                parent[find(i)] = find(at[k])
            else:
                at[k] = i
    groups: dict[int, list] = {}
    for i, t in enumerate(tracks):
        groups.setdefault(find(i), []).append(t)
    return list(groups.values())


def add_drc(report: dict, findings: Findings):
    """One finding per DRC violation type; errors are major, warnings minor. Unrouted nets are info."""
    by_type: dict[str, list] = {}
    for v in report.get("violations", []) + report.get("schematic_parity", []):
        by_type.setdefault(v["type"], []).append(v)
    for typ, vs in sorted(by_type.items()):
        sev = "major" if any(v.get("severity") == "error" for v in vs) else "minor"
        refs = sorted({i["description"].split()[-1] for v in vs for i in v.get("items", [])
                       if i.get("description", "").startswith("Footprint ")}) or ["board"]
        findings.add("DRC", sev, f"{len(vs)} x {vs[0]['description']}", refs[:20],
                     [{"kind": "rule", "rule_id": f"KICAD-DRC-{typ}", "summary": vs[0]["description"]}], "layout")
    n = len(report.get("unconnected_items", []))
    if n:
        findings.add("DRC", "info", f"{n} connections not routed yet", ["board"],
                     [{"kind": "rule", "rule_id": "KICAD-DRC-unconnected_items", "summary": "ratsnest left"}],
                     "layout")


def run_layout_check(kdir: Path, name: str, spec: dict, kicad_cli: str, out: Path,
                     rules: LayoutRules = LayoutRules()) -> dict:
    pcb, sch = kdir / f"{name}.kicad_pcb", kdir / f"{name}.kicad_sch"
    out.mkdir(parents=True, exist_ok=True)
    netfile = out / "board.net"
    subprocess.run([kicad_cli, "sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(netfile), str(sch)],
                   check=True, capture_output=True)
    comps, _ = read_netlist(netfile)
    pintypes = _pintypes(netfile)
    board = read_board(pcb, kicad_cli)
    findings = Findings(name)
    check_layout(board, comps, pintypes, schematic_blocks(sch), spec, findings, rules)
    check_angles(board, findings, rules)
    check_silkscreen(board, spec, findings, rules)
    check_analog(board, spec, findings, rules)
    check_project_rules(kdir / f"{name}.kicad_pro", spec, findings)
    report = run_drc(pcb, kicad_cli, out / "drc.json")
    add_drc(report, findings)
    doc = findings.to_doc()
    (out / "layout_findings.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"doc": doc, "drc": drc_summary(report)}


def _pintypes(netfile: Path) -> dict:
    from .layout_draft import _find, _findall, _val, parse_sexpr
    root = parse_sexpr(netfile.read_text(encoding="utf-8"))
    out = {}
    for n in _findall(_find(root, "nets") or [], "net"):
        for node in _findall(n, "node"):
            out[(_val(node, "ref"), _val(node, "pin"))] = _val(node, "pintype")
    return out
