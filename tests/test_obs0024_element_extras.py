"""OBS-0024: Teamcenter ids and links, plus management properties in the output."""
import json

import yaml

import _trail_power as tp
from _trail_power import XSI, check, copy, edit_xml, etree, refused, session, svc

BASE = "https://tc.example.com/"
ROUTE = "#/com.siemens.splm.clientfx.tcui.xrt.showObject?uid="
REVIEW = 'A "quoted": {thing}, # not a comment \\ C:\\new\nline two \x85 \u2028 \x7f \U0001f600'

plain = copy("plain")
model = svc.open_model(plain)
comps = [str(c.uuid) for c in svc.PHASE_COLLECTIONS["LA"]["Component"](model)]
diagram = svc._all_diagrams(model)[0]
diagram_id, rep = str(diagram.uuid), diagram._element.get("repPath").rpartition("#")[2]
literal = svc.extras.status_literals(model)["DRAFT"].uuid

aird = copy("mapped")


def add(parent, **attrs):
    ext = etree.Element("ownedExtensions", {XSI: attrs.pop("kind"), **attrs})
    parent.insert(0, ext)


def into_capella(root):
    etree.register_namespace("smw", "http://smw.example/1")
    by_id = {e.get("id"): e for e in root.iter() if isinstance(e.tag, str)}
    target = by_id[comps[0]]
    add(target, kind="smw:TcItemRevision", id="tc-ext-1", tcuid="ab$Cd_9", stableTcId="stable1",
        itemId="004254", revisionId="A")
    target.set("status", f"#{literal}")
    target.set("review", REVIEW)
    graph = {"nodes": [{"umlID": rep, "properties": {"type": "DDiagram"}, "plmPk": {"tcuid": "diag1"}}]}
    add(root, kind="smw:TcRflpGraph", id="tc-graph", ancestor=json.dumps(graph))


edit_xml(aird.with_suffix(".capella"), into_capella)


def fabric(path, uuids, **kw):
    s = session(path, uuids)
    text = svc.generate_fabric(s, **kw)[0].read_text(encoding="utf-8")
    doc = yaml.safe_load(text)["model"]
    return text, doc, {str(o["primary_uuid"]): o for o in doc["objects"]}, s["teamcenter"]


print("1. an unmapped, unmanaged model gives the same fabric as before")
text, *_ , seen = fabric(plain, comps)
real, svc.extras.management, svc.extras.plm_ids = (svc.extras.management, svc.extras.plm_ids), (lambda o: None), (lambda o: None)
check("byte-identical with the feature disabled", fabric(plain, comps)[0] == text)
svc.extras.management, svc.extras.plm_ids = real
check("and it counts nothing as mapped", seen["mapped"] == 0 < seen["unmapped"], seen)

print("2. fabric")
text, doc, objs, seen = fabric(aird, comps[:2] + [diagram_id])
check("off by default", "plm:" not in text and "teamcenter" not in text.lower() and seen["included"] is False)
check("but the counts are reported", seen["mapped"] == 2, seen)
got = objs[comps[0]]["management"]
check("status and review are there, awkward text intact", got == {"progress_status": "DRAFT", "review": got["review"]}
      and got["review"] == svc.open_model(aird).by_uuid(comps[0])._element.get("review"), got)
check("and only on that object", "management" not in objs[comps[1]])
text, doc, objs, seen = fabric(aird, comps[:2] + [diagram_id], include_teamcenter=True)
check("ids when asked, 004254 still text", objs[comps[0]]["plm"] == {
    "system": "Teamcenter", "tcuid": "ab$Cd_9", "stable_tc_id": "stable1", "item_id": "004254", "rev": "A"}, objs[comps[0]])
check("a diagram through repPath", objs[diagram_id]["plm"] == {"system": "Teamcenter", "tcuid": "diag1"}, objs[diagram_id])
check("no block on an unmapped element", "plm" not in objs[comps[1]])
check("no link without an address", "http" not in json.dumps(objs[comps[0]]["plm"]) and "teamcenter_url_template" not in doc)
text, doc, objs, seen = fabric(aird, comps[:2], teamcenter_base_url=BASE)
check("an address implies the ids, as one template",
      doc["teamcenter_url_template"] == BASE + ROUTE + "{tcuid}" and "plm" in objs[comps[0]]
      and text.count(BASE) == 1)

s = session(aird, comps)
path, count, artifacts = svc.generate_fabric(s)
listed = yaml.safe_load(path.read_text(encoding="utf-8"))["model"]["objects"]
check("object_count is the number of objects, and the Teamcenter counts add up to it",
      count == len(listed) == s["teamcenter"]["mapped"] + s["teamcenter"]["unmapped"], (count, len(listed), s["teamcenter"]))
check("and an empty selection counts as none", svc.generate_fabric(session(aird))[1] == 0)

print("3. browse rows")
m = svc.open_model(aird)
row = lambda **kw: {r["uuid"]: r for r in svc.search_by_name(m, "LA", "Component", "", **kw)}[comps[0]]
check("management always, plm only when asked", "management" in row() and "plm" not in row())
check("each row carries its own link", row(teamcenter_base_url=BASE)["plm"]["url"] == BASE + ROUTE + "ab$Cd_9")
check("resolve does the same", svc.resolve_uuids(m, [comps[0]], teamcenter_base_url=BASE)[0][0]["plm"]["url"].startswith(BASE))

pa = svc.search_by_name(m, "PA", "Component", "")
natures = {r["uuid"]: r.get("nature") for r in pa}
check("a physical component says node or behavior", {"NODE", "BEHAVIOR"} <= set(natures.values())
      and all(n is None or n == m.by_uuid(u)._element.get("nature") for u, n in natures.items()), set(natures.values()))
check("and nothing else does", "nature" not in row())

print("4. bad Teamcenter data never costs the caller the answer")
for bad in ("{not json", '{"nodes": 5}', '{"nodes": [null]}', "[]"):
    broken = copy(f"broken{abs(hash(bad))}")
    edit_xml(broken.with_suffix(".capella"), lambda root: add(root, kind="smw:TcRflpGraph", id="g", ancestor=bad))
    d = svc._all_diagrams(svc.open_model(broken))[0]
    check(f"graph {bad!r}", svc.extras.plm_ids(d) is None)

print("5. the address")
n = svc.extras.normalise_base
check("a link pasted from the browser works", n(" https://h.example:3000/awc/#/x.showObject?uid=1 ") == "https://h.example:3000/awc/")
check("blank means off", n("") == "" == n(None))
for bad in ("javascript:alert(1)", "tc.example.com", "file:///c:/x", "https://u:p@h.example/", 'https://h.example/"onclick=x',
            "https://h.example/<b>", "https://", "https://h.example:abc/", "https://h.example/{x}"):
    refused(f"refuses {bad}", lambda: n(bad), "teamcenter_base_url")

print("6. the view page")
s = session(aird)
off = svc.render_diagram_view(s, diagram_id, commit="abcdef1234")
on = svc.render_diagram_view(s, diagram_id, commit="abcdef1234", teamcenter_base_url=BASE)
other = svc.render_diagram_view(s, diagram_id, commit="abcdef1234", teamcenter_base_url="https://other.example/")
html_off, html_on = (open(r["path"], encoding="utf-8").read() for r in (off, on))
check("no links by default", "<a " not in html_off and "Teamcenter" not in html_off)
check("the diagram links out, in a new tab",
      f'<a href="{BASE}{ROUTE}diag1" target="_blank" rel="noopener noreferrer">' in html_on)
check("each address is cached separately", len({r["artifact_name"] for r in (off, on, other)}) == 3)
check("and the plain name is unchanged", off["artifact_name"].endswith("__diagram__abcdef1.html"), off["artifact_name"])

print("7. a diagram's own status and review")
managed = copy("diagram")


def annotate(root):
    d = next(e for e in root.iter("ownedRepresentationDescriptors") if e.get("uid") == diagram_id)
    core = "http://www.polarsys.org/capella/core/"
    a = etree.SubElement(d, "eAnnotations", source=core + "ProgressStatus", uid="_a1")
    etree.SubElement(a, "references", href=f"Trail%20Power.capella#{literal}")
    b = etree.SubElement(d, "eAnnotations", source=core + "StatusReview", uid="_a2")
    etree.SubElement(b, "details", key="value", value="Fix the chain")


edit_xml(managed, annotate)
d = next(x for x in svc._all_diagrams(svc.open_model(managed)) if str(x.uuid) == diagram_id)
check("both are read", svc._object_info(d).get("management") == {"progress_status": "DRAFT", "review": "Fix the chain"})
print("8. the hosted tools themselves")
# The service was tested and the tools over it were not, so search_model_objects
# shipped reading two arguments it did not declare, and failed on every call.
import mcp_server as hosted

svc.load_session = lambda sid: dict(session(aird, comps[:1]))
svc.save_session = lambda sid, data: None
hosted._head_summary = lambda sid: {}
for label, call in {
    "browse": lambda **k: hosted.browse_model("t", "LA", "Component", **k),
    "search": lambda **k: hosted.search_model_objects("t", "LA", "Component", "", **k),
    "resolve": lambda **k: hosted.resolve_model_uuids("t", comps[:1], **k),
    "fabric": lambda **k: hosted.generate_fabric("t", **k),
    "render": lambda **k: hosted.render_diagram_view("t", diagram_id, include_html=True, **k),
}.items():
    without, with_ids, with_link = (json.dumps(call(**k)) for k in (
        {}, {"include_teamcenter": True}, {"teamcenter_base_url": BASE}))
    check(f"{label} works with and without Teamcenter", '"error"' not in without + with_ids + with_link
          and "tcuid" not in without and "tcuid" in with_ids and BASE in with_link, without[:200])
print(f"obs-0024: {tp.count} checks")
