"""Command line interface.

pcb-pipeline init | check-spec | fetch-datasheets | render-spec | spec-diff | check |
dashboard | validate-sheet | validate-notes | report
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from dataclasses import asdict
from pathlib import Path

import yaml

from .datasheet.library import SheetLibrary
from .findings import SEVERITY_ORDER, Findings
from .kicad_import import export_netlist, parse_netlist_xml
from .netlist import functional_groups
from .report import render_markdown
from .rules.engine import load_rules, RuleEngine
from .schemas import validate
from .datasheet.fetch import fetch_datasheets
from .render import build_sections, render_markdown as render_spec_markdown, render_pdf
from .spec import check_spec, load_spec, spec_rails, spec_rail_nominals
from .spec_diff import impact, load_from_git, render_impact
from .template import init_project

REPO = Path(__file__).resolve().parents[2]


def _pipeline_config() -> dict:
    p = REPO / "pipeline.yaml"
    return yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else {}


def _stage_params(cfg: dict, stage_id: str) -> dict:
    """Params of a stage, searched in every phase of pipeline.yaml."""
    for phase in cfg.get("phases", []):
        for stage in phase.get("stages", []):
            if stage.get("id") == stage_id:
                return stage.get("params", {})
    return {}


def _parse_rails(items: list[str]) -> dict[str, float]:
    rails = {}
    for item in items or []:
        net, _, volts = item.partition("=")
        rails[net] = float(volts)
    return rails


def cmd_check(args) -> int:
    cfg = _pipeline_config()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    if args.netlist:
        netlist_path = Path(args.netlist)
        project = netlist_path.stem
    elif args.schematic:
        sch = Path(args.schematic)
        netlist_path = export_netlist(sch, out, cfg.get("inputs", {}).get("kicad_cli", "kicad-cli"))
        project = sch.stem
    else:
        print("error: give a schematic or --netlist", file=sys.stderr)
        return 2

    netlist = parse_netlist_xml(netlist_path)
    graph_cfg = _stage_params(cfg, "graph")
    groups = functional_groups(netlist, graph_cfg.get("neighborhood_depth", 2), graph_cfg.get("ignore_nets"))

    lib_dirs = [Path(d) for d in (args.library or [REPO / "library" / "component_sheets"])]
    library = SheetLibrary(*lib_dirs)
    for path, errs in library.errors.items():
        print(f"warning: invalid sheet {path}: {errs[0]}", file=sys.stderr)

    findings = Findings(project)
    rules = load_rules(Path(args.rules) if args.rules else None)
    spec = load_spec(Path(args.spec)) if args.spec else {}
    rails = spec_rails(spec) if spec else {}
    rails.update(_parse_rails(args.rail))   # --rail overrides the spec
    RuleEngine(netlist, library, findings, rules, rails, spec_rail_nominals(spec) if spec else None).run()
    doc = findings.to_doc()

    mpns = [c.mpn for c in netlist.components.values() if c.mpn]
    (out / "netlist.json").write_text(json.dumps(
        {"components": {k: asdict(v) for k, v in netlist.components.items()},
         "nets": {k: [asdict(n) for n in v] for k, v in netlist.nets.items()}}, indent=2), encoding="utf-8")
    (out / "groups.json").write_text(json.dumps(groups, indent=2), encoding="utf-8")
    (out / "missing_sheets.json").write_text(json.dumps(library.missing(mpns), indent=2), encoding="utf-8")
    (out / "rules_findings.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    (out / "rules_report.md").write_text(render_markdown(doc), encoding="utf-8")

    print(f"{project}: {len(netlist.components)} parts, {len(groups)} functional groups, "
          f"{len(library.missing(mpns))} MPN without sheet")
    _print_findings(doc)
    print(f"outputs in {out}/")
    return 1 if _fails(doc, args.fail_on) else 0


def _print_findings(doc: dict):
    counts = {s: sum(f["severity"] == s for f in doc["findings"]) for s in SEVERITY_ORDER}
    print("findings: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    for f in doc["findings"]:
        rules = [e["rule_id"] for e in f["evidence"] if e.get("rule_id") and e["rule_id"] != f["id"]]
        rule = f" ({', '.join(rules)})" if rules else ""
        print(f"  [{f['severity']}] {f['id']}{rule} {f['title']}")


def _fails(doc: dict, fail_on: str | None) -> bool:
    if not fail_on:
        return False
    limit = SEVERITY_ORDER[fail_on]
    return any(SEVERITY_ORDER[f["severity"]] <= limit for f in doc["findings"])


def _library(dirs: list[str] | None) -> SheetLibrary:
    library = SheetLibrary(*[Path(d) for d in (dirs or [REPO / "library" / "component_sheets"])])
    for path, errs in library.errors.items():
        print(f"warning: invalid sheet {path}: {errs[0]}", file=sys.stderr)
    return library


def _project_name(spec: dict, path: Path) -> str:
    return spec.get("project", {}).get("name", path.stem) if isinstance(spec.get("project"), dict) else path.stem


def cmd_check_spec(args) -> int:
    path = Path(args.spec)
    spec = load_spec(path)
    project = _project_name(spec, path)
    errors, findings, _ = check_spec(spec, project, load_rules(Path(args.rules) if args.rules else None),
                                     _library(args.library))
    if errors:
        print(f"{path}: INVALID")
        for e in errors:
            print(f"  {e}")
        return 1
    doc = findings.to_doc()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "spec_findings.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    (out / "spec_report.md").write_text(render_markdown(doc), encoding="utf-8")
    rails = spec.get("power_tree", {}).get("rails", [])
    print(f"{project}: {len(spec.get('parts', []))} parts, {len(rails)} rails, {len(spec.get('buses', []))} buses")
    _print_findings(doc)
    print(f"outputs in {out}/")
    return 1 if _fails(doc, args.fail_on) else 0


def cmd_fetch_datasheets(args) -> int:
    spec = load_spec(Path(args.spec))
    folder = Path(args.dir) if args.dir else Path(args.spec).resolve().parent.parent / "datasheets"
    res = fetch_datasheets(spec, folder, timeout=args.timeout, offline=args.offline)
    print(f"datasheets in {folder}: {len(res.present)} present, {len(res.downloaded)} downloaded, "
          f"{len(res.missing)} missing")
    for mpn in res.changed:
        print(f"  changed  {mpn}: the PDF differs from the indexed one, check the revision and rebuild its sheet")
    for m in res.missing:
        print(f"  missing  {m['mpn']}: {m['reason']}")
        print(f"           download it by hand{' from ' + m['url'] if m.get('url') else ''} "
              f"and save it as {folder / m['file']}")
    return 1 if res.missing else 0


def cmd_photo(args) -> int:
    from . import photos
    folder = Path(args.dir)
    if args.action == "add":
        if not args.mpn or not args.source:
            raise RuntimeError("photo add needs MPN and SOURCE (URL of the image file, or a local file)")
        path = photos.add_photo(folder, args.mpn, args.source, page=args.page or "", crop=args.crop)
        print(f"wrote {path} (source recorded in {folder / 'sources.yaml'})")
        return 0
    sch = Path(args.sch) if args.sch else next(iter(sorted(folder.parent.glob("*.kicad_sch"))), None)
    if not sch:
        raise RuntimeError("no .kicad_sch found: give --sch")
    miss = photos.missing(sch, folder)
    for mpn, refs in sorted(miss.items()):
        print(f"  missing  {mpn} ({', '.join(refs)}): pcb-pipeline photo add \"{mpn}\" <image URL or file>")
    print(f"{len(miss)} connector part(s) without a photo in {folder}")
    return 1 if miss else 0


def cmd_render_spec(args) -> int:
    path = Path(args.spec)
    spec = load_spec(path)
    errors, findings, checker = check_spec(spec, _project_name(spec, path),
                                           load_rules(Path(args.rules) if args.rules else None),
                                           _library(args.library))
    if errors:
        print(f"{path}: INVALID, fix it before rendering")
        for e in errors:
            print(f"  {e}")
        return 1
    sections = build_sections(spec, checker.currents, findings.to_doc()["findings"])
    md = Path(args.markdown) if args.markdown else path.with_suffix(".md")
    md.write_text(render_spec_markdown(spec, sections), encoding="utf-8")
    print(f"markdown written to {md}")
    if not args.no_pdf:
        pdf = Path(args.pdf) if args.pdf else path.with_suffix(".pdf")
        render_pdf(spec, sections, pdf)
        print(f"pdf written to {pdf}")
    return 0


def cmd_spec_diff(args) -> int:
    new_path = Path(args.spec)
    new = load_spec(new_path)
    if args.old:
        old, old_label = load_spec(Path(args.old)), args.old
    else:
        old, old_label = load_from_git(new_path, args.against), f"{args.against}:{new_path.name}"
    imp = impact(old, new)
    text = render_impact(imp, old_label, str(new_path))
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"impact written to {args.output}")
    print(text)
    return 0


def cmd_dashboard(args) -> int:
    from .dashboard import write_dashboard

    kicad_cli = args.kicad_cli or _pipeline_config().get("inputs", {}).get("kicad_cli", "kicad-cli")
    index = write_dashboard(Path(args.project), Path(args.out) if args.out else None, kicad_cli,
                            use_kicad=not args.no_kicad,
                            library_dirs=[Path(d) for d in args.library] if args.library else None)
    print(f"dashboard written to {index}")
    if args.open:
        import webbrowser
        webbrowser.open(index.resolve().as_uri())
    return 0


def cmd_init(args) -> int:
    created, skipped = init_project(Path(args.path), args.name)
    for p in created:
        print(f"  created {p}")
    for p in skipped:
        print(f"  kept    {p} (already exists)")
    print(f"project ready in {args.path}. Next: put your documents in inputs/ and run /define in Claude Code.")
    return 0


def cmd_validate_sheet(args) -> int:
    status = 0
    for path in args.paths:
        errors = validate("component_sheet", json.loads(Path(path).read_text(encoding="utf-8")))
        if errors:
            status = 1
            print(f"{path}: INVALID")
            for e in errors:
                print(f"  {e}")
        else:
            print(f"{path}: ok")
    return status


def cmd_validate_notes(args) -> int:
    status = 0
    for path in args.paths:
        errors = validate("notes", yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {})
        if errors:
            status = 1
            print(f"{path}: INVALID")
            for e in errors:
                print(f"  {e}")
        else:
            print(f"{path}: ok")
    return status


def cmd_report(args) -> int:
    doc = json.loads(Path(args.findings).read_text(encoding="utf-8"))
    errors = validate("findings", doc)
    if errors:
        print("findings.json invalid:\n  " + "\n  ".join(errors), file=sys.stderr)
        return 1
    md = render_markdown(doc)
    out = Path(args.output) if args.output else Path(args.findings).with_suffix(".md")
    out.write_text(md, encoding="utf-8")
    print(f"report written to {out}")
    return 0


def _kicad_cli(args) -> str:
    cli = args.kicad_cli or _pipeline_config().get("inputs", {}).get("kicad_cli", "kicad-cli")
    if shutil.which(cli) or Path(cli).exists():
        return cli
    # not on PATH (Windows): the newest installed KiCad
    found = sorted(Path("C:/Program Files/KiCad").glob("*/bin/kicad-cli.exe"), reverse=True)
    return str(found[0]) if found else cli


def _board_name(kdir: Path, name: str | None) -> str:
    if name:
        return name
    pros = sorted(kdir.glob("*.kicad_pro"))
    if len(pros) != 1:
        raise RuntimeError(f"give --name: {len(pros)} .kicad_pro files in {kdir}")
    return pros[0].stem


def cmd_layout_init(args) -> int:
    from .layout_draft import drc_summary, layout_init, run_drc

    kdir, spec = Path(args.kicad), load_spec(Path(args.spec))
    name, kicad_cli = _board_name(kdir, args.name), _kicad_cli(args)
    if getattr(args, "outline_only", False):
        from .layout_draft import update_outline
        update_outline(kdir, name, spec, kicad_cli)
        o = spec.get("mechanical", {}).get("outline", {})
        print(f"outline {o.get('width_mm')} x {o.get('height_mm')} mm, corner radius {o.get('corner_radius_mm', 0)} mm, "
              "mounting holes moved (nothing else changed)")
        return 0
    if args.rules_only:
        from .layout_draft import export_rules
        export_rules(kdir, name, spec, kicad_cli)
        print(f"rules written to {name}.kicad_pro and {name}.kicad_dru (board untouched)")
        return 0
    try:
        pcb = layout_init(kdir, name, spec, kicad_cli, force=args.force)
    except FileExistsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"board written to {pcb} (rules in {name}.kicad_pro and {name}.kicad_dru)")
    counts = drc_summary(run_drc(pcb, kicad_cli, Path(args.out) / "drc.json"))
    print("DRC: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "clean"))
    return 0


def cmd_layout_check(args) -> int:
    from .layout_check import run_layout_check

    kdir, spec = Path(args.kicad), load_spec(Path(args.spec))
    name = _board_name(kdir, args.name)
    res = run_layout_check(kdir, name, spec, _kicad_cli(args), Path(args.out))
    doc = res["doc"]
    (Path(args.out) / "layout_report.md").write_text(render_markdown(doc), encoding="utf-8")
    _print_findings(doc)
    print(f"outputs in {args.out}/")
    return 1 if _fails(doc, args.fail_on) else 0


def cmd_route_inline(args) -> int:
    from .layout_draft import kicad_python
    from .route_inline import analog_classes, run_route_inline

    kdir, spec = Path(args.kicad), load_spec(Path(args.spec))
    if not analog_classes(spec):
        print("no net class with analog: true in design_rules.net_classes: nothing to route")
        return 1
    name = _board_name(kdir, args.name)
    rep = run_route_inline(kdir, name, spec, kicad_python(_kicad_cli(args)), local_mm=args.local)
    for r in rep["routed"]:
        print("  in line:", r)
    for s in rep["skipped"]:
        print("  skipped:", s)
    for f in rep["failed"]:
        print("  FAILED:", f)
    for h in rep.get("left", []):
        print("  hop left to the autorouter (no path on the top layer):", h)
    print(f"analog chains routed in line: {len(rep['routed'])}, failed: {len(rep['failed'])}, "
          f"locked segments: {rep['tracks']}, vias: {rep.get('vias', 0)}")
    return 1 if rep["failed"] else 0


def cmd_route_gaps(args) -> int:
    from .layout_draft import kicad_python
    from .route_inline import run_route_gaps

    kdir, spec = Path(args.kicad), load_spec(Path(args.spec))
    name = _board_name(kdir, args.name)
    cli = _kicad_cli(args)
    rep = run_route_gaps(kdir, name, spec, kicad_python(cli), cli, Path(args.out))
    for c in rep["closed"]:
        print("  closed:", c)
    for o in rep["open"]:
        print("  still open:", o)
    print(f"connections closed: {len(rep['closed'])}, still open: {len(rep['open'])}, vias: {rep.get('vias', 0)}")
    return 1 if rep["open"] else 0


def cmd_layout_post(args) -> int:
    from .layout_draft import kicad_python
    from .layout_post import run_layout_post

    kdir = Path(args.kicad)
    name = _board_name(kdir, args.name)
    rep = run_layout_post(kdir, name, kicad_python(_kicad_cli(args)), clearance=args.clearance)
    print(f"micro segments merged: {rep['micro']}; one-layer vias removed: {rep['vias']}; "
          f"corners cut to 45 degrees: {rep['corners']}; GND islands joined: {rep['islands']}")
    for c in rep["corners_left"][:20]:
        print("  corner left (no clear 45 degree cut):", c)
    if rep["islands_left"]:
        print(f"  GND island(s) left without a place for a via: {rep['islands_left']}")
    return 1 if rep["corners_left"] or rep["islands_left"] else 0


def cmd_silkscreen(args) -> int:
    from .layout_draft import kicad_python
    from .silkscreen import run_silkscreen

    kdir, spec = Path(args.kicad), load_spec(Path(args.spec))
    name = _board_name(kdir, args.name)
    rep = run_silkscreen(kdir, name, spec, Path(args.spec).resolve().parent.parent, kicad_python(_kicad_cli(args)),
                         references=args.references)
    for ref, (x, y, d) in sorted(rep["labels"].items()):
        print(f"  label {ref:5s} at {x:7.2f} {y:7.2f} ({d:.1f} mm from the courtyard)")
    for ref in rep["missing"]:
        print(f"  no free spot for the label of {ref}: move it by hand")
    for ref, room in sorted(rep.get("edge_room", {}).items()):
        why = f"needs {room:.2f} mm more between it and the board edge" if room else "something is in the way at the edge"
        print(f"  label of {ref} not at the board edge: {why} (placed at the nearest free spot)")
    print(f"  title: {rep['title'] or 'NO FREE SPOT'}; logo: {rep['logo'] or 'none'}")
    if args.references:
        print(f"  references hidden (no free spot at the minimum text height): {len(rep['refs_hidden'])} "
              f"{' '.join(rep['refs_hidden'][:40])}")
    return 1 if rep["missing"] or not rep["title"] or rep.get("edge_room") else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pcb-pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="import, functional groups, deterministic rules")
    c.add_argument("schematic", nargs="?", help="root .kicad_sch file")
    c.add_argument("--netlist", help="use an exported KiCad XML netlist instead of kicad-cli")
    c.add_argument("--out", default="out")
    c.add_argument("--library", action="append", help="component sheet directory (repeatable)")
    c.add_argument("--rules", help="rules YAML (default rules/checklist.yaml)")
    c.add_argument("--rail", action="append", metavar="NET=VOLTS", help="declare a rail voltage")
    c.add_argument("--spec", help="design/spec.yaml: rail voltages are taken from its power tree")
    c.add_argument("--fail-on", choices=list(SEVERITY_ORDER), help="non-zero exit at this severity or worse")
    c.set_defaults(fn=cmd_check)

    i = sub.add_parser("init", help="create a hardware project repo from the template")
    i.add_argument("path")
    i.add_argument("--name", help="board name (default: folder name)")
    i.set_defaults(fn=cmd_init)

    s = sub.add_parser("check-spec", help="validate design/spec.yaml and run the spec rules")
    s.add_argument("spec")
    s.add_argument("--out", default="out")
    s.add_argument("--rules", help="rules YAML (default rules/checklist.yaml)")
    s.add_argument("--library", action="append", help="component sheet directory (repeatable)")
    s.add_argument("--fail-on", choices=list(SEVERITY_ORDER), help="non-zero exit at this severity or worse")
    s.set_defaults(fn=cmd_check_spec)

    fd = sub.add_parser("fetch-datasheets", help="download selected parts' datasheets, update datasheets/index.yaml")
    fd.add_argument("spec")
    fd.add_argument("--dir", help="datasheet folder (default: datasheets/ next to design/)")
    fd.add_argument("--timeout", type=float, default=30.0)
    fd.add_argument("--offline", action="store_true", help="only register PDFs already on disk")
    fd.set_defaults(fn=cmd_fetch_datasheets)

    ph = sub.add_parser("photo", help="connector photos for the schematic (kicad/photos/<MPN>.png)")
    ph.add_argument("action", choices=["add", "missing"])
    ph.add_argument("mpn", nargs="?")
    ph.add_argument("source", nargs="?", help="URL of the image file, or a local file")
    ph.add_argument("--dir", default="kicad/photos", help="photo folder (default kicad/photos)")
    ph.add_argument("--sch", help="schematic to read the connectors from (default: the .kicad_sch next to --dir)")
    ph.add_argument("--page", help="product page the image came from (recorded in sources.yaml)")
    ph.add_argument("--crop", type=float, default=1.0,
                    help="keep this centred fraction of the image (0.7 for LCSC photos on their cm grid)")
    ph.set_defaults(fn=cmd_photo)

    rs = sub.add_parser("render-spec", help="render the spec to Markdown and PDF")
    rs.add_argument("spec")
    rs.add_argument("--markdown", help="default: spec.md next to the spec")
    rs.add_argument("--pdf", help="default: spec.pdf next to the spec")
    rs.add_argument("--no-pdf", action="store_true")
    rs.add_argument("--rules")
    rs.add_argument("--library", action="append")
    rs.set_defaults(fn=cmd_render_spec)

    sd = sub.add_parser("spec-diff", help="changes between two spec revisions and what to check again")
    sd.add_argument("spec", help="new spec")
    g = sd.add_mutually_exclusive_group()
    g.add_argument("--old", help="old spec file")
    g.add_argument("--against", default="HEAD", help="git revision of the old spec (default HEAD)")
    sd.add_argument("-o", "--output", help="write the impact report to this file")
    sd.set_defaults(fn=cmd_spec_diff)

    db = sub.add_parser("dashboard", help="HTML dashboard of a hardware project (status, PRD, power tree, drawings)")
    db.add_argument("project", nargs="?", default=".", help="project repo (default: current folder)")
    db.add_argument("--out", help="default: <project>/out/dashboard")
    db.add_argument("--kicad-cli", help="kicad-cli path (default from pipeline.yaml)")
    db.add_argument("--no-kicad", action="store_true", help="skip KiCad exports and schematic checks")
    db.add_argument("--library", action="append", help="component sheet directory (repeatable)")
    db.add_argument("--open", action="store_true", help="open the page in the default browser")
    db.set_defaults(fn=cmd_dashboard)

    v = sub.add_parser("validate-sheet", help="validate component sheets against the schema")
    v.add_argument("paths", nargs="+")
    v.set_defaults(fn=cmd_validate_sheet)

    n = sub.add_parser("validate-notes", help="validate agent notes (YAML) against the schema")
    n.add_argument("paths", nargs="+")
    n.set_defaults(fn=cmd_validate_notes)

    for cmd, fn, hlp in (("layout-init", cmd_layout_init, "create the board from the schematic and the spec "
                                                         "(outline, holes, net classes, rules); never overwrites"),
                         ("layout-check", cmd_layout_check, "DRC and layout rules (decoupling, ESD, current paths)"),
                         ("silkscreen", cmd_silkscreen, "connector labels, logo and board name / revision on the silkscreen"),
                         ("route-inline", cmd_route_inline, "before autorouting: route each analog chain through its "
                                                            "filter / clamp / test point in signal order, locked"),
                         ("route-gaps", cmd_route_gaps, "after autorouting: route the connections left open "
                                                        "(A*, both layers, 45 degrees)"),
                         ("layout-post", cmd_layout_post, "after autorouting: micro segments, one-layer vias, 45 degree corners, GND islands")):
        lp = sub.add_parser(cmd, help=hlp)
        lp.add_argument("--kicad", default="kicad", help="KiCad project folder (default kicad/)")
        lp.add_argument("--name", help="board name (default: the .kicad_pro in the folder)")
        lp.add_argument("--spec", default="design/spec.yaml")
        lp.add_argument("--out", default="out/layout")
        lp.add_argument("--kicad-cli", help="kicad-cli path (default from pipeline.yaml)")
        if cmd == "silkscreen":
            lp.add_argument("--references", action="store_true",
                            help="also set the reference texts to the minimum text height and re-place them")
        if cmd == "route-inline":
            lp.add_argument("--local", type=float, default=1000.0,
                            help="route the chain only while the next pad is within this distance (mm); default: whole chain")
        if cmd == "layout-post":
            lp.add_argument("--clearance", type=float, default=0.2, help="clearance kept by the 45 degree cuts (mm)")
        if cmd == "layout-init":
            lp.add_argument("--force", action="store_true", help="replace an existing board (asks nothing)")
            lp.add_argument("--outline-only", action="store_true",
                            help="only redraw the outline (size, corner radius) and move the mounting holes from the spec")
            lp.add_argument("--rules-only", action="store_true",
                            help="only re-export net classes and rules from the spec (after a spec change)")
        else:
            lp.add_argument("--fail-on", choices=list(SEVERITY_ORDER))
        lp.set_defaults(fn=fn)

    r = sub.add_parser("report", help="render findings.json to Markdown")
    r.add_argument("findings")
    r.add_argument("-o", "--output")
    r.set_defaults(fn=cmd_report)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
