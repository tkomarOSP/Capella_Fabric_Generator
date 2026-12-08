"""`deploy:` puts a PA behavior on a node, exactly as Capella records it."""
from _trail_power import XSI, check, contents, copy, refused, session, svc

aird = copy("deploy")
S = session(aird)
m = svc.open_model(aird)
made = svc.apply_patch(S, f"""
- parent: !uuid {m.pa.component_pkg.uuid}
  extend:
    components:
      - {{name: Control, nature: BEHAVIOR, promise_id: b}}
      - {{name: Spare, nature: BEHAVIOR, promise_id: s}}
      - {{name: Box, nature: NODE, promise_id: n}}
""")
ids = {c["promise_id"]: c["uuid"] for c in made["created"]}


def deploy(b, n):
    return f"- deploy: {{behavior: !uuid {b}, node: !uuid {n}}}"


result = svc.apply_patch(S, deploy(ids["b"], ids["n"]))
check("the patch reports the deployment", result == {"status": "ok", "deployed": 1}, result)
m = svc.open_model(aird)
node, behavior = m.by_uuid(ids["n"]), m.by_uuid(ids["b"])
check("the node lists the behavior", [c.uuid for c in node.deployed_components] == [ids["b"]])

links = list(m._loader.trees.values())
links = [e for tree in links for e in tree.root.iter("ownedDeploymentLinks")]
ours = next(e for e in links if e.getparent().get("id") == node.representing_parts[0].uuid)
capellas = next(e for e in links if e is not ours)
check("same attributes as Capella's own", set(ours.attrib) == set(capellas.attrib)
      and ours.get(XSI) == capellas.get(XSI), (dict(ours.attrib), dict(capellas.attrib)))
check("it links the two Parts", ours.get("deployedElement") == f"#{behavior.representing_parts[0].uuid}"
      and ours.get("location") == f"#{node.representing_parts[0].uuid}", dict(ours.attrib))

files = contents(aird)
la_component = m.la.all_components[0].uuid
for label, text, *words in (
    ("already deployed", deploy(ids["b"], ids["n"]), "already deployed on 'Box'"),
    ("twice in one patch", deploy(ids["s"], ids["n"]) + "\n" + deploy(ids["s"], ids["n"]), "already deploys"),
    ("a node as the behavior", deploy(ids["n"], ids["n"]), "nature BEHAVIOR"),
    ("a behavior as the node", deploy(ids["s"], ids["b"]), "nature NODE"),
    ("a logical component", deploy(la_component, ids["n"]), "LogicalComponent"),
    ("an unknown uuid", deploy("nope", ids["n"]), "no element has uuid"),
    ("an untagged uuid", f"- deploy: {{behavior: {ids['s']}, node: !uuid {ids['n']}}}", "!uuid <component>"),
    ("a missing node", f"- deploy: {{behavior: !uuid {ids['s']}}}", "behavior: and node:"),
    ("mixed with another entry", deploy(ids["s"], ids["n"]) + f"\n  parent: !uuid {ids['n']}", "stand alone"),
):
    refused(label, lambda: svc.apply_patch(S, text), *words)
    assert contents(aird) == files, f"{label}: files changed"
m.pa.component_pkg.parts.create("Part", name="again", type=m.by_uuid(ids["s"]))
try:
    svc.connections.check_deployment(m, m.by_uuid(ids["s"]), node, "deploy")
    raise AssertionError("a behavior with two Parts was accepted")
except ValueError as exc:
    check("a behavior used in two places", "2 places" in str(exc), exc)
print("deploy: behaviors land on nodes the way Capella records them")
