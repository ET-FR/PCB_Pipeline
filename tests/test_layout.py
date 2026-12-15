"""Phase 3: board creation from a drafted schematic, rules export, layout checks."""

import json
import re
import shutil
from pathlib import Path

import pytest

from pcb_pipeline import layout_check as lc
from pcb_pipeline import layout_draft as ld
from pcb_pipeline import schematic_draft as sd
from pcb_pipeline.findings import Findings
from pcb_pipeline.layout_draft import Comp

KICAD_CLI = shutil.which("kicad-cli") or next(
    (str(p) for p in Path("C:/Program Files/KiCad").glob("*/bin/kicad-cli.exe")), None)

SPEC = {
    "mechanical": {"outline": {"width_mm": 60, "height_mm": 40}, "thickness_mm": 1.6,
                   "mounting_holes": [{"x_mm": 4, "y_mm": 4, "diameter_mm": 3.2, "plated": False}],
                   "stackup": {"layers": 2}},
    "design_rules": {"manufacturer": {"min_track_mm": 0.16, "min_clearance_mm": 0.16, "min_drill_mm": 0.3},
                     "net_classes": [{"name": "Pump", "nets": ["/PUMP_SW", "PUMP_GND"], "track_width_mm": 4.0,
                                      "clearance_mm": 0.3, "max_current_a": 15},
                                     {"name": "Default", "nets": ["*"], "track_width_mm": 0.25,
                                      "clearance_mm": 0.2}]},
}


def test_net_settings_match_board_names():
    ns = ld.net_settings(SPEC, ["/PUMP_SW", "PUMP_GND", "/OTHER"])
    assert [c["name"] for c in ns["classes"]] == ["Pump", "Default"]
    assert {p["pattern"] for p in ns["netclass_patterns"]} == {"/PUMP_SW", "PUMP_GND"}


def test_dru_has_hole_keepout_and_no_width_minimum(tmp_path):
    ld.write_dru(tmp_path / "x.kicad_dru", SPEC)
    t = (tmp_path / "x.kicad_dru").read_text()
    assert "hole_clearance (min 2mm)" in t and "memberOfFootprint('H*')" in t
    assert "track_width" not in t              # class widths are defaults (Kelvin pairs stay thin)


def test_cluster_positions_do_not_overlap():
    items = [(f"R{i}", "a" if i < 5 else "b", (-1, -0.5, 1, 0.5)) for i in range(10)]
    pos = ld.cluster_positions(items, width=20)
    boxes = [(x - 1, y - 0.5, x + 1, y + 0.5) for x, y in pos.values()]
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            assert not (a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3])


def _pad(x, y, net, r=0.5):
    return {"x": x, "y": y, "net": net, "r": r}


def _board(cap_x, esd_x, tracks=()):
    return {"outline": [0, 0, 60, 40], "tracks": list(tracks), "footprints": {
        "U1": {"x": 10, "y": 10, "value": "IC", "pads": {"1": [_pad(10, 10, "+5V")], "2": [_pad(10, 12, "GND")]}},
        "C1": {"x": cap_x, "y": 10, "value": "100n", "pads": {"1": [_pad(cap_x, 10, "+5V")],
                                                           "2": [_pad(cap_x, 11, "GND")]}},
        "J1": {"x": 50, "y": 30, "value": "J", "pads": {"1": [_pad(50, 30, "/SIG")]}},
        "D1": {"x": esd_x, "y": 30, "value": "ESD5Z5.0", "pads": {"1": [_pad(esd_x, 30, "/SIG")],
                                                               "2": [_pad(esd_x, 31, "GND")]}}}}


COMPS = {"U1": Comp("U1", "IC", "", "/1", {}, {"1": "+5V", "2": "GND"}),
         "C1": Comp("C1", "100n", "", "/2", {}, {"1": "+5V", "2": "GND"}),
         "J1": Comp("J1", "J", "", "/3", {}, {"1": "/SIG"}),
         "D1": Comp("D1", "ESD5Z5.0", "", "/4", {"MPN": "ESD5Z5.0T1G"}, {"1": "/SIG", "2": "GND"})}
PINTYPES = {("U1", "1"): "power_in", ("U1", "2"): "power_in"}
BLOCKS = {"U1": "blk", "C1": "blk"}


def _rules(board):
    f = Findings("t")
    lc.check_layout(board, COMPS, PINTYPES, BLOCKS, SPEC, f)
    return {e["rule_id"] for x in f.items for e in x["evidence"]}


def test_decoupling_and_esd_distance():
    assert _rules(_board(cap_x=12, esd_x=48)) == set()
    assert _rules(_board(cap_x=30, esd_x=20)) == {"LAY-DECOUPLING", "LAY-ESD"}


def test_current_path_width_skips_sense_lines():
    thin_power = {"net": "/PUMP_SW", "w": 1.0, "cls": "Pump", "layer": "F.Cu", "a": [30, 20], "b": [40, 20]}
    sense = {"net": "PUMP_GND", "w": 0.25, "cls": "Pump", "layer": "F.Cu", "a": [30, 25], "b": [10, 12]}
    board = _board(12, 48, [thin_power, sense])
    board["footprints"]["U1"]["pads"]["2"][0]["net"] = "PUMP_GND"     # sense line ends on the IC pin
    assert _rules(board) == {"LAY-WIDTH"}
    f = Findings("t")
    lc.check_layout(board, COMPS, PINTYPES, BLOCKS, SPEC, f)
    assert [x["nets"] for x in f.items] == [["/PUMP_SW"]]


@pytest.mark.skipif(not KICAD_CLI, reason="KiCad not installed")
def test_layout_init_from_drafted_schematic(tmp_path):
    prj = sd.Project(tmp_path, "B", power_nets={"GND": "power:GND", "+5V": "power:+5V"}, paper="A4")
    s = prj.page()
    s.block("Load")
    s.part("Device:R", "R1", "1k", (101.6, 60.96), "Resistor_SMD:R_0603_1608Metric", mpn="X")
    s.part("Device:C", "C1", "100n", (114.3, 60.96), "Capacitor_SMD:C_0603_1608Metric", mpn="Y")
    s.pins("R1", {"1": "+5V", "2": "GND"})
    s.pins("C1", {"1": "+5V", "2": "GND"})
    prj.save()
    pro_file = tmp_path / "B.kicad_pro"
    pro0 = json.loads(pro_file.read_text()) if pro_file.exists() else {"meta": {"version": 3}}
    pro0["text_variables"] = {"REV": "A"}                            # a user project setting
    pro_file.write_text(json.dumps(pro0))
    pcb = ld.layout_init(tmp_path, "B", SPEC, KICAD_CLI)
    assert pcb.exists()
    with pytest.raises(FileExistsError):
        ld.layout_init(tmp_path, "B", SPEC, KICAD_CLI)              # never overwrites the user's board
    rep = ld.run_drc(pcb, KICAD_CLI, tmp_path / "drc.json")
    counts = ld.drc_summary(rep)
    assert set(counts) <= {"unconnected_items"}, counts           # schematic parity clean, holes board-only
    pro = json.loads((tmp_path / "B.kicad_pro").read_text())
    assert pro["net_settings"]["classes"][0]["name"] == "Pump"
    assert pro["text_variables"] == {"REV": "A"}                     # kept although pcbnew rewrote the file
    assert ld.schematic_blocks(tmp_path / "B.kicad_sch") == {"R1": "Load", "C1": "Load"}


def test_current_path_width_skips_small_part_branches():
    to_tp = {"net": "/PUMP_SW", "w": 0.5, "cls": "Pump", "layer": "F.Cu", "a": [30, 20], "b": [45, 20]}
    board = _board(12, 48, [to_tp])
    board["footprints"]["TP1"] = {"x": 45, "y": 20, "value": "TP", "pads": {"1": [_pad(45, 20, "/PUMP_SW", 0.75)]}}
    assert _rules(board) == set()
    board["footprints"]["TP1"]["pads"]["1"][0]["r"] = 1.85                # a J3-size pad: real current path
    assert _rules(board) == {"LAY-WIDTH"}


def test_angle_rule_flags_90_degree_bends_and_square_zones():
    def seg(a, b_):
        return {"net": "/SIG", "w": 0.25, "cls": "Default", "layer": "F.Cu", "a": a, "b": b_}
    board = _board(12, 48, [seg([20, 20], [25, 20]), seg([25, 20], [25, 25])])        # 90 degree corner
    board["zones"] = [{"net": "GND", "layer": "B.Cu", "rule_area": False,
                       "pts": [[0, 0], [10, 0], [10, 10], [0, 10]]}]                  # square zone
    f = Findings("t")
    lc.check_angles(board, f)
    assert [x["title"] for x in f.items] == ["1 track bend(s) sharper than 45 degrees",
                                              "4 zone corner(s) sharper than 45 degrees"]
    ok = _board(12, 48, [seg([20, 20], [25, 20]), seg([25, 20], [27, 22]), seg([27, 22], [27, 25])])
    ok["zones"] = [{"net": "GND", "layer": "B.Cu", "rule_area": False,
                    "pts": [[1, 0], [9, 0], [10, 1], [10, 9], [9, 10], [1, 10], [0, 9], [0, 1]]}]
    f = Findings("t")
    lc.check_angles(ok, f)
    assert f.items == []


def test_silkscreen_rule_labels_title_logo():
    spec = {"project": {"name": "B", "revision": "A.1"},
            "connectors": [{"id": "j1", "silk_label": "PUMP"}],
            "mechanical": {"silkscreen": {"logo": "logo.png"}}}
    board = _board(12, 48)
    board["footprints"]["J1"]["courtyard"] = [48, 28, 52, 32]
    f = Findings("t")
    lc.check_silkscreen(board, spec, f)
    assert len(f.items) == 3                                       # label, title, logo all missing
    board["texts"] = [{"text": "PUMP", "box": [48, 32.5, 52, 34]}, {"text": "B Rev A.1", "box": [10, 30, 20, 32]}]
    board["outline"] = [0, 0, 60, 35]                              # J1 courtyard 3 mm from the bottom edge
    board["footprints"]["LOGO1"] = {"x": 0, "y": 0, "pads": {}, "value": "LOGO", "courtyard": [0, 0, 1, 1]}
    f = Findings("t")
    lc.check_silkscreen(board, spec, f)
    assert f.items == []


def test_logo_footprint_traces_dark_pixels(tmp_path):
    from PIL import Image
    from pcb_pipeline.silkscreen import logo_footprint
    im = Image.new("RGBA", (100, 40), (235, 245, 255, 255))
    for x in range(10, 30):
        for y in range(10, 30):
            im.putpixel((x, y), (20, 60, 160, 255))                # one dark square
    png = tmp_path / "logo.png"
    im.save(png)
    text = logo_footprint(png, 10.0, "LOGO_test")
    assert "(attr board_only" in text and text.count("fp_poly") == 1    # 20 identical rows merged
    xs = [float(v) for v in re.findall(r"\(xy ([-\d.]+) ", text)]
    assert abs((max(xs) - min(xs)) - 10.0) < 0.01                   # cropped to the logo, 10 mm wide


@pytest.mark.skipif(not KICAD_CLI, reason="KiCad not installed")
def test_outline_only_rounds_the_corners(tmp_path):
    import subprocess
    prj = sd.Project(tmp_path, "O", power_nets={"GND": "power:GND", "+5V": "power:+5V"}, paper="A4")
    s = prj.page()
    s.part("Device:R", "R1", "1k", (101.6, 60.96), "Resistor_SMD:R_0603_1608Metric", mpn="X")
    s.pins("R1", {"1": "+5V", "2": "GND"})
    prj.save()
    spec = json.loads(json.dumps(SPEC))
    ld.layout_init(tmp_path, "O", spec, KICAD_CLI)
    spec.setdefault("mechanical", {}).setdefault("outline", {}).update(width_mm=60, height_mm=40, corner_radius_mm=3)
    ld.update_outline(tmp_path, "O", spec, KICAD_CLI)
    text = (tmp_path / "O.kicad_pcb").read_text(encoding="utf-8")
    blocks = text.split("\n\t(gr_")[1:]
    edge = [b_.split("(layer", 1)[0][:8] for b_ in blocks if '(layer "Edge.Cuts")' in b_.split("(uuid", 1)[0]]
    assert sum(e.startswith("arc") for e in edge) == 4 and sum(e.startswith("line") for e in edge) == 4
    rep = ld.run_drc(tmp_path / "O.kicad_pcb", KICAD_CLI, tmp_path / "drc.json", parity=False)
    assert "invalid_outline" not in ld.drc_summary(rep)


def test_project_rules_drift_is_reported(tmp_path):
    spec = {"design_rules": {"net_classes": [{"name": "Pump", "nets": ["/PUMP_SW", "12V_PUMP"]}]}}
    pro = tmp_path / "B.kicad_pro"
    pro.write_text(json.dumps({"net_settings": {"netclass_patterns": [{"pattern": "/PUMP_SW", "netclass": "Pump"},
                                                                       {"pattern": "PUMP_GND", "netclass": "Pump"}]}}))
    f = Findings("t")
    lc.check_project_rules(pro, spec, f)
    assert [x["title"] for x in f.items] == ["project net classes differ from the spec (1 missing, 1 unknown)"]


@pytest.mark.skipif(not KICAD_CLI, reason="KiCad not installed")
def test_layout_post_cuts_a_90_degree_corner(tmp_path):
    import subprocess
    from pcb_pipeline.layout_post import run_layout_post
    prj = sd.Project(tmp_path, "P", power_nets={"GND": "power:GND", "+5V": "power:+5V"}, paper="A4")
    s = prj.page()
    s.part("Device:R", "R1", "1k", (101.6, 60.96), "Resistor_SMD:R_0603_1608Metric", mpn="X")
    s.pins("R1", {"1": "+5V", "2": "GND"})
    prj.save()
    pcb = ld.layout_init(tmp_path, "P", SPEC, KICAD_CLI)
    py = ld.kicad_python(KICAD_CLI)
    add = tmp_path / "add.py"
    add.write_text("import pcbnew, sys\nb = pcbnew.LoadBoard(sys.argv[1]); mm = pcbnew.FromMM\n"
                   "for (x0, y0), (x1, y1) in (((10, 10), (20, 10)), ((20, 10), (20, 20))):\n"
                   "    t = pcbnew.PCB_TRACK(b); t.SetStart(pcbnew.VECTOR2I(mm(x0), mm(y0)));"
                   " t.SetEnd(pcbnew.VECTOR2I(mm(x1), mm(y1))); t.SetWidth(mm(0.25)); t.SetLayer(pcbnew.F_Cu);"
                   " t.SetNet(b.FindNet('+5V')); b.Add(t)\n"
                   "pcbnew.SaveBoard(sys.argv[1], b)\n", encoding="utf-8")
    subprocess.run([py, str(add), str(pcb)], check=True, capture_output=True)
    rep = run_layout_post(tmp_path, "P", py)
    assert rep["corners"] == 1 and rep["corners_left"] == []
    board = lc.read_board(pcb, KICAD_CLI)
    f = Findings("t")
    lc.check_angles(board, f)
    assert f.items == []


def test_silkscreen_label_must_sit_between_connector_and_edge():
    spec = {"project": {"name": "B", "revision": "A"}, "connectors": [{"id": "j1", "silk_label": "PUMP"}]}
    board = _board(12, 48)
    board["outline"] = [0, 0, 60, 35]
    board["footprints"]["J1"]["courtyard"] = [48, 28, 52, 32]       # nearest edge: bottom (3 mm)
    board["texts"] = [{"text": "PUMP", "box": [48, 25, 52, 26.5]}, {"text": "B Rev A", "box": [0, 0, 5, 1]}]
    f = Findings("t")
    lc.check_silkscreen(board, spec, f)
    assert len(f.items) == 1 and "bottom edge" in f.items[0]["evidence"][0]["summary"]


def _analog_board(cap_on_path: bool):
    """R1.2 -> C1.1 -> U1.1 on net /A; C1.2 on GND. With cap_on_path the track goes through C1.1."""
    pad = lambda x, y, net: [{"x": x, "y": y, "net": net, "r": 0.4}]
    fps = {"R1": {"x": 0, "y": 0, "pads": {"1": pad(0, 0, "/IN"), "2": pad(2, 0, "/A")}, "courtyard": [-1, -1, 3, 1]},
           "C1": {"x": 4, "y": 0, "pads": {"1": pad(4, 0, "/A"), "2": pad(4, 2, "GND")}, "courtyard": [3, -1, 5, 3]},
           "U1": {"x": 8, "y": 0, "pads": {"1": pad(8, 0, "/A"), "2": pad(8, 1, "GND")}, "courtyard": [7, -1, 9, 2]}}
    if cap_on_path:
        tracks = [{"net": "/A", "a": [2, 0], "b": [4, 0], "w": 0.2, "layer": "F.Cu", "cls": "Analog"},
                  {"net": "/A", "a": [4, 0], "b": [8, 0], "w": 0.2, "layer": "F.Cu", "cls": "Analog"}]
    else:
        tracks = [{"net": "/A", "a": [2, 0], "b": [3, -1], "w": 0.2, "layer": "F.Cu", "cls": "Analog"},
                  {"net": "/A", "a": [3, -1], "b": [8, -1], "w": 0.2, "layer": "F.Cu", "cls": "Analog"},
                  {"net": "/A", "a": [8, -1], "b": [8, 0], "w": 0.2, "layer": "F.Cu", "cls": "Analog"},
                  {"net": "/A", "a": [4, -1], "b": [4, 0], "w": 0.2, "layer": "F.Cu", "cls": "Analog"}]
    return {"outline": [-5, -5, 20, 10], "footprints": fps, "tracks": tracks, "vias": [], "zones": [], "texts": []}


ANALOG_SPEC = {"design_rules": {"net_classes": [{"name": "Analog", "analog": True, "nets": ["/A", "/IN"]}]}}


def test_analog_filter_cap_on_a_branch_is_major():
    f = Findings("t")
    lc.check_analog(_analog_board(False), ANALOG_SPEC, f)
    assert len(f.items) == 1 and f.items[0]["severity"] == "major" and "C1 on /A" in f.items[0]["evidence"][0]["summary"]


def test_analog_filter_cap_in_line_passes():
    f = Findings("t")
    lc.check_analog(_analog_board(True), ANALOG_SPEC, f)
    assert f.items == []


def test_analog_buffer_far_from_connector_is_major():
    pad = lambda x, y, net: [{"x": x, "y": y, "net": net, "r": 0.4}]
    board = {"outline": [0, 0, 100, 100], "tracks": [], "vias": [], "zones": [], "texts": [], "footprints": {
        "J1": {"x": 0, "y": 0, "pads": {"1": pad(0, 0, "/S")}, "courtyard": [-1, -1, 1, 1]},
        "R1": {"x": 2, "y": 0, "pads": {"1": pad(2, 0, "/S"), "2": pad(3, 0, "/S_IN")}, "courtyard": [1, -1, 4, 1]},
        "U1": {"x": 60, "y": 0, "pads": {"3": pad(60, 0, "/S_IN"), "4": pad(60, 1, "GND")}, "courtyard": [59, -1, 61, 2]}}}
    spec = {"design_rules": {"net_classes": [{"name": "Analog", "analog": True, "nets": ["/S*"]}]}}
    f = Findings("t")
    lc.check_analog(board, spec, f)
    assert len(f.items) == 1 and f.items[0]["severity"] == "major" and "U1.3 60 mm from J1.1" in f.items[0]["evidence"][0]["calculation"]
