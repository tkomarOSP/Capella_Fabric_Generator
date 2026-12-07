"""Progress Status and Review, set in bulk through apply_patch."""
import _trail_power as tp
from _trail_power import check, contents, copy, refused, session, svc

aird = copy("managed")
model = svc.open_model(aird)
comps = [str(c.uuid) for c in svc.PHASE_COLLECTIONS["LA"]["Component"](model)]
fns = [str(f.uuid) for f in svc.PHASE_COLLECTIONS["LA"]["Function"](model)]
requirement = next(iter(model.search("Requirement", subclasses=True)), None)
diagram = str(svc._all_diagrams(model)[0].uuid)
assert len(comps) > 3 and len(fns) > 3


def patch(body):
    return svc.apply_patch(session(aird), body)


def managed(*uuids):
    m = svc.open_model(aird)
    return [svc.extras.management(m.by_uuid(u)) for u in uuids]


print("1. setting")
before = contents(aird)
r = patch(f"- management:\n    progress_status: DRAFT\n    elements: [{comps[0]}, !uuid {comps[1]}]\n")
check("by uuid, tagged or bare", r == {"status": "ok", "management": [
    {"changed": 2, "already_set": 0, "previous_status": {"not set": 2}}]}, r)
after = contents(aird)
check("only the .capella changed", [n for n in after if after[n] != before[n]] == ["Trail Power.capella"])
check("read back from disk", managed(*comps[:3]) == [{"progress_status": "DRAFT"}] * 2 + [None], managed(*comps[:3]))

text = 'Check "mass" & <b>budget</b>: {x}\nsecond line \U0001f600'
import json
r = patch(f"- management:\n    review: {json.dumps(text, ensure_ascii=False)}\n    elements: [{comps[0]}]\n")
check("a review leaves the status alone, text intact",
      managed(comps[0]) == [{"progress_status": "DRAFT", "review": text}], managed(comps[0]))
patch(f"- management: {{progress_status: TO_BE_REVIEWED, elements: [{comps[0]}]}}")
check("a status leaves the review alone",
      managed(comps[0]) == [{"progress_status": "TO_BE_REVIEWED", "review": text}], managed(comps[0]))

print("2. selecting")
r = patch("- management:\n    progress_status: REWORK_NECESSARY\n"
          "    select: {phase: la, object_type: component, current_status: DRAFT}\n")
check("current_status narrows the selection", r["management"][0]["previous_status"] == {"DRAFT": 1}, r)
r = patch("- management: {progress_status: DRAFT, select: {phase: LA, object_type: Component, current_status: null}}")
check("null finds the ones with none", r["management"][0]["changed"] == len(comps) - 2, r)
r = patch("- management: {progress_status: DRAFT, select: {phase: LA, object_type: Function}}")
check("a whole type at once", r["management"][0]["changed"] == len(fns), r)
r = patch("- management: {progress_status: DRAFT, select: {phase: LA, object_type: Function}}")
check("repeating it changes nothing and says so",
      r["management"][0]["changed"] == 0 and r["management"][0]["already_set"] == len(fns), r)

pa = svc.search_by_name(svc.open_model(aird), "PA", "Component", "")
nodes = [x["uuid"] for x in pa if x.get("nature") == "NODE"]
others = [x["uuid"] for x in pa if x.get("nature") != "NODE"]
assert nodes and others
r = patch("- management: {progress_status: REVIEWED_OK, select: {phase: PA, object_type: Component, nature: node}}")
check("nature picks the nodes and leaves the behaviors", r["management"][0]["changed"] == len(nodes)
      and managed(*nodes) == [{"progress_status": "REVIEWED_OK"}] * len(nodes) and not any(managed(*others)), r)

print("3. children")
m = svc.open_model(aird)
root = max((m.by_uuid(u) for u in comps), key=lambda c: len(list(c._element.iter())))
r = patch(f"- management: {{progress_status: UNDER_REWORK, elements: [{root.uuid}], include_children: true}}")
m = svc.open_model(aird)
marked = [m.by_uuid(e.get("id")) for e in m.by_uuid(root.uuid)._element.iterdescendants() if e.get("status")]
check("contained elements are covered", len(marked) == r["management"][0]["changed"] - 1 > 0, (len(marked), r))
check("ports, parts and property values are not",
      not [o for o in marked if type(o).__name__.endswith("Port") or type(o).__name__ in ("Part", "PropertyValueGroup")])
check("and were counted", r["management"][0]["children_skipped"] > 0, r)

print("4. clearing, and mixing with an ordinary patch")
patch(f"- management: {{progress_status: null, review: null, elements: [{comps[0]}]}}")
check("null clears both", managed(comps[0]) == [None], managed(comps[0]))
r = patch(f"- parent: !uuid {comps[1]}\n  set:\n    name: Mixed\n- management: {{progress_status: DRAFT, elements: [{comps[1]}]}}")
check("both halves land", svc.open_model(aird).by_uuid(comps[1]).name == "Mixed"
      and managed(comps[1]) == [{"progress_status": "DRAFT"}], r)

print("5. refusals change nothing on disk")
before = contents(aird)
E = f"elements: [{comps[2]}]"
for label, body, *words in [
    ("an unknown status lists the valid ones", f"progress_status: DONE, {E}", "DONE", "REVIEWED_OK"),
    ("an unknown current_status", "progress_status: DRAFT, select: {phase: LA, object_type: Component, current_status: X}", "'X'"),
    ("an unknown uuid, with a good one beside it", f"progress_status: DRAFT, elements: [{comps[2]}, nope]", "nope"),
    ("a selection matching nothing", "progress_status: DRAFT, select: {phase: LA, object_type: Component, name_query: zzz}", "no elements match"),
    ("a bad object_type", "progress_status: DRAFT, select: {phase: LA, object_type: Gizmo}", "Gizmo"),
    ("an unknown nature", "progress_status: DRAFT, select: {phase: PA, object_type: Component, nature: thing}", "'thing'"),
    ("nature outside PA", "progress_status: DRAFT, select: {phase: LA, object_type: Component, nature: NODE}", "PA components only"),
    ("no property given", E, "progress_status, review or both"),
    ("a misspelled key", f"progres_status: DRAFT, {E}", "takes only"),
    ("a diagram", f"progress_status: DRAFT, elements: [{diagram}]", diagram),
]:
    refused(label, lambda: patch(f"- parent: !uuid {comps[2]}\n  set: {{name: Leaked}}\n- management: {{{body}}}"), *words)
if requirement is not None:
    refused("a requirement", lambda: patch(f"- management: {{progress_status: DRAFT, elements: [{requirement.uuid}]}}"), "Requirement")
check("files are byte-identical after all of them", contents(aird) == before)

# An element of a dependency library. Trail Power has none, so relabel its own
# semantic tree as one; in_main_model reads nothing but this path.
m = svc.open_model(aird)
trees = m._loader.trees
for path in [p for p in trees if p.suffix == ".capella"]:
    trees[type(path)("SomeLibrary", *path.parts[1:])] = trees.pop(path)
lib = [{"management": {"review": "x", "elements": [comps[2]]}}]
refused("an element in a dependency library", lambda: svc._take_management_entries(m, lib), "dependency library")
print(f"management patch: {tp.count} checks")
