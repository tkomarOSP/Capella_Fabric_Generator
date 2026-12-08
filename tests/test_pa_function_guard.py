"""OBS-0001: capellambse 0.8.1 binds PhysicalFunction.functions to
PhysicalComponent, so child functions could not be created at PA. The server
adds a correct attribute beside the broken one and sends patches there.

Part 1 fails if a future capellambse fixes the binding. The server then uses
whatever attribute it finds, so only this test needs updating.

The broken `functions` must stay as it is: fabrics read it, and replacing it
would change every PA fabric. The real writes are in test_obs0002_ports.py.
"""
import os
import subprocess
import sys

# Run against the capellambse capella-fabric actually deploys with, not whatever
# the global interpreter happens to carry. For a week this test was invoked
# with the global Python (capellambse 0.6.20), failed, and was reported as
# "capellambse changed underneath the server" -- when the server's own venv was
# on 0.8.1 the whole time and the guard was correct. A canary run against the
# wrong environment reports on that environment, not the product.
_CAPELLA_VENV_PY = r"c:\apps\Git_VSCode\Capella_Fabric_Generator\.venv\Scripts\python.exe"
if os.path.exists(_CAPELLA_VENV_PY) and os.path.normcase(sys.executable) != os.path.normcase(_CAPELLA_VENV_PY):
    sys.exit(subprocess.run([_CAPELLA_VENV_PY, __file__]).returncode)

sys.path.insert(0, r"c:\apps\Git_VSCode\Capella_Fabric_Generator")
import capella_service as svc

# --- 1. the upstream facts this guard exists because of -----------------
from capellambse.metamodel import la, pa
from capellambse.model._descriptors import Containment


def binding(cls, attr):
    d = getattr(cls, attr, None)
    assert isinstance(d, Containment), f"{cls.__name__}.{attr} is not a Containment"
    target = d.class_[1] if isinstance(d.class_, tuple) else d.class_
    return d.role_tag, target


assert binding(la.LogicalFunction, "functions") == ("ownedFunctions", "LogicalFunction")
assert binding(pa.PhysicalFunction, "functions") == ("ownedPhysicalComponents", "PhysicalComponent"), (
    "PhysicalFunction.functions changed: either capellambse fixed it, or this server now "
    "replaces it, which changes existing fabrics"
)
assert binding(pa.PhysicalFunction, svc._PA_CHILD_FUNCTIONS) == ("ownedFunctions", "PhysicalFunction")
print("PhysicalFunction.functions is untouched, and a correct attribute sits beside it")


# --- 2. where a patch is sent --------------------------------------------
class _Stub:
    """Stands in for a model object; _layer_from_type reads the class name."""
    def __init__(self, name):
        self.name = name
        self.parent = None


def _typed(cls_name, display):
    return type(cls_name, (_Stub,), {})(display)


class _Model:
    def __init__(self, obj):
        self._obj = obj

    def by_uuid(self, _uuid):
        return self._obj


def patch_for(parent_uuid):
    return [{
        "parent": svc._UUIDRef(parent_uuid),
        "extend": {"functions": [{"name": "Cool EGR gas"}]},
    }]


# PA, parent is a Function -> sent to the working attribute, typed at every depth
patch = patch_for("pf-uuid")
patch[0]["extend"]["functions"][0]["functions"] = [{"name": "Open valve"}]
svc._enforce_function_types(_Model(_typed("PhysicalFunction", "Root Physical Function")), patch)
extend = patch[0]["extend"]
assert "functions" not in extend, extend
child = extend["owned_functions"][0]
assert child["_type"] == "PhysicalFunction" and "functions" not in child, child
assert child["owned_functions"][0]["_type"] == "PhysicalFunction", child
print("guard: PA function parent uses the working attribute, nested functions too")

# ...and refused when capellambse is too old to have one
svc._PA_CHILD_FUNCTIONS, kept = None, svc._PA_CHILD_FUNCTIONS
try:
    svc._enforce_function_types(_Model(_typed("PhysicalFunction", "Root")), patch_for("pf-uuid"))
    raise AssertionError("expected a refusal")
except ValueError as exc:
    assert "cannot create child functions" in str(exc), exc
finally:
    svc._PA_CHILD_FUNCTIONS = kept
print("guard: an old capellambse still refuses")

# LA, parent is a Function -> unaffected, and still injects the right _type
patch = patch_for("lf-uuid")
svc._enforce_function_types(_Model(_typed("LogicalFunction", "Root Logical Function")), patch)
assert patch[0]["extend"]["functions"][0]["_type"] == "LogicalFunction"
print("guard: LA function parent untouched, _type still injected")

# PA, parent is a *Component* -> not this bug; must still work
patch = patch_for("pc-uuid")
svc._enforce_function_types(_Model(_typed("PhysicalComponent", "Engine")), patch)
assert patch[0]["extend"]["functions"][0]["_type"] == "PhysicalFunction"
print("guard: PA component parent untouched (allocation case, not the bug)")

# PA, parent is a Function but no function children -> nothing to move
svc._enforce_function_types(
    _Model(_typed("PhysicalFunction", "Root Physical Function")),
    [{"parent": svc._UUIDRef("pf-uuid"), "set": {"name": "renamed"}}],
)
print("guard: PA function parent with no function children is left alone")

print("\nALL PA-FUNCTION-GUARD CHECKS PASSED")
