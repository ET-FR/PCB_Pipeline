"""Clean-up after autorouting (Freerouting or another router), run with KiCad's Python:

    pcb-pipeline layout-post [--kicad kicad] [--clearance 0.2]

Learned on FRONT_BOARD B.4 / B.5 (2026-12-15), each step re-runnable:
1. micro segments: segments under 10 um (the router leaves them at neck-downs) are merged away, the
   tracks ending on their far end moved onto the near end; they hid corners from the checks;
2. one-layer vias: a via with tracks on one layer only and no pad (router leftover, DRC via_dangling)
   goes; the tracks meeting there stay joined at the same point;
3. 45 degree corners (user rule: no 90 degree bend): where two segments of one net meet away from a
   pad or via and the track turns by more than 50 degrees, the corner is cut by a segment between two
   points at the same distance from it (a 90 degree corner gives two 45 degree bends), only if that
   segment keeps the clearance from every other-net pad, track and via; an arm under 0.25 mm is
   swallowed (the cut starts at its far end) and the next pass handles the corner moved there;
4. GND islands: a piece of a GND fill joined to the main GND by no via or through-hole pad (bottom
   tracks cut planes into pieces, DRC "unconnected items: zone") gets a via where it overlaps a main
   piece of the other layer, at a spot clear of other nets, holes (0.8 mm) and no-via rule areas;
5. zones refilled, board saved.
Windows KiCad 10.0.3 pitfalls handled here: BOARD.Remove leaves a stale item in b.Tracks() (use
Delete); PCB_TRACK is not hashable (key by m_Uuid).
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

SCRIPT = r'''
import json, math, sys
from collections import defaultdict
import pcbnew
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
b = pcbnew.LoadBoard(cfg["pcb"])
mm, to = pcbnew.FromMM, pcbnew.ToMM
CLR = cfg["clearance"]
pads = [p for f in b.GetFootprints() for p in f.Pads()]
rep = {"micro": 0, "vias": 0, "corners": 0, "corners_left": [], "islands": 0, "islands_left": 0}
def near(p, x, y, tol):
    return math.hypot(to(p.x) - x, to(p.y) - y) < tol

# 1. micro segments
for t in list(b.Tracks()):
    if t.GetClass() != "PCB_TRACK":
        continue
    s0, e0 = t.GetStart(), t.GetEnd()
    if (s0 - e0).EuclideanNorm() >= mm(0.01):
        continue
    uid = t.m_Uuid.AsString()
    for o in b.Tracks():
        if o.GetClass() == "PCB_TRACK" and o.GetNetCode() == t.GetNetCode() and o.GetLayer() == t.GetLayer() \
                and o.m_Uuid.AsString() != uid:
            if (o.GetStart() - e0).EuclideanNorm() < mm(0.001):
                o.SetStart(s0)
            if (o.GetEnd() - e0).EuclideanNorm() < mm(0.001):
                o.SetEnd(s0)
    b.Delete(t)
    rep["micro"] += 1

# 2. one-layer vias
tracks = [t for t in b.Tracks() if t.GetClass() == "PCB_TRACK"]
for v in [t for t in b.Tracks() if t.GetClass() == "PCB_VIA"]:
    q = v.GetPosition()
    layers = {t.GetLayer() for t in tracks if t.GetNetCode() == v.GetNetCode()
              and (near(t.GetStart(), to(q.x), to(q.y), 0.01) or near(t.GetEnd(), to(q.x), to(q.y), 0.01))}
    if len(layers) == 1 and not v.IsLocked() and v.GetNetname() != cfg["gnd"] \
            and not any(p.GetNetCode() == v.GetNetCode() and p.HitTest(q) for p in pads):
        b.Delete(v)
        rep["vias"] += 1

# 3. 45 degree corners
Q = 1000
def key(p):
    return (round(p.x / Q), round(p.y / Q))
def pad_at(layer, p):
    return any(pd.IsOnLayer(layer) and pd.HitTest(p) for pd in pads)
def clear(seg, layer, netcode, skip):
    shp = seg.GetEffectiveShape(layer)
    for pd in pads:
        if pd.GetNetCode() != netcode and pd.IsOnLayer(layer) and shp.Collide(pd.GetEffectiveShape(layer), mm(CLR)):
            return False
    for t in b.Tracks():
        if t.m_Uuid.AsString() in skip or t.GetNetCode() == netcode:
            continue
        if (t.GetClass() == "PCB_VIA" or t.GetLayer() == layer) and shp.Collide(t.GetEffectiveShape(layer), mm(CLR)):
            return False
    return True
for _ in range(30):
    ends, vias = defaultdict(list), set()
    for t in b.Tracks():
        if t.GetClass() == "PCB_VIA":
            vias.add(key(t.GetPosition()))
        elif t.GetClass() == "PCB_TRACK":
            ends[(key(t.GetStart()), t.GetLayer())].append((t, "s"))
            ends[(key(t.GetEnd()), t.GetLayer())].append((t, "e"))
    done, changed = set(), 0
    for (k, layer), lst in ends.items():
        if len(lst) != 2 or k in vias:
            continue
        (t1, e1), (t2, e2) = lst
        if id(t1) in done or id(t2) in done or t1.GetNetCode() != t2.GetNetCode():
            continue
        c = t1.GetStart() if e1 == "s" else t1.GetEnd()
        if pad_at(layer, c):
            continue
        a = t1.GetEnd() if e1 == "s" else t1.GetStart()
        d = t2.GetEnd() if e2 == "s" else t2.GetStart()
        v1, v2 = (to(a.x - c.x), to(a.y - c.y)), (to(d.x - c.x), to(d.y - c.y))
        l1, l2 = math.hypot(*v1), math.hypot(*v2)
        if l1 < 1e-6 or l2 < 1e-6 or (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2) < -0.643:
            continue
        netinfo, netcode = t1.GetNet(), t1.GetNetCode()
        lock0, wmin = t1.IsLocked() or t2.IsLocked(), min(t1.GetWidth(), t2.GetWidth())
        short, w = min(l1, l2), to(wmin)
        steps = [short] if short < 0.25 else [min(max(2 * w, 0.5), 0.45 * short) * f for f in (1.0, 0.6, 0.35)]
        n = None
        for k_ in steps:
            p1 = a if (short < 0.25 and l1 == short) else pcbnew.VECTOR2I(mm(to(c.x) + v1[0] / l1 * k_), mm(to(c.y) + v1[1] / l1 * k_))
            p2 = d if (short < 0.25 and l2 == short) else pcbnew.VECTOR2I(mm(to(c.x) + v2[0] / l2 * k_), mm(to(c.y) + v2[1] / l2 * k_))
            n = pcbnew.PCB_TRACK(b)
            n.SetStart(p1); n.SetEnd(p2); n.SetWidth(wmin); n.SetLayer(layer); n.SetNet(netinfo)
            if clear(n, layer, netcode, {t1.m_Uuid.AsString(), t2.m_Uuid.AsString()}):
                break
            n = None
        done.update((id(t1), id(t2)))
        if n is None:
            rep["corners_left"].append([t1.GetNetname(), pcbnew.LayerName(layer), round(to(c.x), 2), round(to(c.y), 2)])
            continue
        for t, e, p, ln in ((t1, e1, p1, l1), (t2, e2, p2, l2)):
            if short < 0.25 and ln == short:
                b.Delete(t)
                continue
            lk = t.IsLocked(); t.SetLocked(False)
            (t.SetStart if e == "s" else t.SetEnd)(p)
            t.SetLocked(lk)
        n.SetLocked(lock0)
        b.Add(n)
        changed += 1
    rep["corners"] += changed
    if not changed:
        break

# 4. GND islands
gnd = cfg["gnd"]
def groups():
    pieces = []
    for z in b.Zones():
        if z.GetIsRuleArea() or z.GetNetname() != gnd:
            continue
        for lay in (pcbnew.F_Cu, pcbnew.B_Cu):
            if z.IsOnLayer(lay):
                fl = z.GetFilledPolysList(lay)
                pieces += [(lay, fl.Outline(i)) for i in range(fl.OutlineCount())]
    parent = list(range(len(pieces)))
    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]; i = parent[i]
        return i
    links = [v.GetPosition() for v in b.Tracks() if v.GetClass() == "PCB_VIA" and v.GetNetname() == gnd]
    links += [p.GetPosition() for p in pads if p.GetNetname() == gnd and p.GetDrillSize().x > 0]
    for q in links:
        hit = [i for i, (_, o) in enumerate(pieces) if o.PointInside(q)]
        for i in hit[1:]:
            parent[find(i)] = find(hit[0])
    main = find(max(range(len(pieces)), key=lambda i: pieces[i][1].Area())) if pieces else None
    return pieces, find, main
def via_ok(x, y, r=0.425):
    q = pcbnew.VECTOR2I(mm(x), mm(y))
    for t in b.Tracks():
        if t.GetClass() == "PCB_VIA" and near(t.GetPosition(), x, y, 0.8):
            return False
        if t.GetNetname() != gnd and t.GetEffectiveShape(t.GetLayer() if t.GetClass() != "PCB_VIA" else pcbnew.F_Cu).Collide(q, mm(r + CLR + 0.1)):
            return False
    for p in pads:
        if p.GetNetname() != gnd and (p.GetEffectiveShape(pcbnew.F_Cu).Collide(q, mm(r + CLR + 0.1)) or
                                      p.GetEffectiveShape(pcbnew.B_Cu).Collide(q, mm(r + CLR + 0.1))):
            return False
        if p.GetDrillSize().x > 0 and near(p.GetPosition(), x, y, to(p.GetDrillSize().x) / 2 + 0.75):
            return False
    for z in b.Zones():
        if z.GetIsRuleArea() and z.GetDoNotAllowVias() and z.Outline().Contains(q):
            return False
    return True
pcbnew.ZONE_FILLER(b).Fill(b.Zones())
for _ in range(20):
    pieces, find, main = groups()
    if main is None:
        break
    lost = sorted({find(i) for i in range(len(pieces))} - {main})
    if not lost:
        break
    placed = False
    for i, (lay, o) in enumerate(pieces):
        if placed or find(i) not in lost:
            continue
        bb = o.BBox()
        y = to(bb.GetTop()) + 0.8
        while y < to(bb.GetBottom()) - 0.8 and not placed:
            x = to(bb.GetLeft()) + 0.8
            while x < to(bb.GetRight()) - 0.8 and not placed:
                ring = [pcbnew.VECTOR2I(mm(x + dx), mm(y + dy)) for dx in (-0.6, 0, 0.6) for dy in (-0.6, 0, 0.6)]
                if all(o.PointInside(r) for r in ring) and any(
                        l2 != lay and find(k) == main and all(o2.PointInside(r) for r in ring)
                        for k, (l2, o2) in enumerate(pieces)) and via_ok(x, y):
                    v = pcbnew.PCB_VIA(b)
                    v.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y))); v.SetWidth(mm(0.85)); v.SetDrill(mm(0.3))
                    v.SetNet(b.FindNet(gnd)); b.Add(v)
                    rep["islands"] += 1
                    placed = True
                x += 0.5
            y += 0.5
    if not placed:
        rep["islands_left"] = len(lost)
        break
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())

pcbnew.ZONE_FILLER(b).Fill(b.Zones())
pcbnew.SaveBoard(cfg["pcb"], b)
json.dump(rep, open(cfg["report"], "w", encoding="utf-8"))
'''


def run_layout_post(kdir: Path, name: str, kicad_python: str, clearance: float = 0.2, gnd: str = "GND") -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="pcbpipe_post_"))
    cfg = {"pcb": str(kdir / f"{name}.kicad_pcb"), "clearance": clearance, "gnd": gnd,
           "report": str(tmp / "report.json")}
    (tmp / "cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
    (tmp / "post.py").write_text(SCRIPT, encoding="utf-8")
    r = subprocess.run([kicad_python, str(tmp / "post.py"), str(tmp / "cfg.json")], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"layout-post failed:\n{r.stderr[-2000:]}")
    return json.loads((tmp / "report.json").read_text(encoding="utf-8"))
