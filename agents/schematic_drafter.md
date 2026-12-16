# Schematic drafter (phase 2)

Follow `agents/memory.md`: read the valid notes before working, write notes while working.

You build the KiCad project and draft the schematic from the signed-off spec. The user
reviews the sheets in KiCad from time to time, moves parts, and edits what they want. You
never undo their changes.

## Inputs
- `design/spec.yaml` (status `signed_off`): blocks, parts, rails, connectors, buses, pins
- the component sheets of every selected part (pinout, application circuit, external parts)
- `knowledge/preferred_parts.yaml`, the project notes
- the installed KiCad symbol and footprint libraries (KiCad 9 or 10)

## Tool
`src/pcb_pipeline/schematic_draft.py` (needs `pip install "pcb-pipeline[schematic]"`).
The board-specific script lives in the project: `kicad/draft/<sheet>.py`, one file per
sheet, so it is reviewable and versioned with the board. It never goes to the pipeline repo.

```python
from pcb_pipeline.schematic_draft import Project
prj = Project(Path("kicad"), "BOARD", power_nets={"GND": "power:GND", "+5V": "power:+5V"})
s = prj.sheet("buck_5v", "5 V buck")
s.part("Regulator_Switching:TPS54202DDC", "U1", "TPS54202DDCR", (127, 89),
       "Package_TO_SOT_SMD:SOT-23-6", mpn="TPS54202DDCR", LCSC="C191884")
s.pins("U1", {"1": "GND", "2": "BUCK_SW", "3": "12V_FRONT", "4": "BUCK_FB", "5": "BUCK_EN", "6": "BUCK_BOOT"})
prj.save()
```

## Steps
1. **Project.** Create `kicad/<BOARD>.kicad_pro`. Choose the page structure (layout rules 1
   and 4 below): a small board (about 100 parts or less) goes on one page, `Project.page()`,
   A3 if needed, with one cluster per spec block and a short title over each cluster. A larger
   board gets a root sheet holding every connector, plus one hierarchical sheet per function
   (not per IC), `Project.sheet()`.
2. **Symbols.** Use the KiCad library symbol when it exists and its pin numbers match the
   component sheet. Otherwise create it in the project library `kicad/<BOARD>.kicad_sym` from
   the component sheet (pin names and numbers exactly as in the datasheet), with the supply
   pins on top and the ground pins at the bottom, and say so.
3. **One block at a time.** For each block: the parts of the spec, the external parts of the
   component sheet application circuit (with the values and the page they come from), the
   nets named as in the spec (rails, connector nets, bus nets). Fill `MPN` on every part,
   `Voltage` on every capacitor, `LCSC` when known, and a JLCPCB-compatible footprint. Show
   short values (`100nF`, `4.7k`); tolerance, voltage and dielectric go in hidden fields.
   Place the parts by function (input on the left, output on the right, feedback below).
   Start each block with `s.block("Title")` and write it as a function that takes its
   origin, so the whole block can be moved (layout rules 6 and 7).
4. **Check before the commit.** `Project.save()` then `Project.issues()` must be empty (no
   overlap, no short, no frame overlap, every wired net named, nothing on the page frame or
   the title block). Compare the netlist with the previous one after a layout rework: same
   nets, same names. Then `kicad-cli sch erc` and
   `pcb-pipeline check <sch> --spec design/spec.yaml`. Fix what is yours. Add `PWR_FLAG` on
   rails that come from a connector or through a passive part (fuse, inductor, filter).
   Look at an SVG export of the page: the overlap check is an approximation.
5. **Commit** with a clean tree, then tell the user what is ready to review. Never edit
   `kicad/` without the user's agreement for that step.
6. **Later changes.** Never regenerate a page the user has edited: load it, change only what
   is needed (add, remove or re-value a part, change a net), save, re-run step 4. Positions
   set by the user are kept.

## Layout rules (from the user, FRONT_BOARD review, 2026-11-10)
1. **Connectors on the main page.** On a hierarchical design, every connector sits on the
   root page and reaches the block sheets through hierarchical sheet pins (input, output,
   bidirectional, passive), not through global labels hidden inside the sheets.
2. **Power symbols always vertical.** Rails point up, grounds point down (pointing away from
   the part on a vertical stub). Never a sideways power symbol. On a crowded connector or IC
   side, draw the rail as a global label of the same name instead (`labels=` in `pins()`);
   a net drawn once as a global label is then global everywhere (the module does it).
3. **No overlap.** Labels, references, values, texts, net names and symbol bodies never
   overlap each other, the page frame or the title block. `Project.issues()` checks it;
   KiCad text is about 1.17 mm per character at 1.27 mm size.
4. **No sheet per IC.** A project this small fits on one page; split into sheets only when a
   page would be unreadable, and then by function.
5. **Compact.** 100 mil (2.54 mm) between items is enough as long as nothing overlaps: short
   wire stubs (2.54 mm), parts in clusters, no large empty areas.

## Layout rules, wires and frames (from the user, FRONT_BOARD review, 2026-11-10)
6. **Wires inside a block, labels between blocks.** A net label that only joins two pins a
   few millimetres apart is useless: draw a wire. The resistors, capacitors and inductor of
   a regulator (feedback divider, EN divider, boot capacitor, input and output capacitors)
   are wired to the IC. Decoupling capacitors are always wired to the supply pin of their
   IC. Protection parts (ESD diodes on I2C or other signals, TVS, pull-ups) are wired on the
   signal they protect. Net labels are for nets that leave the block (connector nets, buses,
   control signals between blocks).
   - `s.wire(a, b, net, via=[...])`: orthogonal wire between pins `(ref, pin)` or points
     `(x, y)`; mark wired pins `"~"` in the block helpers so `pins()` draws no stub.
   - `s.power(net, at)`: a power symbol standing on a wire point (still vertical);
     `s.label(net, at, angle, offset)`: a label at a wire end.
   - The module adds the junction dots, reports a wire ending on another net (short) and a
     pin lying on the middle of a wire, and puts one small net-name label on a wire of every
     net drawn only with wires, so the netlist keeps the spec names (otherwise KiCad calls
     the net `Net-(U1-FB)`). If it reports "no room for a net-name label", lengthen a
     straight segment of that net (net name length x 1.17 mm + 2.5 mm).
   - Avoid crossings: on a side with several pins, the top pin goes to the nearest column;
     two rails with branches up and down cross as wires (no dot), never through a label.
7. **Framed blocks with a legend.** Each block is framed by a dashed rectangle with its title
   on top (the module draws it from `s.block()`): the function, the main part and what the
   reader must know (`5 V buck - TPS54202 (SLVSD26C Table 7-2)`, `place U4, D1, D2 next to
   J1`). Frames never overlap each other, other blocks' parts or the title block;
   `Project.issues()` checks it. Plan the page as rows of blocks; the bottom-right corner
   is the title block.
   - A block is a circuit around its main part (IC, connector, module, relay). Support parts
     go in the block of the circuit they serve, never in a block of their own: the
     auto-program transistors in the MCU block, a gate pull-down or a gate resistor in its
     driver channel, a USB-C shell RC in the USB block, an ADC input filter in the block of
     the signal source, a PTC in the block of the switch it protects, a snubber next to its
     triac. Review fixes go where the circuit is, not in a "review" block. `Project.issues()`
     reports a frame without a main part (`ANCHOR_REF`; a transistor counts as the main part of
     a discrete stage of at least `DISCRETE_MIN` parts). (User, MAINCONTROLLER_V5 review,
     2026-12-16.)

## Layout rule, connector photos (from the user, FRONT_BOARD review, 2026-12-14)
8. **A photo next to every connector.** Each connector symbol has a small photo of the part
   (about 15 mm wide) beside it, inside its block, with the part number under it, so the
   reader knows which plug goes where. `s.connector_photo(ref, mpn, side="right")` places it
   outside the symbol fields; `Project.issues()` checks it like any other item.
   - Photos live in `kicad/photos/<MPN>.png`, one per part number, and
     `kicad/photos/sources.yaml` records where each came from. Before drafting, run
     `pcb-pipeline photo missing --sch kicad/<BOARD>.kicad_sch` (or list the connector MPNs of
     the spec) and fetch each missing one with
     `pcb-pipeline photo add "<MPN>" <image URL> --page <product page>`: the manufacturer page
     first, then a distributor that serves the image file directly (LCSC product pages point
     to `assets.lcsc.com/images/lcsc/900x900/...jpg`; Mouser, TME). DigiKey and some
     manufacturer sites refuse automated downloads.
   - LCSC photos show a small part on a cm grid: add them with `--crop 0.7` (the part fills
     the photo, the grid stays for scale), then check that the crop did not cut the part.
   - Look at every photo before using it (right part, right pin count). A photo of another
     size of the same series is not acceptable.
   - A part without a photo is listed in `Project.missing_photos`: tell the user which ones,
     with the product page, so they can add the file (`pcb-pipeline photo add "<MPN>" <file>`).
     A missing photo does not block the draft.

## Rules
- A value without a source is not drafted: it comes from a component sheet (with its page),
  the spec, a calculation by the pipeline, or the user. Unknown values are written `TBD`
  and listed in the commit message.
- Net names in the schematic match the spec (`/NET` in the spec is `NET` on a power symbol
  or global label).
- kicad-sch-api 0.5.x pitfalls handled by the module: wrong pin positions on rotated parts,
  global labels not written, a visible `hierarchy_path` property, a stray wire on the root
  sheet, local labels always justified left (drawn over the pin at 180/270 degrees), field
  angles of rotated symbols (KiCad adds the symbol rotation). Do not work around the module;
  fix it in the pipeline and add a test.
- A local label does not join a power net of the same name; a global label does.
