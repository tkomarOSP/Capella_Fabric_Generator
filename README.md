# Capella Fabric Generator

**Bridge Capella MBSE models to generative AI — web app and MCP server.**

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B-blue)](https://www.python.org/)

The Capella Fabric Generator converts Capella systems engineering models into structured YAML "fabric" representations that any LLM (Claude, ChatGPT, Gemini, Copilot, Grok) can read and reason over. It also supports writing model changes back — enabling AI-assisted MBSE workflows.

Two complementary interfaces are provided:

| Interface | Port | Use Case |
|-----------|------|----------|
| **Web Application** (Flask) | 8000 | Interactive upload, browse by phase/name, download YAML |
| **MCP Server** (FastMCP) | 8001 | Claude and other MCP clients — full read/write access via GitHub repos |

---

## Features

- Browse Capella model objects by ARCADIA phase (OA / SA / LA / PA) and type
- Generate YAML fabric consumable by any LLM
- Apply declarative patches back to the model with auto-injected Capella types
- Full git integration — clone model repos from GitHub, commit changes, push back
- Support for multi-library models (cross-reference dependency repos)
- Quality scan: detect unnamed elements and unallocated functions
- Session-based architecture — clean temp directories, no persistent model state on server
- Data-modeling support: browse and create Classes, Associations, Exchange Items/Exchange Item Elements, and primitive Data Types — not just OA/SA/LA/PA structure
- Diagram browsing is model-wide, including CDB (Class Diagram Blank / data) diagrams
- New Properties/Exchange Item Elements get default Min/Max Cardinality auto-stamped, matching Capella Studio

---

## Quick Start

### Prerequisites

- Python 3.11+
- [Capella_Tools](https://github.com/tkSDISW/Capella_Tools) checked out alongside this repo (or set `CAPELLA_TOOLS_PATH`)
- A Capella model in a GitHub repository (for MCP use) or as a `.zip` archive (for web use) — see [capella_fabric_generator_model](https://github.com/tkomarOSP/capella_fabric_generator_model) for a Capella 7.0.1 example model

```bash
git clone https://github.com/tkomarOSP/Capella_Fabric_Generator
cd Capella_Fabric_Generator
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # set SECRET_KEY and CAPELLA_TOOLS_PATH
```

### Web Application

```bash
python app.py          # development
# or
gunicorn wsgi:app -w 2 -b 0.0.0.0:8000   # production
```

Open `http://localhost:8000/` → upload a `.zip` Capella archive → browse or enter UUIDs → download YAML fabric.  
In-app documentation is available at `/help`.

### MCP Server

```bash
python mcp_server.py   # listens on localhost:8001
```

Configure Claude Desktop (`~/.claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "capella-fabric": {
      "url": "https://mcp.innovatingwithcapella.com/mcp"
    }
  }
}
```

Or point to a local instance: `"url": "http://localhost:8001/mcp"`.

---

## MCP Tools Reference

All tools (except `list_object_types` and `clone_capella_repo`) require a `session_id` obtained from `clone_capella_repo`.

| Tool | Description |
|------|-------------|
| `clone_capella_repo` | Clone a GitHub Capella model repo; returns `session_id`. Accepts `branch`, `include_realized`, `include_realizing`. |
| `add_dependency_repo` | Register a library repo the main model references (call before browsing multi-library models). |
| `list_object_types` | Return all valid phase / object_type combinations. No session required. |
| `browse_model` | List all objects of a given type within a phase (e.g., all Functions in SA). |
| `search_model_objects` | Name substring search within a phase/type (case-insensitive). |
| `resolve_model_uuids` | Resolve a list of UUIDs to model objects and cache them for fabric generation. |
| `generate_fabric` | Generate YAML fabric for the resolved UUIDs in the session. |
| `apply_model_patch` | Apply a declarative YAML patch to the model, save, and git-commit. |
| `push_model_changes` | Push committed changes back to the remote GitHub repository. |
| `verify_model` | Scan a phase for quality issues: unnamed elements and unallocated functions. |
| `cleanup_session` | Delete the cloned repo and all temp files for the session. |

**Typical read workflow:** `clone_capella_repo` → (`add_dependency_repo`) → `list_object_types` → `browse_model` / `search_model_objects` → `resolve_model_uuids` → `generate_fabric` → `cleanup_session`

**Typical write workflow:** clone → browse/search → `apply_model_patch` → `verify_model` → `push_model_changes` → cleanup

---

## Patch YAML Conventions

`apply_model_patch` uses [py-capellambse's declarative format](https://dsd-dbs.github.io/py-capellambse/). Target elements with `!uuid`, use `extend:` to add children and `set:` to update attributes. Use `promise_id:` / `!promise` for forward references within the same patch.

The server **pre-processes patch YAML** and auto-injects three categories of `_type` — you may omit them entirely:

### 1. Function and activity types

Derived from the parent object's Capella phase:

| Parent phase | `extend:` attribute | Auto-injected `_type` |
|---|---|---|
| OA | `activities`, `owned_activities` | `OperationalActivity` |
| SA | `functions`, `owned_functions` | `SystemFunction` |
| LA | `functions`, `owned_functions` | `LogicalFunction` |
| PA | `functions`, `owned_functions` | `PhysicalFunction` |

```yaml
- parent: !uuid <sa-component-uuid>
  extend:
    functions:
      - name: Process Sensor Input    # _type: SystemFunction injected automatically
      - name: Validate Data
```

### 2. Component types

Derived from the parent object's Capella phase. Without `_type`, capellambse creates malformed `Part` objects instead of component elements.

| Parent phase | `extend:` attribute | Auto-injected `_type` |
|---|---|---|
| SA | `components` | `SystemComponent` |
| LA | `components` | `LogicalComponent` |
| PA | `owned_components` | `PhysicalComponent` |

```yaml
- parent: !uuid <pa-component-uuid>
  extend:
    owned_components:
      - name: Steering Cylinder LH Node    # _type: PhysicalComponent injected
        nature: NODE                        # NODE or BEHAVIOR — set explicitly
```

### 3. Property value types

Derived from the Python value type after YAML parsing. The standard pattern is one `PropertyValueGroup` per property with named children (`units`, `value`, `max_value`, `min_value`, `nominal_value`):

| Python value type | Auto-injected `_type` |
|---|---|
| string — e.g. `kg`, `W` | `StringPropertyValue` |
| float — e.g. `12.5` | `FloatPropertyValue` |
| integer — e.g. `100` | `IntegerPropertyValue` |
| boolean — `true` / `false` | `BooleanPropertyValue` |
| group container | `PropertyValueGroup` |

```yaml
- parent: !uuid <component-uuid>
  extend:
    property_value_groups:
      - name: Mass                  # PropertyValueGroup _type injected
        property_values:
          - name: units
            value: kg               # str → StringPropertyValue
          - name: value
            value: 12.5             # float → FloatPropertyValue
          - name: max_value
            value: 15.0
      - name: Power
        property_values:
          - name: units
            value: W
          - name: value
            value: 45               # int → IntegerPropertyValue
          - name: nominal_value
            value: 40
```

Explicit `_type` values in the patch are always respected; auto-injection only applies when `_type` is absent.

Creating a `property_value_groups:` entry this way also automatically writes the group's back-reference onto the parent's `applied_property_value_groups` in the same patch — Capella requires both the containment child *and* that back-reference to treat a group as actually applied, and the server now emits both from a single patch. No follow-up patch is needed.

### PA-phase component containment

At the PA phase, always use `owned_components:`, not `components:` — `PhysicalComponent.components` is a deprecated, non-model-coupled property on current capellambse, and extending it raises `"not model-coupled"`. `owned_components:` is the real containment. (On older capellambse installs that predate this split, `components:` is already the real containment and works fine as-is — the server detects which shape the loaded model's classes support and only rewrites `components:` -> `owned_components:` when the split exists.)

### OA interactions: supported, with the `exchange:` form

An interaction between two operational activities can be created declaratively. Give the two endpoints and nothing else — the server computes the owner:

```yaml
- exchange:
    name: Charger State
    description: The charger's current state, each second
    source: !uuid <source-activity-uuid>
    target: !uuid <target-activity-uuid>
```

There is no `parent:`, and that is the point. Capella files a `FunctionalExchange` under the **lowest common ancestor** of its endpoints, not under either endpoint, so writing the canonical `parent:`/`extend: exchanges:` form means knowing the activity tree — exactly what a declarative format should spare the author.

Optional keys: `owner: !uuid <activity>` files it higher than the computed ancestor (it must still contain both endpoints), `promise_id:` lets a later entry in the same patch reference it, and `summary:` passes through.

Three things are checked before anything is written, because `FunctionalExchange.source`/`.target` are unconstrained references that capellambse will not validate — it will happily point an exchange at a component, or at nothing:

- Both endpoints must resolve, and must be operational activities. A missing uuid and a wrong-class uuid get different errors, because the fixes differ.
- Endpoints must be `!uuid`. An untagged value is refused rather than written through as an unvalidated reference.
- An endpoint created in the *same* patch (`!promise`) is not supported yet — create the activities in one patch and wire them in the next.

After creating, the exchange's source, target and owner are read back and compared with what the patch asked for. A mismatch returns an error and **nothing is saved**: `apply_model_patch` opens a fresh model and `model.save()` is the only write, so a failed check leaves the working copy byte-identical.

`description` is an HTML field (`HTMLStringPOD`). Plain text is escaped for you — without that, a word in angle brackets is parsed as a tag and silently dropped.

### Ports, exchanges and physical links at SA, LA and PA

Three patches, each using the uuids the one before it returned under `created`:

| Level | 1. Elements | 2. Ports | 3. Connections |
|---|---|---|---|
| Functions | `functions:` | `outputs:`, `inputs:` | functional exchange |
| Components | `components:` | `ports:` with `orientation:` | component exchange |
| Nodes | components, at PA with `nature: NODE` | `physical_ports:` | physical link |

```yaml
# Patch 2: ports. A promise_id makes the response return the uuid.
- parent: !uuid <function-uuid>
  extend:
    outputs: [{name: Exhaust Temperature, promise_id: t_out}]
- parent: !uuid <component-uuid>
  extend:
    ports: [{name: CAN, orientation: INOUT, promise_id: can}]
- parent: !uuid <node-uuid>
  extend:
    physical_ports: [{name: Harness J1, promise_id: j1}]
```

```yaml
# Patch 3: connections. The ports decide which kind is created.
- exchange:
    name: Exhaust Temperature
    source: !uuid <port-uuid>
    target: !uuid <port-uuid>
```

- Ports are never created for you. They are the interface that replicas (REC/RPL) reuse, so propose them to the engineer first. One port can carry several connections. Existing ones are listed by `browse_model` as "Function Port", "Component Port" and "Physical Port", and a name search also matches the owner.
- Both ends must be the same kind of port, in the same layer, on two different elements.
- A functional exchange runs from an output port to an input port, never between a function and one that contains it.
- A component exchange must not start at an IN port or end at an OUT port. Between a component and one inside it, the server creates a **delegation**, and both ports must face the same way.
- A physical link at PA joins nodes.
- The owner is the lowest common ancestor. `owner: !uuid <uuid>` files it higher.
- A component used in several places (more than one Part) is refused: draw that one in Capella.

Every connection is read back before saving, and any refusal leaves the model unchanged. OA entity communication means are still drawn in Capella.

### Deploying a PA behavior onto a node

```yaml
- deploy: {behavior: !uuid <component-uuid>, node: !uuid <component-uuid>}
```

Both must already exist. A behavior that is already deployed is moved in Capella, not here.

### State machines

Built on a component (an entity at OA), with trigger events under the layer's data package. Ends are `!promise` within the patch or `!uuid`:

```yaml
- parent: !uuid <data-package-uuid>
  extend:
    state_events:
      - {_type: TimeEvent, name: Brew Timeout, kind: AFTER, promise_id: te}
      - {_type: ChangeEvent, name: Water at Temp, promise_id: ce}
- parent: !uuid <component-uuid>
  extend:
    state_machines:
      - name: Brew Controller states
        regions:
          - name: Default Region
            states:
              - {_type: InitialPseudoState, name: Start, promise_id: s0}
              - {name: Idle, promise_id: idle}
              - {name: Heating, promise_id: heat}
            transitions:
              - {name: Power on, source: !promise s0, destination: !promise idle}
              - {name: Heat, source: !promise idle, destination: !promise heat,
                 triggers: [!promise ce], effects: [!uuid <function-uuid>], promise_id: t1}
              - {name: Timed out, source: !promise heat, destination: !promise idle,
                 triggers: [!promise te]}
- guard: {transition: !promise t1, text: "WaterTemp < 92 C"}
- expression: {event: !promise te, text: "240 s"}
```

- A state is a State unless `_type:` says Mode, InitialPseudoState, FinalState and so on. A machine holds States or Modes, not both.
- Triggers are time or change events, exchange items or exchanges. Effects are functions, exchanges or exchange items.
- `guard:` and `expression:` write the text Capella shows in brackets on the transition. A second one replaces the text, which also fills an empty guard the engineer created in Capella. capellambse cannot write this text itself, so the server stores it the way Capella does.
- The server adds what Capella adds on creation: each region's list of its states, and an empty sub-region in each State and Mode.
- Refused, leaving the model unchanged: a transition into an initial state, a second one out of it, ends in another state machine, and a trigger or effect of the wrong kind.
- Propose the states and transitions to the engineer before writing them. The MSM diagram is laid out in Capella.
- `browse_model` lists "State Machine", "State", "Transition" (with `from` and `to`) and "State Event". The fabric of a machine has one row per transition: source, destination, triggers, guard text and effects. `null` means no guard and `[]` means no trigger.

### Exchange Items, Exchange Item Elements, Classes, and Associations

Browsable via `browse_model`/`search_model_objects` as object types `"Data Package"`, `"Class"`, `"Association"`, `"Exchange Item"`, `"Exchange Item Element"`, and `"Data Type"` in any phase (searched model-wide regardless of which phase you pass — these data-modeling elements live under a `DataPkg`, not scoped to one architecture layer). `"Property"` (a Class member / Association end) is deliberately not independently browsable — discover it via its owning Class or Association, the same way ports aren't independently browsable either.

`"Data Type"` covers a model's primitive types (`Integer`, `Boolean`, `Float`, `String`, `Byte`, `Char`, etc. — usually living in a `Predefined Types` `DataPkg`), previously undiscoverable by any means other than manually finding the UUID in Capella Studio: `list_object_types()` had no datatype category, `browse_model(object_type="Data Type")` hard-errored, and `search_model_objects(object_type="Class", ...)` never matched them since primitive types are a different Capella metaclass entirely, not `Class` instances. Once resolved (by `!uuid` from a `Data Type` browse result), referencing one in a `Class` property's `type:` already worked fine — the gap was purely discovery, not application.

### `"Diagram"` browsing is model-wide, not layer-scoped

`browse_model(object_type="Diagram", phase=<any>)` returns every diagram in the model regardless of which phase you pass — including CDB (Class Diagram Blank / data) diagrams, which previously never appeared from *any* phase. Root cause: capellambse's per-layer `diagrams` accessors (`m.oa.diagrams`/`m.sa.diagrams`/etc.) look layer-scoped but actually just filter by a fixed **viewpoint** string ("Operational Analysis"/"System Analysis"/"Logical Architecture"/"Physical Architecture") baked into each accessor — CDB diagrams have viewpoint `"Common"`, matching none of the four, so they were invisible everywhere, not excluded by phase. Fixed by constructing an unscoped `DiagramAccessor(viewpoint=None)` directly instead of going through any single layer's fixed-viewpoint accessor.

Naming and describing any of these — including `FunctionalExchange` — works today via plain `set: name:`/`set: description:`, with no special handling needed. Creating the full chain works in one patch, verified end-to-end against a real model:

```yaml
- parent: !uuid <functional-exchange-uuid>
  set:
    description: Fault code telemetry from the outdoor unit.

- parent: !uuid <datapkg-uuid>
  extend:
    exchange_items:
      - promise_id: ei1
        name: Fault Code
        elements:
          - name: code_value
            type: !uuid <class-uuid>       # or !promise a Class created earlier in the same patch

- parent: !uuid <functional-exchange-uuid>
  extend:
    exchanged_items:
      - !promise ei1                        # allocates the ExchangeItem -- a reference, not nested creation
```

Creating a `Class` (`extend: classes:` under a `DataPkg`), a `Property` on it (`extend: owned_properties:` — despite `owned_properties` being a `Filter` over the real `Classifier.owned_features` containment, it works correctly and does not need the `owned_features:` workaround this might suggest by analogy to the PA-component gotcha above), and an `Association` connecting two classes (`extend: associations:` under a `DataPkg`, with nested `extend: members:` Property ends, each `type: !uuid <class-uuid>` or `!promise`) all work the same way, with no `_type` injection needed for any of them.

### Cardinality on new Properties and Exchange Item Elements

New `Property`/`ExchangeItemElement` children (via `properties:`/`owned_properties:`/`owned_features:`, or `elements:` under an `exchange_items:` entry or directly on an `ExchangeItem`) now get `min card: 1` / `max card: 1` stamped automatically — matching what Capella Studio itself defaults to when a human adds the same kind of object by hand, which `apply_model_patch` previously left unset entirely (confirmed via independent testing: a manually-created property/element always got explicit `1`/`1`; a patch-created one showed no cardinality line at all, `aggregation kind: UNSET`).

Both `min_card`/`max_card` are `Single`-wrapped Containment references to a whole `LiteralNumericValue` object, not a plain int — capellambse's generic `decl` engine can append into lists or mutate an *existing* sub-object's fields, but has no way to create a brand-new object into an empty `Single` container from patch YAML at all (confirmed: `extend: min_card: [...]` fails as "not a list"; `set: min_card: 1`/`set: min_card: {...}` both fail too, and the exact same failure happens even bypassing the YAML engine entirely via direct Python attribute assignment). The only way found: after `decl.apply()` creates the real object, assign `capellambse.model.NewObject("LiteralNumericValue", value="1")` directly via Python. `apply_model_patch` now does this automatically for every new Property/ExchangeItemElement that doesn't already specify its own `min_card`/`max_card`.

**Still not supported: an explicit *custom* cardinality value in the patch YAML itself** (e.g. `min_card: 0` for an optional property) — the underlying limitation above still applies to any value other than the auto-stamped 1/1 default. Set a non-default Min/Max Card in the Capella desktop editor instead.

`generate_fabric` renders the full chain with dedicated templates (not just the generic fallback): `Class` shows its properties (each resolved to its type) and superclass if any; `Property` shows its resolved type, cardinality, aggregation kind, and owning Association if any; `Association` shows its member ends with each end's connected class resolved inline; `ExchangeItemElement` additionally renders `kind`, `direction`, `is_composite`, `referenced_properties`, and Min/Max Card (previously missing entirely).

---

## Claude Integration — System Prompt

The full system prompt for Claude (or any MCP-capable client) is maintained at
[docs/Capella_Fabric_Generator_System_Prompt_v1.md](docs/Capella_Fabric_Generator_System_Prompt_v1.md).
Copy it into your Claude Project Instructions, then fill in your GitHub PAT and
model repo URL in the **Section 1 — User Configuration** block at the top.

It also has a live hosted copy that always reflects the current revision:
**https://app.cartenza.ai/system-prompt/system-engineer-capella**

---

## Web Application

The Flask web app provides an interactive interface for engineers who prefer a browser workflow:

1. **Upload** — drag-and-drop or browse for a Capella `.zip` project archive
2. **Browse or Enter UUIDs** — two entry modes:
   - *Browse by name*: select phase → object type → name search → check boxes
   - *Direct UUID entry*: paste one or more UUIDs
3. **Generate** — produces a YAML fabric file
4. **Download** — save the `.yaml` for use with any LLM

In-app help with workflow documentation is available at `/help`.

---

## Deployment

Full step-by-step instructions for Ubuntu 22.04 are in [deploy/README.md](deploy/README.md), covering:

- System packages and Python 3.11 venv
- systemd services for both the Flask app and MCP server (`deploy/*.service`)
- nginx reverse proxy configs for both services (`deploy/nginx*.conf`)
- Automatic session cleanup via cron (`deploy/cleanup_sessions.sh`)

The reference deployment runs at:
- `https://fabric.innovatingwithcapella.com/` — web application
- `https://mcp.innovatingwithcapella.com/mcp` — MCP server

---

## Requirements

| Package | Version | Purpose |
|---------|---------|---------|
| `flask` | ≥ 3.0 | Web application framework |
| `capellambse` | ≥ 0.6 | Capella model loader and declarative patch engine |
| `gunicorn` | ≥ 21.0 | WSGI server for production deployment |
| `mcp[cli]` | ≥ 1.0 | Model Context Protocol server (FastMCP) |
| `gitpython` | ≥ 3.1 | GitHub repo cloning and git operations |

Also required: [Capella_Tools](https://github.com/tkSDISW/Capella_Tools) — Capella metamodel utilities.  
Set `CAPELLA_TOOLS_PATH` environment variable to its location (default: `C:\apps\.metadata\Capella_Tools`).

---

## License & Attribution

Copyright 2024–2026 Open Sun Power, LLC  
Licensed under the [Apache License 2.0](LICENSE)

**Third-party components:**
- [py-capellambse](https://github.com/DSD-DBS/py-capellambse) — DB InfraGO AG — Apache 2.0
- [OpenSans](https://fonts.google.com/specimen/Open+Sans) font — SIL Open Font License 1.1
