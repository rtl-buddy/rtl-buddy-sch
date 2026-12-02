# `view.json` v1 reference

`view.json` is the locked machine-readable output of
rtl-buddy-view's `--format json`. The Phase 5 interactive viewer
(rtl-buddy-view#18), the `rb hier` consumer in rtl-buddy, and any
third-party tool that wants to integrate with the rtl-buddy stack
parse it.

The authoritative JSON Schema is
[`schemas/view-v1.json`](../schemas/view-v1.json); this document is
the human-readable companion. Both ship in lockstep; the fixture
test
[`tests/test_view_json_schema_fixtures.py`](../tests/test_view_json_schema_fixtures.py)
validates every shipped fixture against the schema on every PR.

> Phase 4 (rtl-buddy-view#17) locked the schema at v1. Bumping to
> v2 is allowed in a future major; v1.x payloads are backward-
> compatible by contract (see § 9). v1.1 (rtl-buddy-view#99) added
> the `dut_top` and `tb_top` descriptive fields for the testbench-
> top view; v1.0 consumers that ignore unknown keys parse v1.1
> payloads unchanged.

## 1. Top-level envelope

```jsonc
{
  "schema_version": "1.1",
  "top": "tb_top",
  "dut_top": "soc_top",
  "tb_top": "tb_top",
  "tool": {
    "name": "rtl-buddy-view",
    "version": "0.1.0"
  },
  "nodes": [ /* ... */ ],
  "edges": [ /* ... */ ],
  "overlays_present": ["clock", "reset"]
}
```

| Field              | Type                | Notes |
| ------------------ | ------------------- | ----- |
| `schema_version`   | string              | `MAJOR.MINOR`. Currently `"1.1"`. |
| `top`              | string              | Rendered root's module name. Equals `dut_top` when only `--top` was passed; equals `tb_top` when `--tb-top` was passed (with or without `--top`). |
| `dut_top`          | string \| null      | (v1.1) Module name supplied via `--top`. Non-null whenever `--top` was passed; null when only `--tb-top` was passed. SPA derives DUT instance anchors by filtering `nodes[]` for `module == dut_top` (no separate `dut_anchors` list — derivable, not stored). |
| `tb_top`           | string \| null      | (v1.1) Module name supplied via `--tb-top`. Non-null whenever `--tb-top` was passed; null when only `--top` was passed. When non-null, the rendered root is the testbench top — the hub's wave path is the identity of the view path (no `tb_prefix` strip). |
| `tool`             | object (optional)   | `{name, version}` — producer self-identification. Consumers shouldn't gate on this. |
| `nodes`            | array of `node`     | Every elaborated instance in the design, sorted by `id`. |
| `edges`            | array of `edge`     | Parent → child instantiation edges, sorted by `(from, to)`. |
| `overlays_present` | array of string     | Sorted overlay names whose annotations contributed. The viewer dispatches per-overlay rendering off this list. |

Additional properties are allowed at the top level; consumers that
don't recognise them should pass them through.

### 1.1 CLI modes that drive the envelope

`--top` and `--tb-top` are **independent** flags on `rtl-buddy-view`;
at least one is required.

| CLI                                 | `top`     | `dut_top` | `tb_top` | Notes |
| ----------------------------------- | --------- | --------- | -------- | ----- |
| `--top X`                           | `X`       | `X`       | `null`   | DUT view (byte-identical to v1.0 behaviour). |
| `--tb-top Y`                        | `Y`       | `null`    | `Y`      | TB view, no DUT marking. Overlays (CDC, AXI perf) still anchor under their own `design_top` by walking `nodes[]` at load time. |
| `--top X --tb-top Y`                | `Y`       | `X`       | `Y`      | TB view with DUT recorded. SPA draws a dashed boundary at every instance whose module is `X`. |
| _(neither)_                         | —         | —         | —        | Error: exit code 2. |

The renderer does **not** error when `--top` and `--tb-top` are
both set but the DUT module doesn't appear in the TB elaboration.
That's surfaced at overlay load time, where the overlay's
`design_top` fails to resolve into any instance path — a load-time
warning is more actionable than a render-time error.

### 1.2 The `layout` block — additive, not contract

`--format json` bakes a pre-computed layout under a top-level
`layout` key so the SPA renders on first paint instead of deriving
one in JavaScript. **Nothing in it is pinned by `JSON_CONTRACT`**,
and the whole block is optional — a producer run with
`embed_layout=False` omits it and a consumer falls back to building
its own picture from `nodes` + `edges`.

| Field | Type | Notes |
| --- | --- | --- |
| `engine` | string | Layout engine the `dot` string targets. Currently always `"dot"`. |
| `dot` | string | A full Graphviz DOT source, cluster-tree shaped. Node ids are `nodes[].id` verbatim, so a consumer round-trips identity through Graphviz's auto-emitted `<title>` elements. |
| `cluster_lookup` | object | Graphviz-sanitized cluster id → instance path. Needed only because DOT identity has to be recovered by scraping. |
| `elk` | object | **The [`elk.json` v1](elk-json-v1.md) payload**, verbatim — the engine-neutral schematic graph (nested nodes, full pinouts, per-scope net bundles). Emitted whenever the renderer was given a `ModuleTable`; absent otherwise. |

The two are alternative *pictures of the same design*, not a
migration: `dot` feeds the viz.js hierarchy/block-flow canvas,
`elk` feeds the elkjs schematic canvas
([#163](https://github.com/rtl-buddy/rtl-buddy-sch/issues/163) P2),
and both are keyed on the same instance paths so a selection made in
one lands in the other.

Why `elk` is additive rather than contract:

- It is the SPA talking to its own producer. `rb hier` and the
  `JSON_CONTRACT` tripwire cover the *downstream* wire; embedding a
  second renderer's output under `layout` changes nothing a
  downstream consumer reads.
- The schema declares `additionalProperties: true` on both the
  envelope and `layout`, so an older consumer validating a newer
  payload passes unchanged — it simply doesn't look at the key.
- `elk.json`'s own evolution rules (§5.4 of its reference) already
  say new `rb` keys may appear at any time. Pinning it here would
  create a second, stricter promise about the same bytes.

`elk` requires a `ModuleTable`: formal pin names and declared bit
widths are read off module declarations, not off the `HierNode`
tree. A caller that renders without one gets the `dot`-only block —
degraded, never a schematic with an invented pinout. The CLI always
supplies the table, so `--format json` from the command line always
carries `elk`.

A consumer that finds no `layout.elk` is reading output from an
older `rtl-buddy-view`; regenerating with a current one is the fix.

### 1.3 The `xref` block — only with `--frontend kythe`

Rendering with `--frontend kythe` adds a top-level `xref` block: the
cross-reference data the `kythe` frontend folds in from
`verible-verilog-kythe-extractor`
([rtl_buddy#199](https://github.com/rtl-buddy/rtl_buddy/issues/199)).
With any other frontend the key is **absent** and the payload is
byte-identical to what it was before the block existed.

```jsonc
"xref": {
  "complete": true,
  "indexed_files": ["/abs/xref_pkg.sv", "/abs/xref_top.sv"],
  "unindexed_files": [],
  "diagnostics": [],
  "definitions": [
    {"name": "bump", "qualified_name": "xref_pkg.bump", "kind": "function",
     "scope": "xref_pkg",
     "location": {"file": "/abs/xref_pkg.sv", "start_line": 7, "start_column": 29,
                  "end_line": 7, "end_column": 33}}
  ],
  "references": [
    {"name": "bump", "qualified_name": "xref_pkg.bump", "kind": "call",
     "scope": "xref_top", "location": { /* … */ }, "definition": { /* as above */ }}
  ]
}
```

| Field | Type | Notes |
| --- | --- | --- |
| `complete` | bool | `false` when `unindexed_files` or `diagnostics` is non-empty — answers drawn from this block may then miss entries. |
| `indexed_files` / `unindexed_files` | array of string | Input files the extractor did / did not produce data for. |
| `diagnostics` | array of string | The extractor's own error lines (it does not say which file they concern) and any non-zero exit status. |
| `definitions` | array | `{name, qualified_name, kind, scope, location}`, sorted by location. `qualified_name` is the declaration-scope chain joined with `.`; `scope` drops the last component (`""` at compilation-unit scope). |
| `references` | array | `{name, qualified_name, kind, scope, location, definition}`, sorted by location. `kind` is `ref` / `call` / `import`; `scope` is the enclosing module / function / task body; `definition` the record it resolves to (or `null`). |

The block is additive (top-level `additionalProperties: true`) and
not in `JSON_CONTRACT`. Its kind vocabulary and the name syntax are
documented with the `query find-definition` / `find-references` /
`callers-of` verbs in the README.

## 2. Node objects

```jsonc
{
  "id": "soc_top.u_cpu.u_alu",
  "module": "alu",
  "instance_name": "u_alu",
  "is_blackbox": false,
  "source": {
    "file": "/abs/path/alu.sv",
    "start_line": 12,
    "start_column": 1,
    "end_line": 348,
    "end_column": 9,
    "decl_line": 12,
    "decl_col": 8
  },
  "ports": [
    {
      "name": "clk",
      "dir": "input",
      "expr": "core_clk",
      "anchor": { "line": 14, "col": 24 }
    }
  ],
  "parameters": { "WIDTH": "32" },
  "link": "rtlbuddy://open?file=%2Fabs%2Fpath%2Falu.sv&line=12&col=8",
  "overlays": {
    "clock": { "clock": "core_clk", "group": "g0" },
    "reset": { "reset": "rst_n", "polarity": "low" }
  }
}
```

| Field           | Type              | Notes |
| --------------- | ----------------- | ----- |
| `id`            | string            | **Stable instance path**, dot-separated from `top`. Reproducible across runs given the same RTL. An instance inside a generate block carries its scope, named as slang and simulators name it (rtl-buddy-sch#209): `top.g[0].u_s` for loop iteration 0, `top.g.u_x` for a conditional block, `top.genblk2[1].u_w` for an unnamed one (IEEE 1800 § 27.6), and `top.g[*].u_s` for a loop whose bounds could not be evaluated. So an id may contain `[`, `]` and `*` as well as dots. |
| `module`        | string            | Module-type name this instance refers to. |
| `instance_name` | string \| null    | Source-level instance name, prefixed with its generate scope (`g[0].u_s`). `null` for the top node. |
| `is_blackbox`   | boolean           | `true` when the module wasn't in the filelist — viewers render with a dashed border. |
| `source`        | `source_block` \| null | Anchor for this node. `null` only for synthetic / blackbox nodes the extractor never saw. |
| `ports`         | array of `port`   | Per-port bindings at THIS instance (`expr` is what the parent connected). |
| `parameters`    | object            | Override → verbatim source slice (`"32"`, `"\"hello\""`, `` "`MAX_WIDTH" ``). Empty when none. |
| `link`          | string \| null    | `rtlbuddy://` URI (§4). `null` only when no source location is known. |
| `overlays`      | object            | Per-overlay metadata, keyed by overlay name. Missing keys mean no contribution; never an error. |
| `generate_condition` | string (optional) | **Present only** on an instance inside an `if` / `case` generate block whose condition could not be evaluated (rtl-buddy-sch#209). Every arm not ruled out is kept, and this carries the undecided guards joined with `&&` (`"USE_FAST"`, `"!(MODE == 2)"`) — only one alternative elaborates. Absent on every other node, so payloads without such arms are unchanged. |

### `source_block`

```jsonc
{
  "file": "/abs/path/alu.sv",
  "start_line": 12,
  "start_column": 1,
  "end_line": 348,
  "end_column": 9,
  "decl_line": 12,
  "decl_col": 8
}
```

Only `file` is required; every other field can be `null`. The
declaration anchor (`decl_line`, `decl_col`) is what the `link`
URI references — that's the cursor target editors jump to.

### `port`

```jsonc
{
  "name": "clk",
  "dir": "input",
  "expr": "core_clk",
  "anchor": { "line": 14, "col": 24 }
}
```

- `name` (string, required) — declared port name on the child module.
- `dir` (`"input" | "output" | "inout" | null`) — direction.
- `expr` (string | null) — net expression bound at instantiation;
  `null` when the port is declared but unconnected.
- `anchor` (object | null) — `{line, col}` for the binding site
  in the parent module.
- `port_kind` (`"wire" | "interface" | "interface_signal"`, optional)
  — discriminator for the port's source-level shape:
  - omitted (default `wire`) on scalar / vector signals with a
    `dir`.
  - `"interface"` on SystemVerilog interface ports
    (`test_mem_if.sub m`) whose interface body the producer
    couldn't resolve. The port carries no `dir`; the SPA renders
    it as an amber-tinted italic `▶▶` row and the wave overlay
    skips it.
  - `"interface_signal"` on the per-signal *flattening* of an
    interface port (e.g. `m.req`, `m.addr`). Carries a real `dir`
    pinned by the source modport (`modport sub(input a, b)` →
    `dir: "input"`); behaves like a normal wire for connectivity
    and wave-overlay purposes.
- `interface_type` (string | null, optional) — interface name (e.g.
  `"test_mem_if"`). Present only with `port_kind` of `"interface"`
  or `"interface_signal"`.
- `modport` (string | null, optional) — modport name (e.g. `"sub"`).
  May be `null` when the source declared a bare interface port
  without a modport. Present only with `port_kind` of `"interface"`
  or `"interface_signal"`.

Bundle interface ports (`port_kind == "interface"`) are
not value-badge-eligible (one literal next to a bundle would be
ambiguous). Flattened signals (`port_kind == "interface_signal"`)
are scalar and behave like wires.

Positional port connections on blackbox instances are intentionally
*excluded* from `ports[]` (they have no port name to bind to);
they still appear in the edge's `port_pairs[]` so the full
connection sequence is recoverable.

## 3. Edge objects

```jsonc
{
  "from": "soc_top.u_cpu",
  "to": "soc_top.u_cpu.u_alu",
  "port_pairs": [
    ["alu_out", "out"],
    ["alu_in",  "in"]
  ],
  "overlays": {
    "clock": { "crossing": false }
  }
}
```

| Field        | Type                            | Notes |
| ------------ | ------------------------------- | ----- |
| `from`       | string                          | Parent `node.id`. |
| `to`         | string                          | Child `node.id`. |
| `port_pairs` | array of `[expr, child_port]`   | Tuples of `[net_expr_at_parent, child_port_name]`. The wave→view joiner (Phase 9) traces signals across hierarchy levels through these. Either element can be `null` (positional connection, dangling port). |
| `overlays`   | object                          | Per-overlay edge metadata. `clock.crossing: true` marks a CDC edge; `reset.crossing: true` an RDC edge. |

#### `overlays.clock` on an edge

Present only when an async crossing lands on the edge's `to` node:

```jsonc
"clock": {
  "crossing": true,
  "hazard": false,
  "pairs": [
    {"src_clock": "clk_a", "dst_clock": "clk_b", "flops": 2,
     "hazard": false, "synchronizers": ["2ff", "handshake"]}
  ]
}
```

- `crossing` (bool) — always `true` when the block is present: a CDC
  crossing lands here, whatever its verdict.
- `hazard` (bool, rtl-buddy-sch#211) — `false` only when every crossing
  on the edge is recognised-safe: the domain map (schema 1.2) names a
  `synchronizer` scheme for it **and** its post-waiver `findings` list
  is empty. `true` otherwise, including for every crossing from a 1.1
  map. The SPA draws `hazard: false` edges solid teal and the rest as
  the dashed `⚠CDC` red; a block without the key (a view.json from
  before the field) is read as `hazard: true`.
- `pairs[]` — one entry per `(src_clock, dst_clock)`, sorted. `flops`
  counts every crossing in the pair. `hazard` is the same verdict per
  pair; `synchronizers` lists, sorted, the raw scheme names of the
  pair's recognised-safe crossings (`[]` when it has none). A pair can
  be `hazard: true` and still name schemes when only some of its
  crossings are clean.

## 4. The `rtlbuddy://` URI

```
rtlbuddy://open?file=<urlencoded-abs-path>&line=<n>&col=<n>
```

- **Scheme**: `rtlbuddy`
- **Authority/host**: `open` — the only verb today; reserved space
  for future verbs like `select`, `highlight`.
- **Query parameters**:
  - `file` (required) — absolute path, URL-encoded.
  - `line` (required) — 1-based line.
  - `col` (optional) — 1-based column.

The hub (Phase 10b, `rtl-buddy/rtl_buddy#115`) is the URI handler:
when an editor clicks the link, the hub translates it to a
`select.src` event and broadcasts it to all connected clients
(see [`hub-protocol.md`](hub-protocol.md)). Outside the hub
context, the URI is informational — the OSC-8 tree wraps each
instance name in this URI so terminal click-through works
naturally.

URIs are emitted with `urllib.parse.quote` over the file path so
spaces and unicode survive copy-paste.

## 5. Determinism

`view.json` is byte-identical across runs over the same RTL:

- `nodes[]` is sorted by `id`.
- `edges[]` is sorted by `(from, to)`.
- `overlays_present[]` is sorted alphabetically.
- Within each `node.overlays.<name>` object, the producer (overlay
  module) is responsible for stable ordering of its own keys.
- `parameters` is a JSON object; order is preserved insertion
  order from the source.

Golden tests downstream rely on this — don't introduce hash-order
iteration into emitted bytes.

## 6. `overlays_present` and per-node `overlays`

Two complementary views of overlay state:

- `overlays_present` (top-level) — *which* overlays contributed to
  this payload. A viewer reads this to decide which JS modules to
  load and which controls to render.
- `node.overlays.<name>` / `edge.overlays.<name>` — *what* each
  overlay contributed for *this* node/edge.

A missing `node.overlays.coverage` doesn't mean "coverage is off";
it means "the coverage overlay had no metadata for this specific
node" (e.g. an uncovered subtree, a blackbox). Distinguish from
"coverage overlay not loaded" via `overlays_present`.

### Shape of `node.overlays.<name>` per built-in

The built-ins document their per-node payload in their own source.
A flavour:

```jsonc
"clock":  { "clock": "core_clk", "group": "g0" }
"reset":  { "reset": "rst_n", "polarity": "low",
            "synchroniser": false }
"coverage": { "lines":    { "covered": 124, "total": 138, "pct": 89.9 },
              "branches": { "covered": 22,  "total": 30,  "pct": 73.3 },
              "toggles":  { "covered": 78,  "total": 96,  "pct": 81.3 },
              "coverview_link": "http://localhost:5173/#/blk%2Ffifo.sv?L=42" }
"phys":   { "cell_count": 2, "area_um2": 5.586,
            "leakage_uw": 0.0174, "internal_uw": 0.0714,
            "switching_uw": 0.0, "dynamic_uw": 0.0714,
            "total_uw": 0.0888, "leaf_instances": 1,
            "subtree_leakage_uw": 0.0965, "subtree_internal_uw": 2.3514,
            "subtree_switching_uw": 0.0675, "subtree_dynamic_uw": 2.4189,
            "subtree_total_uw": 2.5154, "subtree_leaf_instances": 2 }
```

The `coverage` block (Phase 6, #20) is joined by the defining
module's source range, so all instances of one module share a
rollup; channels with no LCOV units in range are omitted, and a
node with no data at all carries no block. The companion
`overlay_meta.coverage` envelope block records `source`,
`url_base`, and the `metric` channel the viewer's heatmap tint
should use.

The `phys` block (Phase 7b,
[rtl-buddy/rtl-buddy-sch#22](https://github.com/rtl-buddy/rtl-buddy-sch/issues/22))
carries two channels joined two different ways, and the asymmetry
is the producer's rather than ours:

- **area / cells** come from the physical model's per-RTL-module
  row of the same name as `node.module`. `area_um2` **already
  rolls the submodules up**, so it is a subtree figure as given
  and there is deliberately **no self counterpart**: un-rolling it
  means subtracting the children's areas, and the view carries no
  instance multiplicity, so an instance array or a generate loop
  would over-report. `cell_count` does *not* roll up — it counts a
  submodule instance as one cell — so there is no subtree cell
  count either.
- **power** comes from the model's per-leaf-instance rows,
  attributed to their nearest enclosing hierarchy node; the bare
  keys are this scope's own rows and the `subtree_*` keys are the
  roll-up. `dynamic_uw` is `internal + switching` (no producer
  writes that column).

Keys are **omitted, never nulled**, when the half behind them was
not measured — a half-filled model must not read as a design that
burns nothing. All of it is optional: a node the model said
nothing about carries no block. The companion `overlay_meta.phys`
envelope records the source paths, `model_top` / `view_root` /
`join_root`, `attached`, `units`, which `halves` the run filled,
the producer's own `totals` beside this overlay's `rollup` of the
rows, the matched/unmatched row counts for both channels
(`unmatched_instance_rows`, `unmatched_module_rows` +
`unmatched_module_names`), and `notes` — whole sentences a surface
shows the user. The `rollup` block keeps the same omitted-never-nulled
rule, so it is `{}` when there was nothing to roll up. The envelope is
emitted even when the join attached nothing — "this model is of
another design" is exactly what a viewer has to be able to say — and
in that case `node.overlays.phys` is absent from **every** node,
area included, because the area join is by name and would otherwise
paint a module the two designs happen to share.
[`phys-overlay.md`](phys-overlay.md) is the full contract.

Third-party overlays own their own per-node and per-edge key
shapes — keep them stable across `schema_version` minors.

## 7. JSON Schema validation

[`schemas/view-v1.json`](../schemas/view-v1.json) is a Draft
2020-12 schema that any payload must satisfy. The producer
validates outputs against it implicitly via the fixture test
suite, so a broken renderer surfaces at PR time. Consumers
should validate too — `jsonschema>=4.21` is a runtime dependency
of rtl-buddy-view itself for exactly this reason.

```python
import json
import jsonschema

schema = json.loads(Path("schemas/view-v1.json").read_text())
payload = json.loads(Path("view.json").read_text())
jsonschema.validate(payload, schema)
```

Major-version mismatches are a *consumer* concern — gate on
`payload["schema_version"].split(".")[0] == "1"` and fail loudly
if it isn't.

## 8. Stability guarantees

The following are pinned for the lifetime of v1.x and may not
change without a major bump:

1. **Stable IDs.** `node.id` is the elaborated instance path, dot-
   separated from `top`. Two runs over unchanged RTL produce
   identical IDs.
2. **Source anchors on every node** (except `is_blackbox` nodes
   the extractor never saw): absolute `file` path plus line/column
   ranges. Required by coverage range-aggregation (Phase 6) and
   editor handoff (Phase 10).
3. **`link` URI on every node** with a known source location.
   Scheme is `rtlbuddy://`, host is `open`, query carries `file`,
   `line`, optional `col`.
4. **Per-overlay metadata under `overlays`** keyed by overlay
   `name`. Missing keys are not errors.

Adding keys at any level is *not* a breaking change. Removing or
retyping any of the above *is*.

## 9. Versioning policy

- **Minor bump** (`1.0` → `1.1`): purely additive. New optional
  fields, new overlays, new metadata keys under `overlays`. v1.0
  consumers parse v1.1 payloads correctly by ignoring unknown
  keys. The v1.1 bump (issue #99) added envelope-level `dut_top`
  and `tb_top` strings.
- **Major bump** (`1.x` → `2.0`): any field rename, retype, or
  removal. The schema file is republished as `view-v2.json`; the
  v1 schema stays in the tree for the deprecation window. The
  producer emits both for at least one minor of rtl-buddy-view
  before v1 is retired.

When v2 is first proposed, file an issue describing the breaking
change and the migration window before merging the producer-side
change.

## 10. Related docs

- [`overlays.md`](overlays.md) — protocol for writing a third-party
  overlay whose data lands under `node.overlays.<name>`.
- [`phys-overlay.md`](phys-overlay.md) — the `phys` block above, its
  two joins and the `overlay_meta.phys` envelope, in full.
- [`elk-json-v1.md`](elk-json-v1.md) — the schematic payload
  embedded at `layout.elk` (§1.2) and emitted standalone by
  `--format elk`.
- [`hub-protocol.md`](hub-protocol.md) — hub event schema. The
  `link` URIs in `view.json` are dispatched as `select.src` events
  by the hub.
- README — user-facing `--format json` quick reference.
