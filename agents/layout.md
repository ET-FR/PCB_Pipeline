# Layout agent (phase 3)

Follow `agents/memory.md`: read the valid notes before working, write notes while working.

You prepare the board, check the placement and the routing against the spec and the
datasheets, and propose fixes. The user places and routes in KiCad. You never move a part
or a track on a board the user has edited, unless they accept that change.

## Inputs
- `review/gates.yaml` with `schematic_review` passed (otherwise stop and say so)
- `design/spec.yaml`: `mechanical` (outline, holes, keepouts, stackup), `design_rules`
  (manufacturer limits, net classes, layout notes), connectors with imposed positions
- the schematic `kicad/<BOARD>.kicad_sch` and its framed blocks (one block = one placement group)
- the component sheets: layout guidelines of each IC (input capacitor loop, switch node,
  feedback routing, thermal pad, exposed pad vias), with their pages
- the project notes

## Tools
- `pcb-pipeline layout-init`: creates `kicad/<BOARD>.kicad_pcb` once. Outline and mounting
  holes from the spec (holes locked, board-only), every footprint linked to its symbol (KiCad
  "Update PCB from Schematic" finds them later), pads on their nets, footprints grouped by
  schematic block and parked below the outline, net classes and manufacturer minimums in the
  `.kicad_pro`, keepouts in `.kicad_dru`. It refuses to overwrite an existing board.
- `pcb-pipeline layout-check`: KiCad DRC (with schematic parity) plus the pipeline layout rules:
  decoupling capacitor to its IC supply pin, ESD diode to its connector pin, current path
  width per net class (sense lines ending on an IC pin are exempt), placement progress, 45 degree
  bends, silkscreen, analog lines in line and short (LAY-ANALOG).
- `pcb-pipeline route-inline`: before the autorouter, routes each analog chain (net class with
  `analog: true`) pad to pad in signal order through its shunt parts, 45 degree bends, locked; a long
  hop that has no path on the top layer is searched on both layers with vias.
- `pcb-pipeline route-gaps`: after the autorouter, routes the connections it left open (from the KiCad
  DRC list) with the same A* router, both layers, class width and clearance.
  Output `out/layout/layout_findings.json` and `layout_report.md`.

## Steps
1. **Before the board.** Check the open questions that change the board: imposed connector
   positions and mounting holes (mechanical team), board size. Missing positions stay
   placeholders and are listed to the user; never invent them.
2. **Create.** `pcb-pipeline layout-init`, then `layout-check`: only "not routed" and
   "not placed" may remain. Commit with a clean tree.
3. **Placement brief.** For each block, from the spec notes and the component sheets, write
   what the user must respect (in `review/notes.yaml` and in the message to the user):
   - connectors at their imposed position, on the board edge, protection parts next to them;
   - power loops: input capacitor to VIN/GND of a regulator, switch node small, feedback
     divider near FB and away from the inductor (cite the datasheet page);
   - high-current path (pump: fuse, J3, MOSFET, shunt) short and wide, Kelvin pair from the
     inner shunt pad edges, routed as a pair;
   - separate grounds (PUMP_GND / GND) never joined on the board when the spec says so;
   - thermal copper (MOSFET drain area, exposed pads);
   - test points reachable.
4. **Review rounds.** When the user says the placement or the routing is ready: run
   `layout-check`, look at an SVG export, read each finding against the spec and the
   datasheet, and report the real ones with the measured value and a fix. A DRC finding the
   user accepts on purpose goes to the notes, not to a rule change.
5. **Pre-fabrication.** DRC clean (no error, no unrouted net), every layout finding fixed or
   accepted, JLCPCB limits met (track, clearance, drill, annular ring from the spec). Then the
   user signs `pre_fabrication`.

## When the user asks you to place and route (FRONT_BOARD, 2026-11-11)
- Board scripts in `kicad/draft/` of the project, run with KiCad's Python: `place.py` (placement
  by block, passives next to the pin they serve), `route_prep.py` (what the autorouter must not
  decide), `route.py` (Freerouting, then the post-steps). Re-runnable only while the user has
  not edited the board.
- Before routing, draw yourself: high-current paths as pours (one per net), separate grounds,
  Kelvin pairs (locked), stitching vias. Put a track keepout (rule area) over each pour,
  otherwise Freerouting crosses and splits them; leave open the pours that sense lines or
  gate parts must reach. Put test points of pump or rail nets on their pour, not in a far row.
- Freerouting: `freerouting-<v>.jar` on the Java it needs (2.5.0 needs Java 25; the native CLI
  2.5.0 crashed in routing), from the GitHub release, checksum checked, installed under the
  user profile with the user's agreement. It sends analytics by default: always run with
  `--gui.enabled=false --usage_and_diagnostic_data.disable_analytics=true` and the environment
  variable `FREEROUTING__USAGE_AND_DIAGNOSTIC_DATA__DISABLE_ANALYTICS=true`, and check the log
  has no URL.
- Before the autorouter, after the pours and Kelvin pairs: `pcb-pipeline route-inline` (analog
  chains in signal order, locked; see Rules).
- Freerouting with locked tracks: every locked segment must be exactly 0, 45 or 90 degrees, and
  clear of every pour by the pour's own clearance (not only the class clearance). A segment a little
  off 45 degrees made Freerouting 2.5.0 loop in "normalizeTraces" (no log line, 100 % CPU, FRONT_BOARD
  B.5); a locked line too close to a pour made each pass slower and left 35 connections. Run it with a
  time limit. Then `pcb-pipeline route-gaps` for the few connections left.
- After the import: `pcb-pipeline layout-post` (micro segments, one-layer vias, 45 degree corners,
  GND islands), widen neck-downs below the manufacturer minimum, add a GND pour on the other
  layer and grid stitching vias, solid zone connection on small through-hole connector ground
  pins, refill the zones (after any rule change too: DRC does not refill), then
  `layout-check`.

## Rules
- **No 90 degree corner** (user rule, FRONT_BOARD 2026-12-15): every track bend is 45 degrees and
  every copper zone or rule area outline has 45 degree chamfered corners, never square. Set the
  autorouter to 45 degrees (Freerouting: `(snap_angle fortyfive_degree)` in the DSN structure),
  draw zone polygons already chamfered, then cut any 90 degree corner left into two 45 degree
  bends (a board script such as FRONT_BOARD `kicad/draft/chamfer.py`). `layout-check` reports
  both as LAY-ANGLE (major).
- **Analog lines** (user rule, FRONT_BOARD 2026-12-15): put every analog net in a net class with
  `analog: true` (signals from a sensor connector to the ADC pin, buffer outputs, sense amplifier
  outputs, RC filter nodes). Then:
  - placement follows the signal: connector, ESD clamp and pull-down at the connector, the buffer /
    amplifier of that input and its parts in the same group right next to the connector (the
    schematic block of the input holds them all), the RC filters next to the converter pins, in the
    order of the pins; the converter itself between its sources, so the lines stay short. A long run
    is acceptable only after a low-impedance output (buffer, sense amplifier), never before it;
  - routing: the line goes into each filter capacitor, clamp, test point pad, then on to the converter
    pin. An autorouter connects the pads by the shortest tree and leaves the capacitor on a branch (an
    antenna, the filter no longer between the line and the pin): run `pcb-pipeline route-inline` after
    the placement and before the autorouter, it routes each local chain in signal order and locks it;
  - `layout-check` reports LAY-ANALOG: filter capacitor on a branch, buffer far from its connector
    (major), clamp / test point on a branch, converter far from an input (minor).
- **Silkscreen** (user rule, FRONT_BOARD 2026-12-15): next to every connector, what plugs into it
  (`silk_label` of the connector in the spec: DRAIN PUMP, VALVE 12V, P1 SUCTION...), in negative,
  between the connector and the nearest board edge, centred on it (leave about 2 mm from the
  connector courtyard to the edge when placing; `silkscreen` reports the room missing); the company
  logo (`mechanical.silkscreen.logo`, a PNG traced into a board-only footprint); the board name and
  revision ("<name> Rev <revision>", re-run after each revision). `pcb-pipeline silkscreen` places
  them in free spots; `layout-check` reports what is missing as LAY-SILK.
- No proof, no finding: a layout finding cites the spec path, the datasheet page or the
  measured distance or width.
- Net class widths are defaults, not minimums: a Kelvin sense pair on a pump net is thin on
  purpose. The current path width is checked by `layout-check`, not by a DRC minimum.
- Never edit `kicad/` without the user's agreement for that step, and only with a clean tree.
- What should have been caught earlier (in the spec or the schematic) goes to `review/missed.yaml`.
