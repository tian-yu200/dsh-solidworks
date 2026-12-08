# Feature Graph Capability Map

Use this reference when planning any model that will be built with
`submit_feature_graph`, especially while writing inline plan modeling todos. It maps
common part-drawing constructs to the Feature Graph vocabulary and records what
the vocabulary cannot express, so gaps are declared in the plan instead of
discovered mid-build.

The runtime reference topics `feature_graph_quickref` (generated from the schema: every
node type with its required/optional fields, units and a one-line meaning — read this
first) and `feature_graph_schema` (the full prose, read only the section you need by
jumping to `page.index.sections[].line`; a smaller `reference_limit` may be requested,
larger is clamped; `page.index.feature_types` lists the node kinds) plus
`cad-planner/contracts/feature-graph.schema.json` are authoritative. This map is
decision support as of schema 0.7.4 with recipe notes through 0.9.0; re-verify
any capability it claims before relying on it. Never invent node types, fields,
selectors, or enum values not present in the runtime schema.

## Expressible Constructs

| Drawing construct | Feature Graph expression |
| --- | --- |
| Rectangular boss/pad | `box` node, or rectangle sketch + `extrude` boss |
| Free-form prismatic body | `sketch` (line/arc/circle/ellipse/spline/rectangle primitives; `arc` accepts center `(cx,cy,dir)`, radius `(radius,dir[,large_arc])`, or 3-point `(xm,ym)` — the compiler solves exact center coordinates deterministically; `slot` and `rounded_rect` as one-node convenience contours; `fillet` {radius} between two segments for an exact tangent corner arc) + `extrude` boss |
| Stepped shaft, flange, revolved body | `revolve` of a half-section sketch; `axis` is the axis segment's 2D sketch coordinates, `angle` in radians |
| Through hole | `hole` node (`ref` = face + position, `through_all` only) or circle sketch + `extrude` cut `through_all` |
| Blind hole, pocket, slot | circle/`slot`/closed-contour sketch + `extrude` cut with `end: "blind"` and a depth |
| Counterbore/countersink | no dedicated node — compose concentric cuts (e.g. large shallow blind cut + small through cut) |
| Keyway, flat, milled pocket | sketch on face or datum offset + `extrude` cut |
| Tapered/lofted body or variable-section cavity | `loft` through >= 2 closed profile sketches by id (`operation: "boss"` default or `"cut"` for lofted cavities/channels), with optional `guides` (earlier open 2D sketch, `projected_curve`, or `helix` ids intersecting every profile), `start_tangency`/`end_tangency`, and (boss only) `start_tangent_length`/`end_tangent_length`/`guide_influence` |
| 3D space curve (bent tube path, 3D loft guide, curve on face) | `projected_curve`: `mode: "sketch_on_sketch"` (default) intersects two non-parallel earlier 2D `sketches` (e.g. front + top orthogonal projections) into an exact 3D curve, or `mode: "sketch_on_face"` projects one `sketch` onto `faces` anchors; usable directly as `sweep.path` and `loft.guides` |
| Swept boss or cut (constant section or circular wire) | `sweep`: earlier `sketch`, `helix`, or `projected_curve` path by id + EITHER immediately preceding profile `sketch` OR `circular_profile_diameter` (no profile sketch needed); `operation: "boss"` (default) or `"cut"` |
| Constant / variable-pitch 3D helix, coil spring, helical groove | `helix` from an earlier single-circle `sketch` (`mode: "constant"` or `"variable"` with `regions` table, `defined_by: "pitch_and_revolution"|"height_and_revolution"|"height_and_pitch"|"spiral"`; right-hand = `clockwise: false, reverse: false`) + `sweep` referencing `path: "<helix_id>"` (`circular_profile_diameter` for springs/wires or profile sketch for physical thread grooves); for closed-and-ground springs keep dead-coil pitch slightly above wire diameter (`>= d + 0.02 mm`) to avoid self-intersection and trim both ends flat with `extrude` cuts |
| Face draft / casting wall taper | `draft`: planar `neutral_face` anchor + >= 1 planar `faces` anchors, `angle` in radians `[1e-4, pi/2]`, optional `flip`, `propagate`, `volume_expect` |
| Rib/web | `rib` from an open profile sketch, thickness, one- or two-sided |
| Fillet/chamfer | `fillet`/`chamfer` post-solid nodes; each edge anchored by its pre-feature `analyze_model(edges)` midpoint plus a semantic hint |
| Repeated feature (linear) | `linear_pattern` seeding an earlier feature-producing node; single direction, `flip` for negative axis |
| Repeated feature (circular) | `circular_pattern`; axis from two canonical datums' intersection, `angle_deg`, `equal_spacing` |
| Symmetric feature | `mirror` about a canonical datum plane (`front`/`top`/`right`) over earlier feature node ids |
| Sheet metal | `sheet_metal`, `sketched_bend`, `edge_flange` with the bend-position enums |
| Part material | graph-level `material: {name, library?}` at the top of the graph (document state, not a node) |

Distance is meters, angles radians, everywhere in the graph. Datums are
`front`, `top`, `right` plus a signed meter offset; a sketch on a
non-axis-aligned face uses a `{face: face_anchor}` reference resolved by
plane containment.

## Grammar That Shapes Feature Order

- `extrude`, `revolve`, `rib`, and sketch-profile `sweep` consume the immediately preceding
  sketch node; place each profile sketch directly before its consumer. `helix`, `projected_curve`,
  and circular-profile `sweep` (`circular_profile_diameter`) reference their source sketch / path
  nodes by id and do not require an adjacent profile sketch.
- `sweep`/`loft`/`projected_curve`/patterns reference earlier nodes by id; the compiler
  substitutes their runtime feature names. Order nodes in feature-tree
  dependency order. For `projected_curve` (`sketch_on_sketch`) and `loft` with `guides` on
  canonical/explicit frames, the compiler verifies non-parallel projection overlap and 3D
  guide-to-profile intersection at plan time and reports exact offset fixes before calling SolidWorks.
- `fillet`/`chamfer` edge anchors reference PRE-feature geometry: after the
  feature exists its consumed edges are gone. Take `near` midpoints from the
  pre-feature state (or `analyze_model(feature_map)`) and write a semantic
  `hint`.
- Sketches rebuild frozen-coordinate: emit exact segment coordinates in segment
  order and do not add constraints or dimensions. Identical shared endpoints
  close a contour. The compiler welds chain endpoints within 0.0001 m (0.1 mm)
  onto the first matching anchor and reports the weld count on the sketch's
  node_log note; an extrude/revolve/sheet_metal/sweep-profile/loft sketch whose
  contour is still open beyond that weld is rejected at plan time with the
  exact gap named (rib/bend/sweep-path sketches are open by design).
- Extrude end conditions are `blind`, `through_all`, `up_to_surface` (needs a
  face anchor point on the terminating face's plane), and `mid_plane`. There is
  no `up_to_next`; a trim against adjacent material needs an explicit depth or
  an `up_to_surface` anchor.

## Not Expressible — Declare A Gap

Record `CAPABILITY_GAP: <construct>` in the inline plan for any of these when the
evidence requires them. Do not emulate them with invented node types:

- Dedicated standard-thread profiles (Metric Tap/Die SLDLFP library, automatic
  thread runout). For standard tapped holes prefer `cosmetic_thread` (or `hole.thread`)
  on the tap-drill bore; when physical helical geometry (springs, trapezoidal/custom
  helical grooves) is explicitly required, compose `helix` + `sweep`.
- The `hole` node's blind, counterbored, countersunk, or tapped variants
  (`depth` accepts a meter value or `through_all` only in the covered subset —
  verify against the live schema before using a blind depth there; the sketch +
  cut path is always available).
- Extrusion-integrated draft/taper (use a separate `draft` node for planar
  face draft), `up_to_next`, sweep guide curves,
  second direction on a single `linear_pattern` (compose a grid as a
  pattern of a pattern), mirror about a non-canonical plane, boundary/surface
  bodies, multi-body combine/subtract, freeform 3D sketches (use `projected_curve`
  for orthogonal 3D space curves and 3D loft guides),
  equation-driven curves, embossed text.
- Assembly graphs: in-context features, flexible subassemblies, component
  patterns, and configurations beyond the referenced one are outside the
  assembly sub-vocabulary.

## Gap Protocol In PLAN

1. Write the todo against the nearest expressible envelope (for a threaded
   hole: the tap-drill or minor-diameter blind cut) or leave the feature out
   entirely — never approximate with wrong geometry presented as correct.
2. Add `CAPABILITY_GAP: <designation/feature>` to the plan, naming what the
   final model will lack (thread helix, cosmetic thread, tolerance-driven
   geometry).
3. If the omission changes topology, handedness, or fitness for the stated
   purpose, ask one focused question before building; otherwise record it as an
   explicit assumption.
4. Keep `MANUFACTURING_STATUS` honest: a model missing called-out threads is
   geometrically complete but manufacturing-incomplete.
5. Validation compares against supplied views with the same limitation: mark a
   view check `UNAVAILABLE`, not `PASS`, when the missing construct is part of
   what the view shows.

This reference adds no retry loop; reuse the existing plan revision (`L2`) and
replan (`L4`) controls for any gap-driven plan change.
