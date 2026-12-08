"""OBS-0002 Phase 3: elements, then ports, then connections, at every level.

Each step is its own patch, and each uses only the uuids the one before it
returned. Everything is read back from disk. Every refusal must leave the
files byte-identical.
"""
from _trail_power import check, contents, copy, refused, session, svc

aird = copy("ports")
S = session(aird)


def patch(text):
    result = svc.apply_patch(S, text)
    assert result["status"] == "ok", result
    return {c["promise_id"]: c["uuid"] for c in result.get("created", [])}


def opened():
    return svc.open_model(aird)


m = opened()
original = {p: {"fn": getattr(m, p).root_function.uuid, "pkg": getattr(m, p).component_pkg.uuid}
            for p in ("sa", "la", "pa")}
CLASSES = {"fe": "FunctionalExchange", "ce": "ComponentExchange", "pl": "PhysicalLink", "dg": "ComponentExchange"}

made = {}
for phase in ("sa", "la", "pa"):
    nature = lambda n: f", nature: {n}" if phase == "pa" else ""
    ids = patch(f"""
- parent: !uuid {original[phase]['fn']}
  extend:
    functions: [{{name: Sense, promise_id: f1}}, {{name: Decide, promise_id: f2}}]
- parent: !uuid {original[phase]['pkg']}
  extend:
    components:
      - {{name: Sensor, promise_id: c1{nature('BEHAVIOR')}}}
      - {{name: Controller, promise_id: c2{nature('BEHAVIOR')}}}
      - {{name: Sensor Box, promise_id: n1{nature('NODE')}}}
      - {{name: Controller Box, promise_id: n2{nature('NODE')}}}
""")
    check(f"{phase}: the patch returns the uuid of everything it made", len(ids) == 6, ids)
    ids |= patch(f"""
- parent: !uuid {ids['c2']}
  extend:
    components: [{{name: Filter, promise_id: c3{nature('BEHAVIOR')}}}]
""")
    ids |= patch(f"""
- parent: !uuid {ids['f1']}
  extend: {{outputs: [{{name: Reading, promise_id: fo}}]}}
- parent: !uuid {ids['f2']}
  extend: {{inputs: [{{name: Reading, promise_id: fi}}, {{name: Second, promise_id: fi2}}]}}
- parent: !uuid {ids['c1']}
  extend: {{ports: [{{name: Signal, orientation: OUT, promise_id: co}}]}}
- parent: !uuid {ids['c2']}
  extend: {{ports: [{{name: Signal, orientation: IN, promise_id: ci}}, {{name: Out, orientation: OUT, promise_id: cx}}]}}
- parent: !uuid {ids['c3']}
  extend: {{ports: [{{name: Signal, orientation: IN, promise_id: cd}}]}}
- parent: !uuid {ids['n1']}
  extend: {{physical_ports: [{{name: J1, promise_id: p1}}]}}
- parent: !uuid {ids['n2']}
  extend: {{physical_ports: [{{name: J2, promise_id: p2}}]}}
""")
    ids |= patch("".join(f"""
- exchange:
    name: {name}
    description: "Every 100 ms, <raw>"
    source: !uuid {ids[a]}
    target: !uuid {ids[b]}
    promise_id: {key}
""" for key, name, a, b in (("fe", "Reading", "fo", "fi"), ("fe2", "Reading Copy", "fo", "fi2"),
                            ("ce", "Signal", "co", "ci"), ("dg", "Signal In", "ci", "cd"),
                            ("pl", "Harness", "p1", "p2"))))
    made[phase] = ids

    m = opened()
    for key, (a, b, owner) in {"fe": ("fo", "fi", "fn"), "ce": ("co", "ci", "pkg"),
                               "dg": ("ci", "cd", None), "pl": ("p1", "p2", "pkg")}.items():
        got = m.by_uuid(ids[key])
        ends = [e.uuid for e in got.ends] if key == "pl" else [got.source.uuid, got.target.uuid]
        check(f"{phase}: {CLASSES[key]} {got.name!r} has its ends and owner",
              type(got).__name__ == CLASSES[key] and ends == [ids[a], ids[b]]
              and got.parent.uuid == (original[phase][owner] if owner else ids["c2"])
              and "&lt;raw&gt;" in str(got.description), (ends, got.parent))
    check(f"{phase}: kinds", (m.by_uuid(ids["ce"]).kind.name, m.by_uuid(ids["dg"]).kind.name,
                              m.by_uuid(ids["co"]).kind.name) == ("FLOW", "DELEGATION", "FLOW"))
    check(f"{phase}: new components have a Part, so Capella can draw them",
          all(len(m.by_uuid(ids[c]).representing_parts) == 1 for c in ("c1", "c2", "c3", "n1", "n2")))

    P = phase.upper()
    for kind, key, direction, count in (("Function Port", "fo", "OUT", 2), ("Component Port", "ci", "IN", 2),
                                        ("Physical Port", "p1", None, 1)):
        rows = {r["uuid"]: r for r in svc.search_by_name(m, P, kind, "")}
        row = rows.get(ids[key], {})
        check(f"{phase}: {kind} is listed with its direction and connections",
              (row.get("direction"), row.get("connections"), row.get("layer")) == (direction, count, P), row)
    for kind, key in (("Function Exchange", "fe"), ("Component Exchange", "ce"), ("Component Exchange", "dg"),
                      ("Physical Link", "pl")):
        rows = {r["uuid"]: r for r in svc.search_by_name(m, P, kind, "")}
        check(f"{phase}: {kind} is listed", rows.get(ids[key], {}).get("layer") in (P, "—") and ids[key] in rows,
              rows.get(ids[key]))
    check(f"{phase}: a port is found by its owner's name",
          ids["p1"] in {r["uuid"] for r in svc.search_by_name(m, P, "Physical Port", "sensor box")})
check("OA interactions are listed", len(svc.search_by_name(m, "OA", "Activity Exchange", "")) == 12)

# --- other shapes -----------------------------------------------------------
pa, la, sa = made["pa"], made["la"], made["sa"]
patch(f"""
- parent: !uuid {original['la']['pkg']}
  extend:
    exchanges: [{{name: By hand, source: !uuid {la['co']}, target: !uuid {la['ci']}}}]
    physical_links: [{{name: By hand too, ends: [!uuid {la['p1']}, !uuid {la['p2']}]}}]
""")
m = opened()
byhand = [e for e in m.la.component_pkg.exchanges if e.name == "By hand"]
check("a hand-written entry is accepted, and gets its kind", byhand and byhand[0].kind.name == "FLOW")
up = patch(f"- exchange: {{name: Higher, source: !uuid {la['ci']}, target: !uuid {la['cd']}, "
           f"owner: !uuid {original['la']['pkg']}, promise_id: x}}")
check("owner: files a connection higher", opened().by_uuid(up["x"]).parent.uuid == original["la"]["pkg"])
for label, text in (
    ("exchange:", f"- exchange: {{name: Out, source: !uuid {{i}}, target: !uuid {la['cx']}, promise_id: x}}"),
    ("by hand", f"""
- parent: !uuid {la['c2']}
  extend:
    component_exchanges: [{{name: Out, source: !uuid {{i}}, target: !uuid {la['cx']}, promise_id: x}}]
""")):
    inner_out = patch(f"""
- parent: !uuid {la['c3']}
  extend: {{ports: [{{name: Out, orientation: OUT, promise_id: i}}]}}
""")["i"]
    new = patch(text.replace("{i}", inner_out))["x"]
    got = opened().by_uuid(new)
    # Seen in Capella: the other order is accepted but never drawn.
    check(f"an outward delegation is stored outer to inner ({label})",
          (got.source.uuid, got.target.uuid, got.kind.name) == (la["cx"], inner_out, "DELEGATION"))
std = patch(f"""
- parent: !uuid {la['c1']}
  extend: {{ports: [{{name: Api, kind: STANDARD, promise_id: s1}}]}}
- parent: !uuid {la['c2']}
  extend: {{ports: [{{name: Api, kind: STANDARD, promise_id: s2}}]}}
""")
asm = patch(f"- exchange: {{name: Api, source: !uuid {std['s1']}, target: !uuid {std['s2']}, promise_id: x}}")
check("STANDARD ports make an ASSEMBLY", opened().by_uuid(asm["x"]).kind.name == "ASSEMBLY")
nested = patch(f"""
- parent: !uuid {original['pa']['fn']}
  extend:
    functions: [{{name: Outer, promise_id: o, functions: [{{name: Inner, promise_id: i}}]}}]
""")
inner = opened().by_uuid(nested["i"])
check("PA child functions nest", type(inner).__name__ == "PhysicalFunction" and inner.parent.uuid == nested["o"])
check("no component was stored inside a function", svc._components_in_functions(opened()) == 0)

# --- refusals ---------------------------------------------------------------
files = contents(aird)
m = opened()
activity = m.oa.all_activities[1].uuid
entity = next(e.uuid for e in m.oa.all_entities)


def no(label, text, *words):
    refused(label, lambda: svc.apply_patch(S, text), *words)
    assert contents(aird) == files, f"{label}: files changed"


def wire(a, b, extra=""):
    return f"- exchange: {{name: X, source: !uuid {a}, target: !uuid {b}{extra}}}"


no("a function instead of a port", wire(la["f1"], la["fi"]), "not a port", "Reading", la["fo"])
no("an element with no ports", wire(nested["i"], pa["fi"]), "It has no ports")
no("an activity to a port", wire(activity, la["fi"]), "not an OperationalActivity")
no("different kinds of port", wire(la["fo"], la["ci"]), "same kind of port")
no("different layers", wire(sa["fo"], la["fi"]), "same layer")
no("both ends on one element", wire(la["cx"], la["ci"]), "two different elements")
no("input to output", wire(la["fi"], la["fo"]), "output port to an input port")
no("a component exchange the wrong way", wire(la["ci"], la["co"]), "wrong way")
no("a delegation facing two ways", wire(la["cx"], la["cd"]), "delegation", "same way")
no("FLOW to STANDARD", wire(la["co"], std["s2"]), "same kind")
no("an owner that holds neither end", wire(la["co"], la["ci"], f", owner: !uuid {la['n1']}"), "must contain both")
no("a package as a function exchange's owner",
   wire(la["fo"], la["fi"], f", owner: !uuid {m.la.function_pkg.uuid}"), "cannot be owned")
no("a promise as an end", "- exchange: {name: X, source: !promise a, target: !uuid " + la["fi"] + "}",
   "SAME patch", "created")
no("an exchange nested in a new component", f"""
- parent: !uuid {original['pa']['pkg']}
  extend:
    components: [{{name: N, nature: NODE, component_exchanges: [{{name: Loose}}]}}]
""", "nested inside")
no("an exchange under sync:", f"""
- parent: !uuid {original['pa']['pkg']}
  sync:
    exchanges: [{{find: {{name: Loose}}}}]
""", "outside extend:")
no("a hand-written exchange with no target", f"""
- parent: !uuid {original['la']['pkg']}
  extend: {{exchanges: [{{name: Loose, source: !uuid {la['co']}}}]}}
""", "no valid target")
no("a hand-written exchange to a component", f"""
- parent: !uuid {original['la']['pkg']}
  extend: {{exchanges: [{{name: Loose, source: !uuid {la['co']}, target: !uuid {la['c2']}}}]}}
""", "not a port")
no("a hand-written exchange with the wrong kind", f"""
- parent: !uuid {original['la']['pkg']}
  extend: {{exchanges: [{{name: K, kind: DELEGATION, source: !uuid {la['co']}, target: !uuid {la['ci']}}}]}}
""", "must have kind FLOW")
no("a link with one end", f"""
- parent: !uuid {original['la']['pkg']}
  extend: {{physical_links: [{{name: L, ends: [!uuid {la['p1']}]}}]}}
""", "needs ends")
no("a link in the wrong attribute", f"""
- parent: !uuid {original['la']['pkg']}
  extend: {{exchanges: [{{name: L, source: !uuid {la['p1']}, target: !uuid {la['p2']}}}]}}
""", "physical_links:")
no("an entity's communication means", f"""
- parent: !uuid {entity}
  extend: {{component_exchanges: [{{name: L, source: !uuid {entity}, target: !uuid {entity}}}]}}
""", "not a port")


def port(parent, attr, body):
    return f"- parent: !uuid {parent}\n  extend: {{{attr}: [{{{body}}}]}}"


no("a component port with no direction", port(la["c1"], "ports", "name: P"), "needs orientation")
no("...written through owned_features", port(la["c1"], "owned_features", "_type: ComponentPort, name: P"),
   "needs orientation")
no("a port with no name", port(la["f1"], "outputs", "promise_id: q"), "has no name")
no("a physical port on a behavior", port(pa["c1"], "physical_ports", "name: P"), "belong on nodes")
no("...on a new behavior", port(original["pa"]["pkg"], "components",
                               "name: B, nature: BEHAVIOR, physical_ports: [{name: P}]"), "belong on nodes")
no("...on a promised behavior", port(original["pa"]["pkg"], "components", "name: B, nature: BEHAVIOR, promise_id: b")
   + "\n- parent: !promise b\n  extend: {physical_ports: [{name: P}]}", "belong on nodes")
no("a component inside a function", port(original["pa"]["fn"], "functions", "name: F, promise_id: f")
   + "\n- parent: !promise f\n  extend: {functions: [{name: G, _type: PhysicalComponent}]}", "inside a function")

# A link between ports that are already there, but on a behavior.
work = copy("behavior")
m = svc.open_model(work)
link = m.pa.all_physical_links[0]
a, b = link.ends
a.parent.nature = "BEHAVIOR"
try:
    svc.connections.plan(m, a, b, "X")
    raise AssertionError("a link to a behavior was accepted")
except ValueError as exc:
    check("a physical link to a behavior is refused", "belong on nodes" in str(exc), exc)

# A component used twice, and a function inside the one it connects to.
m = opened()
c1 = m.by_uuid(la["c1"])
m.la.component_pkg.parts.create("Part", name="again", type=c1)
try:
    svc.connections.plan(m, m.by_uuid(la["co"]), m.by_uuid(la["ci"]), "X")
    raise AssertionError("a component with two Parts was accepted")
except ValueError as exc:
    check("a component used in two places is refused", "2 places" in str(exc), exc)
# Operational entities have ports too, and their exchanges are drawn in Capella.
m = opened()
entities = list(m.oa.all_entities)[:2]
ends = [e.ports.create("ComponentPort", name="P", orientation="INOUT", kind="FLOW") for e in entities]
try:
    svc.connections.plan(m, *ends, "X")
    raise AssertionError("ports of two entities were connected")
except ValueError as exc:
    check("ports of entities are refused", "belongs to a Entity" in str(exc), exc)
two = patch(port(nested["o"], "outputs", "name: A, promise_id: a") + "\n"
            + port(nested["i"], "inputs", "name: B, promise_id: b"))
files = contents(aird)
no("a function to one inside it", wire(two["a"], two["b"]), "contains the other")

# An element from a dependency library.
m = opened()
real = svc.extras.in_main_model
svc.extras.in_main_model = lambda model, obj: obj.uuid != la["ci"]
try:
    no("a port in a dependency library", wire(la["co"], la["ci"]), "dependency library")
finally:
    svc.extras.in_main_model = real

# The read-back notices when what landed is not what was asked.
real = svc._expand_exchanges
for key, value in (("target", "other"), ("kind", "ASSEMBLY"), ("class", "PhysicalLink"), ("owner", "other")):
    svc._expand_exchanges = lambda mo, d: [{**c, key: value} for c in real(mo, d)]
    try:
        no(f"read-back catches a wrong {key}", wire(la["co"], la["ci"]), "did not verify", f"{key} is")
    finally:
        svc._expand_exchanges = real

# --- the tools themselves ----------------------------------------------------
import mcp_server as hosted
import stdio_server as local

svc.load_session = lambda sid: dict(S)
hosted._head_summary = lambda sid: {}
hosted.git_svc.commit_changes = local.git_svc.commit_changes = lambda *a, **k: {"status": "committed"}
writable = type("Cfg", (), {"write_refusal": lambda self, sync: ""})()
local._opened = lambda sid: (writable, None)
local._record = lambda sid: dict(S)
for label, server in (("hosted", hosted), ("stdio", local)):
    made = server.apply_model_patch("t", port(la["n1"], "physical_ports", f"name: {label}, promise_id: p"), "test")
    new = made["patch"]["created"][0]["uuid"]
    server.apply_model_patch("t", wire(new, la["p2"]), "test")
    rows = server.search_model_objects("t", "LA", "Physical Port", label)
    check(f"{label}: create a port, connect it, find it", f"'connections': 1" in str(rows) and new in str(rows), rows)
print("obs-0002 phase 3: ports and connections work at every level, and nothing doubtful is saved")
