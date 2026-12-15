"""Pre-route analog chains in line, before the autorouter (run with KiCad's Python):

    pcb-pipeline route-inline [--kicad kicad] [--spec design/spec.yaml] [--local 20]

User rule, FRONT_BOARD 2026-12-15: an analog signal goes through its filter, then to the ADC. The
autorouter connects the pads of a net by the shortest tree, so the filter capacitor (or the ESD
clamp, the pull-down, the test point) hangs on a branch of the line: an antenna, the filter no
longer sits between the line and the converter input. Freerouting cannot be told the order.

So, for every net of a spec net class with `analog: true`:
- the pads are put in signal order: the connector pin first (else the pad farthest from the IC
  pins), then the nearest pad each time, IC pins last; the "shunt" parts (one pad, or two pads with
  the other on a ground or a rail of a power class: filter capacitor, ESD clamp, pull-down, test
  point) are thus visited on the way;
- the chain is routed pad centre to pad centre on the top layer by an A* search on a 0.05 mm grid,
  8 directions, turns of 45 degrees only (no 90 degree bend), clear of every other-net pad, track,
  via, copper zone and track keepout by the class clearance, then locked, so the autorouter keeps it;
  a hop with no path on the top layer is searched on both layers with vias (0.1 mm grid for a hop
  over 20 mm), vias kept out of pads, rule areas and other vias (hole to hole);
- the whole chain is routed (`--local` limits it to the pads within that distance of the chain so
  far); a hop over 20 mm that finds no path on the top layer (it would have to cross a power pour) is
  left to the autorouter and listed: place the shunt part on the side of that hop, so the autorouter
  joins it there;
- a net without a shunt part is left to the autorouter; tracks already on a routed net are replaced.
Re-run after any placement change, before the autorouter. The report lists the nets routed, the
nets skipped and why, and the hops that found no path (move the parts apart, then re-run).
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

SCRIPT = r'''
import fnmatch, heapq, json, math, sys
import pcbnew
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
b = pcbnew.LoadBoard(cfg["pcb"])
mm, to = pcbnew.FromMM, pcbnew.ToMM
G = cfg["grid"]
LAYER = pcbnew.F_Cu
rails = set(cfg["rails"])
rep = {"routed": [], "skipped": [], "failed": [], "tracks": 0, "vias": 0}
names = [str(n) for n in b.GetNetsByName().keys()]

def is_rail(net):
    n = net.lstrip("/").upper()
    return n.endswith("GND") or net in rails or net.lstrip("/") in {r.lstrip("/") for r in rails}

def pad_ref(p):
    return p.GetParentFootprint().GetReference() + "." + p.GetNumber()

def kind(p):
    f = p.GetParentFootprint()
    ref = f.GetReference()
    pads = list(f.Pads())
    if ref.startswith("J") or ref.startswith("P"):
        return "connector"
    if ref.startswith("U"):
        return "ic"
    if len(pads) == 1:
        return "shunt"
    if len(pads) == 2:
        other = [q for q in pads if q.GetNumber() != p.GetNumber()][0]
        if is_rail(other.GetNetname()):
            return "shunt"
    return "through"

def xy(p):
    q = p.GetPosition()
    return (to(q.x), to(q.y))

def dist(a, c):
    return math.hypot(a[0] - c[0], a[1] - c[1])

def mst(points):
    if len(points) < 2:
        return 0.0
    inT, tot = {0}, 0.0
    while len(inT) < len(points):
        d, j = min((dist(points[i], points[k]), k) for i in inT for k in range(len(points)) if k not in inT)
        tot += d
        inT.add(j)
    return tot

def order(pads):
    """Signal order: connector first (else farthest from the ICs), nearest next, IC pins last."""
    ics = [p for p in pads if kind(p) == "ic"]
    rest = [p for p in pads if kind(p) != "ic"]
    con = [p for p in rest if kind(p) == "connector"]
    thr = [p for p in rest if kind(p) == "through"] or rest
    if con:
        start = con[0]
    elif ics:
        start = max(thr, key=lambda p: min(dist(xy(p), xy(i)) for i in ics)) if rest else ics[0]
    else:
        start = max(thr, key=lambda p: sum(dist(xy(p), xy(q)) for q in pads))
    seq, left = [start], [p for p in pads if p is not start]
    # shunts first (nearest each time), then the series parts, the IC pins last: every shunt between two
    # series elements (a divider node: top resistor -> pull-down -> filter resistor)
    for group in ([p for p in left if kind(p) == "shunt"], [p for p in left if kind(p) in ("through", "connector")],
                  [p for p in left if kind(p) == "ic"]):
        while group:
            nxt = min(group, key=lambda p: dist(xy(seq[-1]), xy(p)))
            seq.append(nxt)
            group.remove(nxt)
    return seq

def seg_d(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
    return math.hypot(px - ax - t * dx, py - ay - t * dy)

def route(net, pa, pb, w, clr, margin, layers=(pcbnew.F_Cu,), grid=None, own=()):
    """A* from pad pa centre to pad pb centre on one or two copper layers (vias between them).
    Returns a list of runs [(layer, [points mm])] and a list of via positions, or None."""
    g0 = grid or G
    (ax, ay), (bx, by) = xy(pa), xy(pb)
    x0, y0 = min(ax, bx) - margin, min(ay, by) - margin
    x1, y1 = max(ax, bx) + margin, max(ay, by) + margin
    x0 = ax - math.ceil((ax - x0) / g0) * g0               # grid aligned on the start pad centre
    y0 = ay - math.ceil((ay - y0) / g0) * g0
    NX, NY = int((x1 - x0) / g0) + 2, int((y1 - y0) / g0) + 2
    NL = len(layers)
    blk = [bytearray(NX * NY) for _ in layers]
    vblk = bytearray(NX * NY)                              # no via there (any layer obstacle within reach)
    VR = cfg["via_d"] / 2
    def mark_rect(arr, l, t, r, bt, d):
        i0, i1 = max(0, int((l - d - x0) / g0)), min(NX - 1, int((r + d - x0) / g0) + 1)
        j0, j1 = max(0, int((t - d - y0) / g0)), min(NY - 1, int((bt + d - y0) / g0) + 1)
        for j in range(j0, j1 + 1):
            cy = y0 + j * g0
            ddy = max(t - cy, 0.0, cy - bt)
            for i in range(i0, i1 + 1):
                cx = x0 + i * g0
                if math.hypot(max(l - cx, 0.0, cx - r), ddy) < d:
                    arr[j * NX + i] = 1
    def mark_seg(arr, sx, sy, ex, ey, d):
        i0, i1 = max(0, int((min(sx, ex) - d - x0) / g0)), min(NX - 1, int((max(sx, ex) + d - x0) / g0) + 1)
        j0, j1 = max(0, int((min(sy, ey) - d - y0) / g0)), min(NY - 1, int((max(sy, ey) + d - y0) / g0) + 1)
        for j in range(j0, j1 + 1):
            for i in range(i0, i1 + 1):
                if seg_d(x0 + i * g0, y0 + j * g0, sx, sy, ex, ey) < d:
                    arr[j * NX + i] = 1
    def mark_poly(arr, poly, d):
        bb = poly.BBox()
        l, t, r, bt = to(bb.GetLeft()) - d, to(bb.GetTop()) - d, to(bb.GetRight()) + d, to(bb.GetBottom()) + d
        if r < x0 or l > x1 or bt < y0 or t > y1:
            return
        i0, i1 = max(0, int((l - x0) / g0)), min(NX - 1, int((r - x0) / g0) + 1)
        j0, j1 = max(0, int((t - y0) / g0)), min(NY - 1, int((bt - y0) / g0) + 1)
        for j in range(j0, j1 + 1):
            for i in range(i0, i1 + 1):
                if poly.Collide(pcbnew.VECTOR2I(mm(x0 + i * g0), mm(y0 + j * g0)), mm(d)):
                    arr[j * NX + i] = 1
    half = w / 2
    bbw = (x0 - 2, y0 - 2, x1 + 2, y1 + 2)
    def inwin(l, t, r, bt):
        return not (r < bbw[0] or l > bbw[2] or bt < bbw[1] or t > bbw[3])
    for f in b.GetFootprints():
        for p in f.Pads():
            r_ = p.GetBoundingBox()
            l, t, r, bt = to(r_.GetLeft()), to(r_.GetTop()), to(r_.GetRight()), to(r_.GetBottom())
            if not inwin(l, t, r, bt):
                continue
            npth = p.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH
            if p.GetNetname() != net or npth:
                for k, lay in enumerate(layers):
                    if p.IsOnLayer(lay) or npth:
                        mark_rect(blk[k], l, t, r, bt, clr + half)
                mark_rect(vblk, l, t, r, bt, clr + VR)
            else:
                mark_rect(vblk, l, t, r, bt, VR)              # no via in a pad of the net either
    for t_ in b.Tracks():
        if t_.GetClass() == "PCB_VIA":
            q = t_.GetPosition()
            cx, cy, rr = to(q.x), to(q.y), to(t_.GetWidth(pcbnew.F_Cu)) / 2
            if not inwin(cx - rr, cy - rr, cx + rr, cy + rr):
                continue
            if t_.GetNetname() != net:
                for k in range(NL):
                    mark_rect(blk[k], cx - rr, cy - rr, cx + rr, cy + rr, clr + half)
            mark_rect(vblk, cx - rr, cy - rr, cx + rr, cy + rr, max(clr, cfg["hole_to_hole"]) + VR)
            continue
        if t_.GetNetname() == net:
            continue
        s, e = t_.GetStart(), t_.GetEnd()
        sx, sy, ex, ey = to(s.x), to(s.y), to(e.x), to(e.y)
        tw = to(t_.GetWidth()) / 2
        if not inwin(min(sx, ex) - tw, min(sy, ey) - tw, max(sx, ex) + tw, max(sy, ey) + tw):
            continue
        for k, lay in enumerate(layers):
            if t_.GetLayer() == lay:
                mark_seg(blk[k], sx, sy, ex, ey, clr + half + tw)
        if t_.GetLayer() in (pcbnew.F_Cu, pcbnew.B_Cu):
            mark_seg(vblk, sx, sy, ex, ey, clr + VR + tw)
    for z in b.Zones():
        for k, lay in enumerate(layers):
            if not z.IsOnLayer(lay):
                continue
            if z.GetIsRuleArea():
                if z.GetDoNotAllowTracks():
                    mark_poly(blk[k], z.Outline(), half)
                if z.GetDoNotAllowVias():
                    mark_poly(vblk, z.Outline(), VR)
            elif z.GetNetname() != net and not z.GetNetname().upper().endswith("GND"):
                zc = max(clr, to(z.GetLocalClearance() or 0))   # a pour may ask more than the class
                mark_poly(blk[k], z.Outline(), zc + half)  # pours of other nets (the GND pour yields)
                mark_poly(vblk, z.Outline(), zc + VR)
    ebb = b.GetBoardEdgesBoundingBox()
    e0, e1 = to(ebb.GetLeft()) + cfg["edge"] + half, to(ebb.GetRight()) - cfg["edge"] - half
    f0, f1 = to(ebb.GetTop()) + cfg["edge"] + half, to(ebb.GetBottom()) - cfg["edge"] - half
    for j in range(NY):
        for i in range(NX):
            cx, cy = x0 + i * g0, y0 + j * g0
            if not (e0 <= cx <= e1 and f0 <= cy <= f1):
                for k in range(NL):
                    blk[k][j * NX + i] = 1
                vblk[j * NX + i] = 1
    # the earlier hops of this chain are obstacles too: the line leaves a pad on another side than it
    # came in (a U-turn on a test point would leave it on a stub)
    for lay, sx, sy, ex, ey, tw in own:
        for k, l_ in enumerate(layers):
            if l_ == lay:
                mark_seg(blk[k], sx, sy, ex, ey, clr + half + tw)
    # own end pads are free on their layers (start and goal inside them)
    def free_pad(p):
        r_ = p.GetBoundingBox()
        l, t, r, bt = to(r_.GetLeft()), to(r_.GetTop()), to(r_.GetRight()), to(r_.GetBottom())
        for j in range(max(0, int((t - y0) / g0)), min(NY - 1, int((bt - y0) / g0) + 1) + 1):
            for i in range(max(0, int((l - x0) / g0)), min(NX - 1, int((r - x0) / g0) + 1) + 1):
                cx, cy = x0 + i * g0, y0 + j * g0
                if l <= cx <= r and t <= cy <= bt:
                    for k, lay in enumerate(layers):
                        if p.IsOnLayer(lay):
                            blk[k][j * NX + i] = 0
    free_pad(pa)
    free_pad(pb)
    si, sj = int(round((ax - x0) / g0)), int(round((ay - y0) / g0))
    gi, gj = int(round((bx - x0) / g0)), int(round((by - y0) / g0))
    goal_layers = {k for k, lay in enumerate(layers) if pb.IsOnLayer(lay)}
    D = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]
    SQ = math.sqrt(2)
    TURN = cfg["turn_cost"] / g0
    VIA = cfg["via_cost"] / g0
    N = NX * NY
    def h(i, j):
        dx, dy = abs(i - gi), abs(j - gj)
        return max(dx, dy) + (SQ - 1) * min(dx, dy)
    best, prev = {}, {}
    heap = []
    for k, lay in enumerate(layers):
        if pa.IsOnLayer(lay):
            st = (k * N + si + sj * NX) * 9
            best[st] = 0.0
            heapq.heappush(heap, (h(si, sj), 0.0, k, si + sj * NX, -1))
    goal_state = None
    while heap:
        f_, g_, k, idx, d = heapq.heappop(heap)
        key = (k * N + idx) * 9 + d + 1
        if best.get(key, 1e18) < g_ - 1e-9:
            continue
        i, j = idx % NX, idx // NX
        if i == gi and j == gj and k in goal_layers:
            goal_state = key
            break
        bk = blk[k]
        for nd in (range(8) if d < 0 else (d, (d + 1) % 8, (d - 1) % 8)):
            di, dj = D[nd]
            ni, nj = i + di, j + dj
            if not (0 <= ni < NX and 0 <= nj < NY):
                continue
            nidx = ni + nj * NX
            if bk[nidx]:
                continue
            if di and dj and (bk[i + (j + dj) * NX] and bk[(i + di) + j * NX]):
                continue                                   # no squeeze between two blocked cells
            ng = g_ + (SQ if di and dj else 1.0) + (TURN if d >= 0 and nd != d else 0.0)
            nkey = (k * N + nidx) * 9 + nd + 1
            if ng < best.get(nkey, 1e18) - 1e-9:
                best[nkey] = ng
                prev[nkey] = key
                heapq.heappush(heap, (ng + h(ni, nj), ng, k, nidx, nd))
        if NL > 1 and not vblk[idx]:                       # via to the other layer, any direction after it
            for k2 in range(NL):
                if k2 == k or blk[k2][idx]:
                    continue
                ng = g_ + VIA
                nkey = (k2 * N + idx) * 9
                if ng < best.get(nkey, 1e18) - 1e-9:
                    best[nkey] = ng
                    prev[nkey] = key
                    heapq.heappush(heap, (ng + h(i, j), ng, k2, idx, -1))
    if goal_state is None:
        return None
    states = []
    s_ = goal_state
    while s_ is not None:
        states.append(s_ // 9)
        s_ = prev.get(s_)
    states.reverse()
    runs, vias, cur = [], [], None
    for st in states:
        k, c = st // N, st % N
        pt = (x0 + (c % NX) * g0, y0 + (c // NX) * g0)
        if cur is None or cur[0] != k:
            if cur is not None:
                vias.append(pt)
                runs.append(cur)
            cur = (k, [pt])
        else:
            cur[1].append(pt)
    runs.append(cur)
    out = []
    for k, pts in runs:
        simp = [pts[0]]
        for a, c, e in zip(pts, pts[1:], pts[2:]):
            if abs((c[0] - a[0]) * (e[1] - c[1]) - (c[1] - a[1]) * (e[0] - c[0])) > 1e-9:
                simp.append(c)
        if len(pts) > 1:
            simp.append(pts[-1])
        out.append((layers[k], simp))
    # the grid is aligned on the start pad centre; the line ends on the grid point nearest the goal pad
    # centre (inside the pad, connected): moving it onto the exact centre would leave a segment a little off
    # 45 degrees, which Freerouting in 45 degree mode cannot normalise (it loops, FRONT_BOARD B.5)
    out[0][1][0] = (ax, ay)
    return out, vias

class Anchor:
    """A ratsnest end that is not a pad: a track end or a via (route() needs position, layers, box, net)."""
    def __init__(self, x, y, layers, net):
        self.p, self.layers, self.net = pcbnew.VECTOR2I(mm(x), mm(y)), layers, net
    def GetPosition(self):
        return self.p
    def IsOnLayer(self, lay):
        return lay in self.layers
    def GetBoundingBox(self):
        return pcbnew.BOX2I(pcbnew.VECTOR2I(self.p.x - mm(0.01), self.p.y - mm(0.01)), pcbnew.VECTOR2L(mm(0.02), mm(0.02)))
    def GetNetname(self):
        return self.net
    def GetParentFootprint(self):
        return None

def anchor(net, x, y):
    q = pcbnew.VECTOR2I(mm(x), mm(y))
    for f in b.GetFootprints():
        for p in f.Pads():
            if p.GetNetname() == net and p.HitTest(q):
                return p
    best = None
    for t_ in b.Tracks():
        if t_.GetNetname() != net:
            continue
        if t_.GetClass() == "PCB_VIA":
            c = (to(t_.GetPosition().x), to(t_.GetPosition().y))
            lays = (pcbnew.F_Cu, pcbnew.B_Cu)
        else:
            c = min(((to(t_.GetStart().x), to(t_.GetStart().y)), (to(t_.GetEnd().x), to(t_.GetEnd().y))),
                    key=lambda e: dist(e, (x, y)))
            lays = (t_.GetLayer(),)
        d = dist(c, (x, y))
        if best is None or d < best[0]:
            best = (d, c, lays)
    if best and best[0] < 0.05:
        return Anchor(best[1][0], best[1][1], best[2], net)
    return None

classes = cfg["classes"]
todo = []
for cl in classes:
    for pat in cl["nets"]:
        for n in names:
            if (fnmatch.fnmatchcase(n, pat) or fnmatch.fnmatchcase(n.lstrip("/"), pat.lstrip("/"))) and n not in [t[0] for t in todo]:
                todo.append((n, cl))
pads_of = {}
for f in b.GetFootprints():
    for p in f.Pads():
        pads_of.setdefault(p.GetNetname(), []).append(p)
plans = []
for net, cl in todo:
    pads = [p for p in pads_of.get(net, []) if p.IsOnLayer(LAYER) or p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH]
    if len(pads) < 3:
        rep["skipped"].append(f"{net}: {len(pads)} pads")
        continue
    if not any(kind(p) == "shunt" for p in pads):
        rep["skipped"].append(f"{net}: no shunt part")
        continue
    seq = order(pads)
    for cand in (seq, seq[::-1]):          # the shunts may sit at the far end (IC output with its test point)
        local = [cand[0]]
        for p in cand[1:]:
            if min(dist(xy(p), xy(q)) for q in local) <= cfg["local"]:
                local.append(p)
            else:
                break
        if len(local) >= 2 and any(kind(p) == "shunt" for p in local):
            seq = cand
            break
    if len(local) < 2 or not any(kind(p) == "shunt" for p in local):
        rep["skipped"].append(f"{net}: shunt parts not near the start ({' '.join(pad_ref(p) for p in seq)})")
        continue
    plans.append((net, cl, local, seq))

def clear_net(net):
    for t_ in list(b.Tracks()):
        if t_.GetNetname() == net:
            b.Delete(t_)

def add(net, res, w, own):
    runs, vias = res
    n = 0
    for lay, pts in runs:
        for (sx, sy), (ex, ey) in zip(pts, pts[1:]):
            own.append((lay, sx, sy, ex, ey, w / 2))
            t_ = pcbnew.PCB_TRACK(b)
            t_.SetStart(pcbnew.VECTOR2I(mm(sx), mm(sy)))
            t_.SetEnd(pcbnew.VECTOR2I(mm(ex), mm(ey)))
            t_.SetWidth(mm(w))
            t_.SetLayer(lay)
            t_.SetNet(b.FindNet(net))
            t_.SetLocked(True)
            b.Add(t_)
            n += 1
    for vx, vy in vias:
        v = pcbnew.PCB_VIA(b)
        v.SetPosition(pcbnew.VECTOR2I(mm(vx), mm(vy)))
        v.SetWidth(mm(cfg["via_d"]))
        v.SetDrill(mm(cfg["via_drill"]))
        v.SetNet(b.FindNet(net))
        v.SetLocked(True)
        b.Add(v)
        rep["vias"] += 1
    return n

if cfg.get("gaps") is not None:
    # ---- route-gaps: close the connections the autorouter left open (from the DRC unconnected list)
    rep.update({"closed": [], "open": []})
    for g in cfg["gaps"]:
        net, (x1, y1), (x2, y2) = g["net"], g["a"], g["b"]
        pa, pb = anchor(net, x1, y1), anchor(net, x2, y2)
        w, clr = g["w"], max(g["clr"], cfg["min_clearance"])
        res = None
        if pa is not None and pb is not None:
            d_ = dist(xy(pa), xy(pb))
            for margin in (2.0, 5.0, 10.0):
                res = route(net, pa, pb, w, clr, margin, (pcbnew.F_Cu, pcbnew.B_Cu), grid=G if d_ <= 20 else 2 * G)
                if res:
                    break
        tag = f"{net}: ({x1:.1f}, {y1:.1f}) -> ({x2:.1f}, {y2:.1f})"
        if res:
            before = {t_.m_Uuid.AsString() for t_ in b.Tracks()}
            add(net, res, w, [])
            for t_ in b.Tracks():                       # gap tracks are ordinary tracks, not locked
                if t_.m_Uuid.AsString() not in before:
                    t_.SetLocked(False)
            rep["closed"].append(tag)
        else:
            rep["open"].append(tag + ("" if pa is not None and pb is not None else " (end not found)"))
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    pcbnew.SaveBoard(cfg["pcb"], b)
    json.dump(rep, open(cfg["report"], "w", encoding="utf-8"))
    sys.exit(0)

# shortest chains first (the fan of a converter is routed from the inside out), failed nets retried first
plans.sort(key=lambda x: mst([xy(p) for p in x[2]]))
for attempt in range(3):
    failed, left_hops = [], []
    rep["vias"] = 0
    for net, cl, local, seq in plans:
        clear_net(net)
    for net, cl, local, seq in plans:
        w = cl.get("track_width_mm", 0.2)
        clr = max(cl.get("clearance_mm", 0.2), cfg["min_clearance"])
        ok, segs, own = True, [], []
        for pa, pb in zip(local, local[1:]):
            pts = None
            for margin in (1.5, 3.0, 6.0):
                pts = route(net, pa, pb, w, clr, margin, own=own)
                if pts:
                    break
            if not pts:                                     # both layers, vias between them
                for margin in (3.0, 8.0):
                    pts = route(net, pa, pb, w, clr, margin, (pcbnew.F_Cu, pcbnew.B_Cu),
                                grid=G if dist(xy(pa), xy(pb)) <= cfg["hop_fallback"] else 2 * G, own=own)
                    if pts:
                        break
            if not pts and dist(xy(pa), xy(pb)) > cfg["hop_fallback"]:
                left_hops.append(f"{net}: {pad_ref(pa)} -> {pad_ref(pb)}")   # long hop: other layer, autorouter
                continue
            if not pts:
                ok = False
                failed.append((net, f"{pad_ref(pa)} -> {pad_ref(pb)}"))
                break
            segs.append(add(net, pts, w, own))
        if not ok:
            clear_net(net)
    if not failed:
        break
    bad = {f[0] for f in failed}
    plans.sort(key=lambda x: x[0] not in bad)
rep["failed"] = [f"{n}: no path {h}" for n, h in failed]
rep["left"] = left_hops
for net, cl, local, seq in plans:
    if net not in {f[0] for f in failed}:
        rep["routed"].append(f"{net}: {' -> '.join(pad_ref(p) for p in local)}"
                             + (f" (then {' '.join(pad_ref(p) for p in seq[len(local):])} left to the autorouter)" if len(local) < len(seq) else ""))
rep["tracks"] = sum(1 for t_ in b.Tracks() if t_.IsLocked() and t_.GetNetname() in {p[0] for p in plans})
pcbnew.ZONE_FILLER(b).Fill(b.Zones())                   # the pours yield to the new lines (DRC reads the fill)
pcbnew.SaveBoard(cfg["pcb"], b)
json.dump(rep, open(cfg["report"], "w", encoding="utf-8"))
'''


def analog_classes(spec: dict) -> list[dict]:
    return [nc for nc in spec.get("design_rules", {}).get("net_classes", []) if nc.get("analog")]


def run_route_inline(kdir: Path, name: str, spec: dict, kicad_python: str, local_mm: float = 1000.0,
                     grid_mm: float = 0.05) -> dict:
    """Route the analog chains of <kdir>/<name>.kicad_pcb in line (see the module doc); return the report."""
    dr = spec.get("design_rules", {})
    mf = dr.get("manufacturer", {}) or {}
    rails = [n for nc in dr.get("net_classes", []) if nc.get("name", "").lower() == "power" for n in nc.get("nets", [])]
    rails += [r.get("net") for r in spec.get("power", {}).get("rails", []) if isinstance(r, dict) and r.get("net")]
    tmp = Path(tempfile.mkdtemp(prefix="pcbpipe_inline_"))
    cfg = {"pcb": str(kdir / f"{name}.kicad_pcb"), "classes": analog_classes(spec), "rails": rails,
           "local": local_mm, "grid": grid_mm, "hop_fallback": 20.0, "via_cost": 2.0,
           "via_d": max(0.6, mf.get("min_via_diameter_mm", 0.6)), "via_drill": max(0.3, mf.get("min_via_drill_mm", 0.3)),
           "hole_to_hole": mf.get("min_hole_to_hole_mm", 0.5), "turn_cost": 0.4, "edge": mf.get("copper_edge_mm", 0.3),
           "min_clearance": mf.get("min_clearance_mm", 0.127), "report": str(tmp / "report.json")}
    (tmp / "cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
    (tmp / "inline.py").write_text(SCRIPT, encoding="utf-8")
    r = subprocess.run([kicad_python, str(tmp / "inline.py"), str(tmp / "cfg.json")], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"route-inline failed:\n{r.stderr[-2000:]}")
    return json.loads((tmp / "report.json").read_text(encoding="utf-8"))


def run_route_gaps(kdir: Path, name: str, spec: dict, kicad_python: str, kicad_cli: str, out: Path) -> dict:
    """Close the connections the autorouter left open: KiCad DRC lists them (net, both ends); each is
    routed by the same A* (both layers, 45 degrees, class width and clearance); returns the report."""
    import fnmatch
    from .layout_draft import run_drc

    dr = spec.get("design_rules", {})
    mf = dr.get("manufacturer", {}) or {}
    pcb = kdir / f"{name}.kicad_pcb"
    out.mkdir(parents=True, exist_ok=True)
    report = run_drc(pcb, kicad_cli, out / "drc_gaps.json")

    def cls(net):
        for nc in dr.get("net_classes", []):
            if nc.get("name") == "Default":
                continue
            if any(fnmatch.fnmatchcase(net, q) or fnmatch.fnmatchcase(net.lstrip("/"), q.lstrip("/")) for q in nc.get("nets", [])):
                return nc
        return next((nc for nc in dr.get("net_classes", []) if nc.get("name") == "Default"), {})
    gaps = []
    for u in report.get("unconnected_items", []):
        items = u.get("items", [])
        if len(items) != 2 or any(i["description"].startswith("Zone") for i in items):
            continue                                       # zone islands: layout-post joins them
        d = items[0]["description"]
        net = d[d.index("[") + 1:d.index("]")] if "[" in d else ""
        nc = cls(net)
        gaps.append({"net": net, "a": [items[0]["pos"]["x"], items[0]["pos"]["y"]],
                     "b": [items[1]["pos"]["x"], items[1]["pos"]["y"]],
                     "w": nc.get("track_width_mm", 0.25), "clr": nc.get("clearance_mm", 0.2)})
    tmp = Path(tempfile.mkdtemp(prefix="pcbpipe_gaps_"))
    cfg = {"pcb": str(pcb), "classes": [], "rails": [], "local": 0, "grid": 0.05, "hop_fallback": 20.0,
           "via_cost": 2.0, "via_d": max(0.6, mf.get("min_via_diameter_mm", 0.6)),
           "via_drill": max(0.3, mf.get("min_via_drill_mm", 0.3)), "hole_to_hole": mf.get("min_hole_to_hole_mm", 0.5),
           "turn_cost": 0.4, "edge": mf.get("copper_edge_mm", 0.3), "min_clearance": mf.get("min_clearance_mm", 0.127),
           "gaps": gaps, "report": str(tmp / "report.json")}
    (tmp / "cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
    (tmp / "gaps.py").write_text(SCRIPT, encoding="utf-8")
    r = subprocess.run([kicad_python, str(tmp / "gaps.py"), str(tmp / "cfg.json")], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("route-gaps failed:\n" + r.stderr[-2000:])
    return json.loads((tmp / "report.json").read_text(encoding="utf-8"))
