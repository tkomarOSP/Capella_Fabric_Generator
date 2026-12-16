"""State machines by patch, and their read-back (K-Cup compat_findings/OBS-0039).

Run on Trail Power (Capella 7) and on the Ventilator (Capella 6), whose own
state machine was drawn in Capella: a patch has to land in the shape Capella
writes, and only a model Capella wrote can show that shape.
"""
import shutil
from pathlib import Path

import yaml
from lxml import etree

from _trail_power import TMP, XSI, check, contents, copy, refused, session, svc

VENTILATOR = Path(r"c:\apps\Git_VSCode\Capella_Tools\Ventilator Example")


def copy_ventilator():
    work = TMP / "ventilator"
    work.mkdir()
    for f in VENTILATOR.glob("CR_Ventilator.*"):
        shutil.copy2(f, work)
    return work / "CR_Ventilator.aird"


def fabric(aird, uuids):
    path, _, _ = svc.generate_fabric({**session(aird, uuids), "include_realized": False,
                                      "include_realizing": False})
    text = open(path, encoding="utf-8").read()
    text = text[text.index("# Capella Fabric YAML"):]
    return {o["primary_uuid"]: o for o in yaml.safe_load(text)["model"]["objects"]}


def run(label, aird, layer):
    print(f"--- {label} ({layer})")
    S = session(aird)
    m = svc.open_model(aird)
    lay = getattr(m, layer.lower())
    comp = next(c for c in lay.all_components if not c.is_actor and not len(c.state_machines)
                and svc.extras.in_main_model(m, c))
    other = next(c for c in lay.all_components if not c.is_actor and c.uuid != comp.uuid
                 and not len(c.state_machines))
    func = next(f for f in lay.all_functions if f.name)

    made = svc.apply_patch(S, f"""
- parent: !uuid {lay.data_package.uuid}
  extend:
    state_events:
      - {{_type: TimeEvent, name: Brew Timeout, kind: AFTER, promise_id: te}}
      - {{_type: ChangeEvent, name: Water at Temp, promise_id: ce}}
- parent: !uuid {comp.uuid}
  extend:
    state_machines:
      - name: Brew Controller states
        promise_id: sm
        regions:
          - name: Default Region
            promise_id: reg
            states:
              - {{_type: InitialPseudoState, name: Start, promise_id: s0}}
              - {{name: Idle, promise_id: idle}}
              - {{name: Heating, promise_id: heat}}
              - {{name: Ready, promise_id: ready}}
            transitions:
              - {{name: Power on, source: !promise s0, destination: !promise idle, promise_id: t0}}
              - name: Heat
                source: !promise idle
                destination: !promise heat
                triggers: [!promise ce]
                effects: [!uuid {func.uuid}]
                promise_id: t1
              - {{name: Timed out, source: !promise heat, destination: !promise idle,
                  triggers: [!promise te], promise_id: t2}}
              - {{source: !promise heat, destination: !promise ready, promise_id: t3}}
- parent: !uuid {other.uuid}
  extend:
    state_machines:
      - name: Other machine
        regions:
          - name: Default Region
            states:
              - {{name: Elsewhere, promise_id: far}}
- guard: {{transition: !promise t1, text: "WaterTemp < 92 C & tank full"}}
- expression: {{event: !promise ce, text: "WaterTemp >= 92 C"}}
""")
    check("the whole machine is created in one patch", made.get("status") == "ok", made)
    ids = {c["promise_id"]: c["uuid"] for c in made["created"]}
    check("the guard and expression are reported", [t["kind"] for t in made["texts"]] == ["guard", "expression"],
          made.get("texts"))

    # ---- read back from disk, through a fresh model ------------------------
    m = svc.open_model(aird)
    t = {k: m.by_uuid(ids[k]) for k in ("t0", "t1", "t2", "t3")}
    check("source and destination", [(x.source.name, x.destination.name) for x in t.values()]
          == [("Start", "Idle"), ("Idle", "Heating"), ("Heating", "Idle"), ("Heating", "Ready")])
    check("triggers", [x.uuid for x in t["t1"].triggers] == [ids["ce"]]
          and [x.uuid for x in t["t2"].triggers] == [ids["te"]])
    check("effects", [x.uuid for x in t["t1"].effects] == [func.uuid])
    check("the time event kind", m.by_uuid(ids["te"]).kind.name == "AFTER")
    guard = t["t1"].guard
    check("the guard is owned by its transition", guard is not None and guard.parent.uuid == ids["t1"])
    check("the guard text reads back", svc.state_machines.spec_text(guard) == "WaterTemp < 92 C & tank full",
          svc.state_machines.spec_text(guard))
    spec = guard._element.find("ownedSpecification")
    check("the guard is stored as Capella stores it",
          spec.get(XSI).endswith("datavalue:OpaqueExpression")
          and [c.tag for c in spec] == ["bodies", "languages"]
          and spec.find("languages").text == "capella:linkedText", etree.tostring(spec))
    region = m.by_uuid(ids["reg"])
    check("the region lists its states, as Capella does",
          region._element.get("involvedStates", "").split() == [f"#{ids[k]}" for k in ("s0", "idle", "heat", "ready")],
          region._element.get("involvedStates"))
    check("each state has Capella's empty child region",
          all(len(m.by_uuid(ids[k]).regions) == 1 for k in ("idle", "heat", "ready"))
          and not len(m.by_uuid(ids["s0"]).regions))

    # ---- the fabric -------------------------------------------------------
    f = fabric(aird, [ids["sm"], ids["t1"], guard.uuid, ids["te"]])
    rows = {r["ref_uuid"]: r for r in f[ids["sm"]]["regions"][0]["transitions"]}
    check("the machine lists one row per transition", rows[ids["t1"]] == {
        "name": "Heat", "ref_uuid": ids["t1"], "source": "Idle", "destination": "Heating",
        "triggers": ["Water at Temp"], "guard": "WaterTemp < 92 C & tank full",
        "effects": [func.name]}, rows[ids["t1"]])
    check("no guard reads null, no trigger reads []",
          rows[ids["t3"]]["guard"] is None and rows[ids["t3"]]["triggers"] == []
          and rows[ids["t3"]]["effects"] == [])
    tr = f[ids["t1"]]
    check("the transition's destination is filled", tr["destination state"][0]["ref_uuid"] == ids["heat"], tr)
    check("the transition shows its guard text", tr["guard"]["text"] == "WaterTemp < 92 C & tank full", tr)
    check("a trigger shows its kind and expression",
          tr["triggers"][0] == {"name": "Water at Temp", "type": "ChangeEvent", "ref_uuid": ids["ce"],
                                "expression": "WaterTemp >= 92 C"}, tr["triggers"])
    check("the guard constraint names its transition", f[guard.uuid]["guard of"] == "Heat (Idle -> Heating)"
          and f[guard.uuid]["owner"]["ref_uuid"] == ids["t1"], f[guard.uuid])
    check("the time event shows its kind and the transition it fires",
          f[ids["te"]]["kind"] == "AFTER" and f[ids["te"]]["triggers transitions"][0]["ref_uuid"] == ids["t2"],
          f[ids["te"]])

    # ---- browse -----------------------------------------------------------
    rows = {r["uuid"]: r for r in svc.search_by_name(m, layer, "Transition", "")}
    check("Transition rows show from and to", rows[ids["t1"]]["from"] == "Idle" and rows[ids["t1"]]["to"] == "Heating"
          and rows[ids["t1"]]["state_machine"] == "Brew Controller states", rows[ids["t1"]])
    check("an unnamed transition is named by its ends", rows[ids["t3"]]["name"] == "Heating -> Ready", rows[ids["t3"]])
    for kind, key in (("State Machine", "sm"), ("State", "idle"), ("State Event", "te")):
        check(f"browse {kind}", ids[key] in {r["uuid"] for r in svc.search_by_name(m, layer, kind, "")})

    # ---- replacing a guard keeps its constraint --------------------------
    again = svc.apply_patch(S, f"- guard: {{transition: !uuid {ids['t1']}, text: WaterTemp < 90 C}}")
    m = svc.open_model(aird)
    g2 = m.by_uuid(ids["t1"]).guard
    check("a guard is replaced in place", again["status"] == "ok" and g2.uuid == guard.uuid
          and svc.state_machines.spec_text(g2) == "WaterTemp < 90 C"
          and len(g2._element.findall("ownedSpecification")) == 1, again)

    # ---- refusals: every one leaves the files byte-identical -------------
    files = contents(aird)
    reg, idle = ids["reg"], ids["idle"]

    def transition(src, dst, extra=""):
        return f"""
- parent: !uuid {reg}
  extend:
    transitions:
      - {{name: Bad, source: !uuid {src}, destination: !uuid {dst}{extra}}}"""

    for why, text, *words in (
        ("into the initial state", transition(idle, ids["s0"]), "into the initial state"),
        ("a second way out of the initial state", transition(ids["s0"], ids["heat"]), "takes one"),
        # capellambse 0.8.1 refuses this itself; 0.6 types `source` as any element,
        # and there only state_machines.check_transition stops it ("Give a state").
        ("a function as the source", transition(func.uuid, idle), "source"),
        ("a state of another machine", transition(idle, ids["far"]), "another state machine"),
        # Functions and time events are AbstractEvents, so capellambse accepts
        # both in either list; Capella offers neither there.
        ("a function as trigger", transition(idle, ids["heat"], f", triggers: [!uuid {func.uuid}]"),
         "triggered by a"),
        ("a time event as effect", transition(idle, ids["heat"], f", effects: [!uuid {ids['te']}]"),
         "as an effect"),
        ("a mode beside states", f"""
- parent: !uuid {reg}
  extend:
    states:
      - {{_type: Mode, name: Eco}}""", "mix states and modes"),
        ("a state named Off, unquoted", f"""
- parent: !uuid {reg}
  extend:
    states:
      - {{_type: FinalState, name: Off}}""", "read as a boolean", "Quote it"),
        ("a promise_id of off, unquoted", f"""
- parent: !uuid {reg}
  extend:
    states:
      - {{_type: FinalState, name: "Off", promise_id: off}}""", "promise_id: was read as a boolean"),
        ("a guard on a state", f"- guard: {{transition: !uuid {idle}, text: x}}", "not a StateTransition"),
        ("an expression on a state", f"- expression: {{event: !uuid {idle}, text: x}}", "not a ChangeEvent or TimeEvent"),
        ("a guard on nothing", "- guard: {transition: !uuid nope, text: x}", "nothing matches"),
        ("an empty guard", f"- guard: {{transition: !uuid {ids['t3']}, text: ''}}", "non-empty"),
        ("a guard with extra keys", f"- guard: {{transition: !uuid {ids['t3']}, text: x, name: y}}", "transition: and text:"),
        ("an untagged guard target", f"- guard: {{transition: {ids['t3']}, text: x}}", "!uuid or !promise"),
    ):
        refused(why, lambda: svc.apply_patch(S, text), *words)
        assert contents(aird) == files, f"{why}: files changed"
    return m


run("Trail Power", copy("sm"), "LA")
m = run("Ventilator", copy_ventilator(), "LA")

# The Ventilator's own machine is made of modes: adding a State there is refused,
# and adding a Mode with a transition from an existing one works.
aird = TMP / "ventilator" / "CR_Ventilator.aird"
S = session(aird)
sm = next(s for s in m.search("StateMachine") if s.name == "System State Machine")

# The read-back of a machine drawn in Capella: every destination was blank before.
f = fabric(aird, [sm.uuid])
own = [t for r in f[sm.uuid]["regions"] for t in r["transitions"]]
check("all 16 of Capella's transitions read back with both ends",
      len(own) == 16 and all(t["source"] and t["destination"] for t in own), own)
change = next(t for t in own if t["triggers"] == ["No Circuit"])
f = fabric(aird, [change["ref_uuid"]])
check("a change event trigger shows the expression Capella stored",
      f[change["ref_uuid"]]["triggers"][0]["expression"] == "Circuit Type = None",
      f[change["ref_uuid"]]["triggers"])
reg = sm.regions[0]
no_circuit = next(s for s in reg.states if s.name == "No Circuit")
files = contents(aird)
listed_before = reg._element.get("involvedStates").split()
refused("a State in a machine of modes", lambda: svc.apply_patch(S, f"""
- parent: !uuid {reg.uuid}
  extend:
    states: [{{name: Standby}}]"""), "mix states and modes")
assert contents(aird) == files
done = svc.apply_patch(S, f"""
- parent: !uuid {reg.uuid}
  extend:
    states: [{{_type: Mode, name: Standby, promise_id: sb}}]
    transitions: [{{name: Sleep, source: !uuid {no_circuit.uuid}, destination: !promise sb}}]""")
check("a mode is added to Capella's own machine", done["status"] == "ok", done)
m = svc.open_model(aird)
listed = m.by_uuid(reg.uuid)._element.get("involvedStates").split()
check("involvedStates keeps Capella's list and appends the new mode",
      listed == listed_before + [f"#{done['created'][0]['uuid']}"], listed)
print(f"{__import__('_trail_power').count} checks: state machines by patch, read back as Capella stores them")
