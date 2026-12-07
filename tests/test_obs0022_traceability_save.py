"""OBS-0022: a model published to Polarion must still be patchable.

capellambse does not know the .traceability file type, marks the model possibly
corrupt and refused every save. Only that file type is let through: any other
unread file might be model content, and duplicate uuids are real corruption.
"""
from _trail_power import check, contents, copy, refused, session, svc


def reference(aird, filename):
    # Inserted as text: re-serialising the file would itself count as a change.
    raw = aird.read_bytes()
    tag = b"<semanticResources>"
    assert tag in raw
    line = tag + filename.replace(" ", "%20").encode() + b"</semanticResources>"
    eol = bytes([13, 10]) if bytes([13, 10]) in raw else bytes([10])
    aird.write_bytes(raw.replace(tag, line + eol + b"    " + tag, 1))
    (aird.parent / filename).write_text("<not-a-model/>", encoding="utf-8")


def rename(aird):
    obj = svc.open_model(aird).la.all_components[1]
    return svc.apply_patch(session(aird), f"- parent: !uuid {obj.uuid}\n  set:\n    name: Renamed\n")


published = copy("published")
reference(published, "Trail Power.traceability")
try:
    svc.open_model(published).save()
    raise SystemExit("control failed: capellambse saved it unaided, so this test proves nothing")
except svc.CorruptModelError:
    print("  ok   control: capellambse alone refuses this model")
before = contents(published)
check("a published model saves", rename(published)["status"] == "ok")
after = contents(published)
check("only the .capella changed", [n for n in after if after[n] != before[n]] == ["Trail Power.capella"])
check("and the change is there", "Renamed" in [c.name for c in svc.open_model(published).la.all_components])

unknown = copy("unknown")
reference(unknown, "Trail Power.traceability")
reference(unknown, "Extra.mystery")
before = contents(unknown)
refused("an unknown file type is refused by name", lambda: rename(unknown), "Extra.mystery")
check("and nothing was written", contents(unknown) == before)

# Uuids repeated across files. capellambse 0.8.1 does not notice these.
dup = copy("dup")
reference(dup, "Trail Power.traceability")
model = svc.open_model(dup)
trees = list(model._loader.trees.values())
trees[0].enumerate_uuids = trees[-1].enumerate_uuids
before = contents(dup)
refused("uuids repeated across files are refused", lambda: svc._save_model(model), "repeats uuids")
check("and nothing was written", contents(dup) == before)
print("obs-0022: published models save, anything doubtful does not")
