# Copyright 2024-2026 Open Sun Power, LLC
# SPDX-License-Identifier: Apache-2.0
# Capella Fabric Generator — service layer: model loading, UUID resolution, YAML fabric generation.

import base64
import contextlib
import hashlib
import hmac
import html
import io
import os
import secrets
import time
import sys
import re
import uuid
import json
import zipfile
import shutil
import tempfile
import threading
import urllib.parse
from pathlib import Path

# ---------------------------------------------------------------------------
# Ensure Capella_Tools is importable
# ---------------------------------------------------------------------------
_CAPELLA_TOOLS = Path(os.environ.get('CAPELLA_TOOLS_PATH', r'C:\apps\.metadata\Capella_Tools'))
if str(_CAPELLA_TOOLS) not in sys.path:
    sys.path.insert(0, str(_CAPELLA_TOOLS))

import yaml
import capellambse
from capellambse import decl
from capellambse import model as capellambse_model
from capellambse.metamodel import pa as capellambse_pa
from capellambse.loader.core import VALID_EXTS, CorruptModelError
from capella_tools.capellambse_yaml_manager import CapellaYAMLHandler

import connections
import state_machines
import element_extras as extras

# ---------------------------------------------------------------------------
# Temp-directory layout:  <TEMP_BASE>/<session_id>/
#   upload.zip
#   unpacked/           ← extracted archive contents
#   <stem>_fabric.yaml  ← generated output
#   session.json        ← persisted session record
# ---------------------------------------------------------------------------
_TEMP_BASE = Path(tempfile.gettempdir()) / 'capella_fabric'
_TEMP_BASE.mkdir(exist_ok=True)


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------

def create_session() -> str:
    session_id = uuid.uuid4().hex
    _session_dir(session_id).mkdir(parents=True, exist_ok=True)
    return session_id


def _session_dir(session_id: str) -> Path:
    return _TEMP_BASE / session_id


def save_session(session_id: str, data: dict) -> None:
    with open(_session_dir(session_id) / 'session.json', 'w') as f:
        json.dump(data, f, indent=2)


def load_session(session_id: str) -> dict:
    d = _session_dir(session_id)
    with open(d / 'session.json') as f:
        data = json.load(f)
    # Mark the session as used. deploy/cleanup_sessions.sh removes session
    # directories whose mtime is over 4 hours old, and a directory's mtime only
    # changes when an entry directly inside it is added or removed. Rewriting
    # session.json, browsing, and patching files under unpacked/ never did, so a
    # session was swept 4 hours after it was *created*, however busy it was --
    # not after last use, as documented. For two people iterating on one model
    # that ended long sessions mid-work, and reconnecting costs an authorization.
    # Nearly every tool loads the session, so touching here makes "last use" true.
    try:
        os.utime(d, None)
    except OSError:
        pass
    return data


def cleanup_session(session_id: str) -> None:
    d = _session_dir(session_id)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# Archive handling
# ---------------------------------------------------------------------------

def save_upload(file_storage, session_id: str) -> Path:
    """Save a Werkzeug FileStorage object as upload.zip."""
    zip_path = _session_dir(session_id) / 'upload.zip'
    file_storage.save(str(zip_path))
    return zip_path


def unpack_archive(session_id: str) -> Path:
    """Extract the uploaded zip into <session>/unpacked/."""
    zip_path = _session_dir(session_id) / 'upload.zip'
    unpack_dir = _session_dir(session_id) / 'unpacked'
    unpack_dir.mkdir(exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(unpack_dir)
    return unpack_dir


def find_aird_file(session_id: str) -> Path | None:
    """Return the first .aird file found under the unpacked directory."""
    unpack_dir = _session_dir(session_id) / 'unpacked'
    hits = list(unpack_dir.rglob('*.aird'))
    return hits[0] if hits else None


# ---------------------------------------------------------------------------
# Model loading
# ---------------------------------------------------------------------------

def open_model(aird_path: Path, resources: dict | None = None) -> capellambse.MelodyModel:
    """Open a Capella model, optionally with dependency library resources."""
    kwargs = {'resources': resources} if resources else {}
    return capellambse.MelodyModel(str(aird_path), **kwargs)


# ---------------------------------------------------------------------------
# Phase → object-type collections
# ---------------------------------------------------------------------------

def _all_requirements(m: capellambse.MelodyModel):
    """Model-wide Requirement search (note-0037).

    BlockArchitecture.all_requirements (m.oa.all_requirements etc.) passes
    below=<that layer> to model.search(), which restricts results to
    elements nested inside that layer's own XML subtree. Teamcenter/SMW
    import tooling drops each imported requirement's CapellaModule as an
    ownedExtensions child of the SystemEngineering root itself -- above
    all four architecture layers, not nested under any single one of them
    (confirmed against a real exported model). So no per-layer
    all_requirements property, for any layer, will ever see it. Searching
    from the model root (no below=) removes that ancestor constraint.
    """
    return m.search("Requirement", subclasses=True)


def _all_diagrams(m: capellambse.MelodyModel):
    """Model-wide Diagram search, unscoped by viewpoint (note-0044 item 4).

    m.oa.diagrams/m.sa.diagrams/m.la.diagrams/m.pa.diagrams each construct
    their own capellambse.model.DiagramAccessor with a *fixed viewpoint*
    ("Operational Analysis"/"System Analysis"/"Logical Architecture"/
    "Physical Architecture" respectively) baked into the accessor
    definition -- despite superficially looking like layer-scoped
    containment traversal, the accessor's __get__ actually just calls
    aird.enumerate_descriptors(loader, viewpoint=<that fixed string>)
    every time, filtering by viewpoint alone. CDB (Class Diagram Blank /
    data) diagrams have viewpoint "Common" -- confirmed directly against a
    real model containing two -- which matches none of the four layer
    viewpoints, so they're invisible from every single phase, not just one.
    Constructing a fresh DiagramAccessor with viewpoint=None removes that
    filter entirely and returns every diagram in the model regardless of
    viewpoint (same fix shape as _all_requirements/_model_wide above:
    don't let a structural scoping assumption hide real content).
    """
    return capellambse_model.DiagramAccessor(viewpoint=None).__get__(m)


#: Architecture-layer class name -> the phase label Cartenza browses by. These
#: are the classes capellambse gives `<element>.layer`, which is the authoritative
#: answer to "which layer is this in": it is containment in the model, not a
#: string anyone can edit. EPBS is a real Arcadia stage with no browse phase of
#: its own, so it is named here to be recognised, then handled as unclaimed.
_LAYER_CLASS_PHASE: dict[str, str] = {
    "OperationalAnalysis": "OA",
    "SystemAnalysis": "SA",
    "LogicalArchitecture": "LA",
    "PhysicalArchitecture": "PA",
    "EPBSArchitecture": "EPBS",
}

#: The phases the browse UI offers. EPBS is deliberately absent.
BROWSE_PHASES = ("OA", "SA", "LA", "PA")


def _viewpoint_of(obj) -> str | None:
    """The object's viewpoint, or None if it hasn't got one or can't say.

    getattr(obj, 'viewpoint', None) is not enough on its own. It swallows
    AttributeError and nothing else, and on a real model these are lazy
    properties that resolve through the .aird loader -- a descriptor pointing at
    a representation that didn't load can raise from inside capellambse instead
    of simply not having the attribute. Since _object_info calls this for every
    object of every type, an exception here would be a server error on the whole
    browse, for a field that is only ever decoration.

    So: a diagram that cannot name its viewpoint is listed without one, which is
    how it behaved before the field existed at all.
    """
    try:
        viewpoint = getattr(obj, 'viewpoint', None)
    except Exception:
        return None
    if viewpoint is None:
        return None
    try:
        return str(viewpoint)
    except Exception:
        return None


def _is_diagram(obj) -> bool:
    """Is this a diagram descriptor rather than an ordinary model element?

    Tested on the CLASS, so the property is never evaluated -- asking the
    instance would run the very lazy resolution that can raise.

    Worth gating on at all for two reasons. Model elements have targets too (a
    FunctionalExchange has one), so an ungated layer lookup would quietly start
    relabelling non-diagram rows. And it keeps two lazy property resolutions off
    every element of every browse, which on a large model is the difference
    between decoration and a timeout.
    """
    return hasattr(type(obj), 'viewpoint')


def diagram_phase(d) -> str | None:
    """Which phase a diagram belongs to, or None if it can't be determined.

    Read from the diagram's TARGET -- the model element it describes -- via
    capellambse's `.layer`, not from its viewpoint.

    `viewpoint` looks like the obvious answer and is wrong. It is the *Sirius*
    viewpoint, which groups diagram kinds, not Arcadia layers: every functional
    chain description, sequence diagram, mode/state machine and class diagram
    reports viewpoint "Common" no matter which layer it came from. On the real
    Trail Power model that is 26 of 88 diagrams -- and among them
    "[LFCD] Generate Power" (logical), "[SFCD] Charge USB Device" (system) and
    "[PFCD] Provide Status" (physical) all claim the same "Common". Grouping by
    viewpoint therefore mixes the layers together, which is exactly what a review
    of the first attempt caught: logical diagrams appearing under every phase.

    A diagram's target, by contrast, is contained in exactly one architecture
    layer, and `.layer` reports it. Verified against the whole model: it resolves
    a layer for all 88, and agrees with `viewpoint` on all 62 whose viewpoint
    does name a layer -- so it is strictly better information, not a guess. It is
    also rename-proof, where the "[LFCD]" name prefix a human reads is not.
    """
    try:
        target = d.target
    except Exception:
        return None
    if target is None:
        return None
    try:
        layer = target.layer
    except Exception:
        return None
    if layer is None:
        return None
    return _LAYER_CLASS_PHASE.get(type(layer).__name__)


def _diagrams_for(phase: str):
    """Build a diagram getter scoped to one phase.

    Previously a phase browse returned every diagram in the model -- 88 on Trail
    Power, identical whichever phase was chosen, which made the selector inert.

    That blanket behaviour was itself a fix (note-0044): capellambse's per-layer
    diagram accessors filter on one fixed viewpoint string each, so everything
    reporting "Common" was invisible from every phase. Deriving the layer from
    the target instead dissolves that problem rather than trading it: every
    diagram gets a real layer, so scoping hides nothing.

    The one genuine exception is a diagram whose phase can't be placed -- an EPBS
    diagram (a real Arcadia stage with no browse phase) or one whose target won't
    resolve. Those are shown under EVERY phase rather than none, so the
    note-0044 failure mode cannot recur: nothing is unreachable.
    """
    def getter(m: capellambse.MelodyModel):
        def keep(d) -> bool:
            found = diagram_phase(d)
            # None (unresolvable) and EPBS are both "no phase of its own", and
            # anything in that state stays visible everywhere.
            return found == phase or found not in BROWSE_PHASES

        return [d for d in _all_diagrams(m) if keep(d)]

    return getter


def _model_wide(class_name: str):
    """Build a model-wide (unscoped) search lambda for a given class name.

    Data-modeling elements (ExchangeItem, ExchangeItemElement, Class,
    Association, DataPkg) live under whichever DataPkg they were authored
    in -- not scoped to one architecture layer's XML subtree the way
    per-layer accessors like m.oa.all_requirements assume. Registering
    these under every phase via a per-layer-scoped search would repeat the
    exact note-0037 bug (search rooted at the wrong ancestor misses content
    rooted elsewhere) on day one. Search from the model root instead, same
    fix pattern already proven for Requirement (_all_requirements above).
    """
    return lambda m: m.search(class_name, subclasses=True)



def package_phase(pkg) -> str | None:
    """Which phase a package belongs to, or None if it can't be determined.

    Packages carry their own `.layer` -- unlike a diagram, which has to be
    placed through its target (see `diagram_phase`). Measured on Trail Power:
    25 `*Pkg` objects across 16 classes, and `.layer` resolves for all 25.
    """
    try:
        layer = pkg.layer
    except Exception:
        return None
    if layer is None:
        return None
    return _LAYER_CLASS_PHASE.get(type(layer).__name__)


def _packages_for(phase: str, *class_names: str):
    """Build a package getter scoped to one phase.

    Before this, the only discoverable package type was "Data Package", and it
    was registered as `_model_wide("DataPkg")` under all four phases -- so a PA
    browse also returned OA's and SA's data packages. That is the symptom in
    After_Treatment_System_Notebook/Fabric_MCP_Issues/OBS-0018, and it was
    deliberate rather than accidental: `_model_wide`'s docstring records why
    (note-0037 -- a search rooted at the wrong ancestor misses content rooted
    elsewhere).

    That reasoning still holds for the data-modeling *contents* (Class,
    Association, ExchangeItem and friends), which are authored under whichever
    DataPkg a modeller happened to pick. It does not hold for a package itself:
    search from the model root, then place each result by its own layer. Same
    shape as `_diagrams_for`, for the same reason.

    Two behaviours inherited deliberately from `_diagrams_for`:

    - A package whose layer places it outside the four browse phases, or whose
      layer won't resolve, is shown under EVERY phase rather than none. EPBS's
      `ConfigurationItemPkg` is the real case, and so is an imported
      `CapellaModule`, which note-0037 found sitting above all four layers --
      so the one container the requirements actually live in cannot go missing.

      Note the limit of that rule, found by testing it: it only applies to
      objects a registration actually asks for. `ConfigurationItemPkg` stayed
      invisible until it was named alongside each layer's own component package
      below, because nothing was searching for it -- "shown under every phase"
      cannot rescue a class that is never looked up under any phase.
    - An unknown class name is skipped, not raised. `m.search` raises
      `MissingClassError` for a name this capellambse doesn't know, which would
      otherwise take out an entire phase's browse for one bad entry.
    """
    def getter(m: capellambse.MelodyModel):
        out = []
        seen = set()
        for class_name in class_names:
            try:
                found = m.search(class_name, subclasses=True)
            except Exception:
                # An unknown or ambiguous class name costs that one type, not
                # the whole phase.
                continue
            for pkg in found:
                placed = package_phase(pkg)
                if placed != phase and placed in BROWSE_PHASES:
                    continue
                uuid = getattr(pkg, "uuid", None)
                if uuid is not None:
                    if uuid in seen:
                        continue
                    seen.add(uuid)
                out.append(pkg)
        return out

    return getter


def _in_phase(phase: str, class_name: str):
    """Every `class_name` in one layer. The class name alone does not tell:
    a PhysicalLink also occurs at SA and LA."""
    return lambda m: [o for o in m.search(class_name) if package_phase(o) == phase]


def _function_ports(m, phase: str) -> list:
    return [p for f in getattr(m, phase.lower()).all_functions for p in (*f.outputs, *f.inputs)]


def _ports(phase: str) -> dict:
    """The port browse types of one layer."""
    return {
        "Function Port":  lambda m: _function_ports(m, phase),
        "Component Port": _in_phase(phase, "ComponentPort"),
        "Physical Port":  _in_phase(phase, "PhysicalPort"),
    }


def _state_machine_types(phase: str) -> dict:
    """The state machine browse types of one layer (K-Cup OBS-0039). There were
    none, so a machine could be reached only through its component's fabric."""
    def of(*classes):
        return lambda m: [o for c in classes for o in m.search(c) if package_phase(o) == phase]
    return {
        "State Machine": of("StateMachine"),
        "State":         of(*sorted(state_machines.STATES)),
        "Transition":    of("StateTransition"),
        "State Event":   of(*sorted(state_machines.EVENTS)),
    }


PHASE_COLLECTIONS: dict[str, dict[str, object]] = {
    "OA": {
        "Requirement":      _all_requirements,
        "Entity":           lambda m: m.oa.all_entities,
        "Actor":            lambda m: [e for e in m.oa.all_entities if e.is_actor],
        "Activity":         lambda m: m.oa.all_activities,
        "Capability":       lambda m: m.oa.all_capabilities,
        "Entity Exchange":  lambda m: m.oa.all_entity_exchanges,
        "Activity Exchange": _in_phase("OA", "FunctionalExchange"),
        "Process":          lambda m: m.oa.all_processes,
        **_state_machine_types("OA"),
        "Diagram":          _diagrams_for("OA"),
        "Data Package":               _packages_for("OA", "DataPkg"),
        "Entity Package":             _packages_for("OA", "EntityPkg"),
        "Activity Package":           _packages_for("OA", "OperationalActivityPkg"),
        "Capability Package":         _packages_for("OA", "OperationalCapabilityPkg"),
        "Interface Package":          _packages_for("OA", "InterfacePkg"),
        "Role Package":               _packages_for("OA", "RolePkg"),
        "Requirement Package":        _packages_for("OA", "CapellaModule"),
        "Class":                    _model_wide("Class"),
        "Association":              _model_wide("Association"),
        "Exchange Item":            _model_wide("ExchangeItem"),
        "Exchange Item Element":    _model_wide("ExchangeItemElement"),
        "Data Type":                _model_wide("DataType"),
    },
    "SA": {
        "Requirement":       _all_requirements,
        "Component":         lambda m: m.sa.all_components,
        "Actor":             lambda m: [c for c in m.sa.all_components if c.is_actor],
        "Capability":        lambda m: m.sa.all_capabilities,
        "Function Exchange": lambda m: m.sa.all_function_exchanges,
        "Function":          lambda m: m.sa.all_functions,
        "Mission":           lambda m: m.sa.all_missions,
        "Functional Chain":  lambda m: m.sa.all_functional_chains,
        "Component Exchange": _in_phase("SA", "ComponentExchange"),
        "Physical Link":     _in_phase("SA", "PhysicalLink"),
        **_ports("SA"),
        **_state_machine_types("SA"),
        "Diagram":           _diagrams_for("SA"),
        "Data Package":               _packages_for("SA", "DataPkg"),
        "Component Package":          _packages_for("SA", "SystemComponentPkg", "ConfigurationItemPkg"),
        "Function Package":           _packages_for("SA", "SystemFunctionPkg"),
        "Capability Package":         _packages_for("SA", "CapabilityPkg"),
        "Mission Package":            _packages_for("SA", "MissionPkg"),
        "Interface Package":          _packages_for("SA", "InterfacePkg"),
        "Requirement Package":        _packages_for("SA", "CapellaModule"),
        "Class":                    _model_wide("Class"),
        "Association":              _model_wide("Association"),
        "Exchange Item":            _model_wide("ExchangeItem"),
        "Exchange Item Element":    _model_wide("ExchangeItemElement"),
        "Data Type":                _model_wide("DataType"),
    },
    "LA": {
        "Requirement":        _all_requirements,
        "Capability":         lambda m: m.la.all_capabilities,
        "Component":          lambda m: m.la.all_components,
        "Actor":              lambda m: [c for c in m.la.all_components if c.is_actor],
        "Function":           lambda m: m.la.all_functions,
        "Function Exchange":  lambda m: m.la.all_function_exchanges,
        "Functional Chain":   lambda m: m.la.all_functional_chains,
        "Interface":          lambda m: m.la.all_interfaces,
        "Component Exchange": _in_phase("LA", "ComponentExchange"),
        "Physical Link":      _in_phase("LA", "PhysicalLink"),
        **_ports("LA"),
        **_state_machine_types("LA"),
        "Diagram":            _diagrams_for("LA"),
        "Data Package":               _packages_for("LA", "DataPkg"),
        "Component Package":          _packages_for("LA", "LogicalComponentPkg", "ConfigurationItemPkg"),
        "Function Package":           _packages_for("LA", "LogicalFunctionPkg"),
        "Capability Package":         _packages_for("LA", "CapabilityRealizationPkg"),
        "Interface Package":          _packages_for("LA", "InterfacePkg"),
        "Requirement Package":        _packages_for("LA", "CapellaModule"),
        "Class":                    _model_wide("Class"),
        "Association":              _model_wide("Association"),
        "Exchange Item":            _model_wide("ExchangeItem"),
        "Exchange Item Element":    _model_wide("ExchangeItemElement"),
        "Data Type":                _model_wide("DataType"),
    },
    "PA": {
        "Requirement":        _all_requirements,
        "Component":          lambda m: m.pa.all_components,
        "Actor":              lambda m: [c for c in m.pa.all_components if c.is_actor],
        "Function":           lambda m: m.pa.all_functions,
        "Functional Chain":   lambda m: m.pa.all_functional_chains,
        "Function Exchange":  lambda m: m.pa.all_function_exchanges,
        "Capability":         lambda m: m.pa.all_capabilities,
        "Component Exchange": lambda m: m.pa.all_component_exchanges,
        "Physical Exchange":  lambda m: m.pa.all_physical_exchanges,
        "Physical Link":      lambda m: m.pa.all_physical_links,
        "Physical Path":      lambda m: m.pa.all_physical_paths,
        **_ports("PA"),
        **_state_machine_types("PA"),
        "Diagram":            _diagrams_for("PA"),
        "Data Package":               _packages_for("PA", "DataPkg"),
        "Component Package":          _packages_for("PA", "PhysicalComponentPkg", "ConfigurationItemPkg"),
        "Function Package":           _packages_for("PA", "PhysicalFunctionPkg"),
        "Capability Package":         _packages_for("PA", "CapabilityRealizationPkg"),
        "Interface Package":          _packages_for("PA", "InterfacePkg"),
        "Requirement Package":        _packages_for("PA", "CapellaModule"),
        "Class":                    _model_wide("Class"),
        "Association":              _model_wide("Association"),
        "Exchange Item":            _model_wide("ExchangeItem"),
        "Exchange Item Element":    _model_wide("ExchangeItemElement"),
        "Data Type":                _model_wide("DataType"),
    },
}


def get_phase_types() -> dict[str, list[str]]:
    """Return {phase: [type_label, ...]} for populating the browse UI."""
    return {phase: list(types.keys()) for phase, types in PHASE_COLLECTIONS.items()}


def search_by_name(model, phase: str, obj_type: str, name_query: str,
                   include_teamcenter: bool = False,
                   teamcenter_base_url: str = '') -> list[dict]:
    """Return _object_info dicts from a phase+type collection matching name_query.

    Case-insensitive substring, matched against `name`, `long_name` and
    `prefix`. The last two matter because an imported requirement leaves `name`
    empty: searching for a requirement by its title found nothing at all, since
    the title is in `long_name` (Fabric_MCP_Issues/OBS-0019 #1). `prefix` is
    there so the ID a human cites -- REQ-000004/A -- is a usable query too.

    Matching more fields can only widen results, never drop one that matched
    before, so no existing query changes its answer.
    """
    getter = PHASE_COLLECTIONS.get(phase, {}).get(obj_type)
    if getter is None:
        return []
    q = name_query.strip().lower()
    base = extras.normalise_base(teamcenter_base_url)

    def matches(obj) -> bool:
        if not q:
            return True
        for attr in ('name', 'long_name', 'prefix'):
            value = getattr(obj, attr, None)
            if value is not None and q in str(value).lower():
                return True
        # A port is usually called "CP 2", so people look for its owner.
        return _is_port(obj) and q in _parent_name(obj).lower()

    rows = [_object_info(obj, include_teamcenter, base)
            for obj in getter(model) if matches(obj)]
    if obj_type.endswith(' Port'):
        counts = connections.counts(model)
        for row in rows:
            row['connections'] = counts[row['uuid']]
    return rows


# ---------------------------------------------------------------------------
# UUID parsing
# ---------------------------------------------------------------------------

def parse_uuid_text(text: str) -> list[str]:
    """Split on commas, newlines, or semicolons; strip; deduplicate."""
    parts = re.split(r'[,\n;]+', text)
    seen: set[str] = set()
    result: list[str] = []
    for raw in parts:
        u = raw.strip()
        if u and u not in seen:
            seen.add(u)
            result.append(u)
    return result


# ---------------------------------------------------------------------------
# Object inspection
# ---------------------------------------------------------------------------

def _layer_from_type(type_name: str) -> str:
    """Derive the Capella layer from the class name."""
    if any(x in type_name for x in ('Operational', 'Entity', 'Activity', 'Process')):
        return 'OA'
    if 'System' in type_name:
        return 'SA'
    if 'Logical' in type_name:
        return 'LA'
    if 'Physical' in type_name:
        return 'PA'
    return '—'


def _parent_name(obj) -> str:
    try:
        parent = obj.parent if hasattr(obj, 'parent') else obj.owner
        # str(parent) renders the whole element, which takes half a second on a
        # large model, so it is only for a parent that has no name at all.
        return (parent.name if hasattr(parent, 'name') else str(parent)) or '—'
    except Exception:
        return '—'


def _title_of(obj) -> str | None:
    """A displayable title for an object whose `name` is empty, or None.

    Requirements imported from a Word document through System Modeling
    Workbench (requirement type `PlmRequirement`) leave `name` empty and carry
    the title in `long_name`, with the ID in `prefix`. A browse therefore listed
    all 19 of After_Treatment's requirements as "—", indistinguishable from each
    other without pulling a fabric for every one
    (Fabric_MCP_Issues/OBS-0019 #1).

    capella_tools already relies on these two attributes directly when it
    renders a requirement, so they are the model's own fields rather than a
    guess -- and it already falls back the same way for a relation's name.
    """
    long_name = getattr(obj, "long_name", None)
    if long_name is not None and str(long_name).strip():
        return str(long_name).strip()
    return None


def _is_package(obj) -> bool:
    """Whether this is a package -- a container, not a model element.

    Class name rather than isinstance: the package classes come from several
    capellambse namespaces (and `CapellaModule` from the requirements
    extension), so there is no one base class to test against. Measured on
    Trail Power: 16 distinct `*Pkg` classes.
    """
    name = type(obj).__name__
    return name.endswith("Pkg") or name == "CapellaModule"


def _is_port(obj) -> bool:
    """True for a port, which a diagram draws but a reader does not want listed.

    A PA-layer context diagram's nodes are mostly ports: the AFT Canister's own
    shows 54 PhysicalPorts around 12 PhysicalComponents, named 'PP 2', 'PP 3',
    'PP 21' and repeating, because a port's name is only meaningful beside its
    owner. Listing them buries the twelve components that are the actual answer
    under four times their volume of noise.

    Found on the deployed server against After_Treatment_System, not locally:
    the test model's context diagram is at the LOGICAL layer, which draws no
    ports at all, so every local run showed a clean list. The layer, not the
    code, was what differed.

    Matched on the class-name suffix rather than a fixed list, because the
    families are PhysicalPort, ComponentPort, FunctionInputPort,
    FunctionOutputPort and ComponentExchange's own port types -- an explicit
    list would silently miss whichever one a new model uses.
    """
    return type(obj).__name__.endswith('Port')


def _object_info(obj, include_teamcenter: bool = False, tc_base: str = '') -> dict:
    """One browse row. `tc_base` is already normalised, and implies the ids."""
    type_name = obj.__class__.__name__
    info = {
        'uuid': str(obj.uuid),
        'name': getattr(obj, 'name', '—') or '—',
        'type': type_name,
        'layer': _layer_from_type(type_name),
        'parent': _parent_name(obj),
    }
    # capellambse has no separate actor class: an actor is a component (or OA
    # entity) with is_actor set, so `type` alone can't tell the two apart.
    # Without this, a deliberate actor/behavior pair reads as two duplicate
    # components -- a real review misdiagnosed exactly that
    # (Fabric_MCP_Issues/OBS-0009). Only added where the attribute exists, so
    # functions and exchanges don't carry a meaningless false.
    # An empty name is not a nameless object: see _title_of. Only consulted when
    # `name` gave nothing, so an object that has a real name keeps it.
    if info['name'] == '—':
        title = _title_of(obj)
        if title is not None:
            info['name'] = title
    # The ID a human actually cites (REQ-000004/A). Added only where it exists
    # and is non-empty, following the is_actor rule below -- a blank prefix on
    # every component would be noise.
    prefix = getattr(obj, 'prefix', None)
    if prefix is not None and str(prefix).strip():
        info['prefix'] = str(prefix).strip()
    if hasattr(obj, 'is_actor'):
        info['is_actor'] = bool(obj.is_actor)
    # A physical node and the behavior deployed on it usually share a name, and
    # each has its own status and its own Teamcenter object (OBS-0024).
    nature = getattr(getattr(obj, 'nature', None), 'name', None)
    if nature in ('NODE', 'BEHAVIOR'):
        info['nature'] = nature
    # A diagram's class name carries no layer, so _layer_from_type returns "—"
    # for every one of them. Its viewpoint is the real answer, and now that a
    # phase browse deliberately includes cross-cutting diagrams (see
    # _diagrams_for), a row has to say which kind it is -- otherwise the 26
    # Common diagrams are indistinguishable from the phase's own.
    # A diagram's class name carries no layer, so _layer_from_type returns "—"
    # for every one of them. Fill it from the target's own layer, NOT from the
    # viewpoint: "Common" covers functional chains, sequence and class diagrams
    # from every layer alike, so labelling a row "Common" tells the reader
    # nothing and actively misleads (see diagram_phase).
    #
    # The two are resolved INDEPENDENTLY on purpose. Nesting the layer lookup
    # under a successful viewpoint read means one unreadable decorative field
    # costs the row its real layer -- caught by a test, not by inspection.
    if _is_diagram(obj):
        viewpoint = _viewpoint_of(obj)
        if viewpoint is not None:
            info['viewpoint'] = viewpoint
        if info['layer'] == '—':
            info['layer'] = diagram_phase(obj) or '—'
    # A package's class name carries no layer either -- DataPkg, InterfacePkg,
    # CapellaModule and the rest -- so every package row read '—', which is
    # exactly the complaint in OBS-0018 alongside the missing types themselves.
    # A package has its own .layer, so fill it from that, the same way a diagram
    # is filled from its target. Gated on _is_package rather than on layer == '—'
    # alone: Class, Association and ExchangeItem also read '—', and giving them a
    # layer is a separate question (they are authored under whichever DataPkg a
    # modeller picked, which is why _model_wide exists) rather than a free win.
    elif _is_package(obj) and info['layer'] == '—':
        info['layer'] = package_phase(obj) or '—'
    if type_name in connections.CONNECTS or type_name in connections.CONNECTS.values():
        info['layer'] = package_phase(obj) or info['layer']
    if type_name in connections.CONNECTS and connections.direction(obj):
        info['direction'] = connections.direction(obj)
    if type_name in state_machines.CLASSES:
        info['layer'] = package_phase(obj) or info['layer']
        machine = state_machines.machine_of(obj)
        if machine is not None and machine is not obj:
            info['state_machine'] = machine.name
        if type_name == 'StateTransition':
            src, dst = obj.source, state_machines.target_of(obj)
            info['from'] = getattr(src, 'name', None)
            info['to'] = getattr(dst, 'name', None)
            if info['name'] in ('—', ''):
                info['name'] = f"{info['from']} -> {info['to']}"
        if type_name == 'TimeEvent':
            info['kind'] = getattr(getattr(obj, 'kind', None), 'name', None)
    managed = extras.management(obj)
    if managed:
        info['management'] = managed
    if include_teamcenter or tc_base:
        plm = extras.plm_ids(obj)
        if plm:
            if tc_base:
                plm['url'] = extras.object_url(tc_base, plm['tcuid'])
            info['plm'] = plm
    return info


def resolve_uuids(model, uuid_list: list[str], include_teamcenter: bool = False,
                  teamcenter_base_url: str = '') -> tuple[list[dict], list[str]]:
    """
    Attempt to resolve each UUID against the model.

    Returns:
        resolved  — list of info-dicts for found objects
        not_found — list of UUIDs that could not be resolved
    """
    base = extras.normalise_base(teamcenter_base_url)
    resolved: list[dict] = []
    not_found: list[str] = []
    for u in uuid_list:
        try:
            obj = model.by_uuid(u)
            resolved.append(_object_info(obj, include_teamcenter, base))
        except Exception:
            not_found.append(u)
    return resolved, not_found


# ---------------------------------------------------------------------------
# Fabric generation
# ---------------------------------------------------------------------------

# A fabric is YAML, and until obs-0013 nothing checked that it was. The failure
# this guards is not a MISSING capella_tools -- that raises at import -- but a
# WRONG one: a library 15 commits behind returned 607,758 characters of
# plausible, unparseable text, carried no is_actor field at all, and the call
# reported success. An agent then acts on fields that are not there. Parsing our
# own output is the only check that holds however the library is configured --
# and the only one that does not need to know which configuration is right.
#
# libyaml when the installed wheel carries it: measured 11.2x faster than the
# pure-Python parser on a real 1.87 MB fabric (128 ms against 1,431 ms), which
# is the difference between a check nobody notices and one somebody turns off.
# Both loaders were checked to reject the same malformed shapes with the same
# exception type and the same problem mark -- including the unquoted name
# containing a colon that obs-0013 was actually about -- and to produce an equal
# parse of the same 1.87 MB fabric. SafeLoader is the fallback rather than the
# default because whether libyaml is in the wheel is a fact about the install,
# not something to assume about a machine nobody has measured.
_FABRIC_LOADER = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)


class FabricNotParseable(ValueError):
    """generate_fabric produced text that is not YAML.

    A ValueError subclass so the front ends' existing ``except Exception``
    handlers report it as a readable sentence rather than letting it become a
    transport error.
    """


def _library_file_in_use() -> str:
    """Which ``capella_tools`` file is loaded -- not which directory was asked for.

    ``sys.path.insert(0, ...)`` only wins if nothing imported the package
    already, so a configured path cannot answer this and the module itself has
    to be asked.
    """
    mod = sys.modules.get('capella_tools.capellambse_yaml_manager')
    return getattr(mod, '__file__', '') or (
        '(capella_tools not imported; CAPELLA_TOOLS_PATH='
        + (os.environ.get('CAPELLA_TOOLS_PATH') or 'unset') + ')')


def generate_fabric(session: dict, include_teamcenter: bool = False,
                    teamcenter_base_url: str = '') -> tuple[Path, int, int]:
    """
    Re-open the model and generate a YAML fabric for the resolved UUIDs.

    Progress Status and Review are written wherever they are set. Teamcenter
    ids are opt-in because they grow a large fabric by a tenth or more; a base
    URL implies them, and is written once as a template rather than as a link
    per object. session['teamcenter'] is set to what was found either way.

    Returns:
        yaml_path      — Path to the written .txt file
        object_count   — number of model objects in the output
        artifact_count — published artifacts folded in from a .traceability
                         file, if the repo carries one (0 otherwise)
    """
    aird_path = Path(session['aird_path'])
    uuid_list: list[str] = session['resolved_uuids']
    include_realized: bool = session.get('include_realized', False)
    include_realizing: bool = session.get('include_realizing', False)
    session_id: str = session['session_id']

    model = open_model(aird_path, resources=session.get('resources') or None)

    handler = CapellaYAMLHandler()
    handler.set_realized_refs(include_realized)
    handler.set_realizing_refs(include_realizing)

    tc_base = extras.normalise_base(teamcenter_base_url)
    with_tc = include_teamcenter or bool(tc_base)
    tc_seen = {'mapped': 0, 'unmapped': 0}

    def _extras_of(obj) -> dict:
        if getattr(obj, '_element', None) is None:
            return {}  # a published artifact, not a model object
        out = {}
        managed = extras.management(obj)
        if managed:
            out['management'] = managed
        plm = extras.plm_ids(obj)
        tc_seen['mapped' if plm else 'unmapped'] += 1
        if plm and with_tc:
            out['plm'] = plm
        return out

    # An older Capella_Tools ignores this. Say so instead of claiming ids that
    # are not in the output.
    if with_tc and not hasattr(CapellaYAMLHandler, 'extras'):
        raise RuntimeError(
            'This server\'s Capella_Tools is too old to write Teamcenter ids into a '
            f'fabric. Update it and restart. The copy in use is {_library_file_in_use()}.')
    handler.extras = _extras_of

    for u in uuid_list:
        try:
            obj = model.by_uuid(u)
            handler.primary_objects.append(obj)  
            handler.generate_yaml(obj)
        except Exception:
            pass

    # Published artifacts (Publication for Capella), when the repo carries a
    # <model>.traceability file beside the .aird. Automatic rather than a
    # parameter: the file exists only because someone published it, so its
    # presence is the intent -- and ChatGPT freezes an MCP server's tool list at
    # install, new parameters included, so a flag would be unreachable for
    # existing connectors anyway (cousin_back_log/note-0135).
    #
    # Must run BETWEEN the primary loop above and generate_yaml_referenced_
    # objects below: it appends artifacts to referenced_objects, which the next
    # call is what renders.
    #
    # Guarded as a whole on top of the per-link tolerance added in
    # Capella_Tools. Traceability is additional context; a fabric without it is
    # still the thing the caller asked for, and losing the fabric to a bad
    # publication file would be a poor trade.
    artifact_count = 0
    traceability_path = aird_path.with_suffix('.traceability')
    if traceability_path.exists():
        try:
            from capella_tools import Pub4C  # noqa: PLC0415
            store = Pub4C.Traceability_Store(str(traceability_path))
            before = len(handler.referenced_objects)
            handler.generate_traceability_related_objects(model, store)
            artifact_count = len(handler.referenced_objects) - before
        except Exception as exc:  # noqa: BLE001
            print(f'[fabric] traceability skipped for {traceability_path.name}: {exc}', flush=True)
            artifact_count = 0

    handler.generate_yaml_referenced_objects()
    yaml_content = handler.get_yaml_content()
    if tc_base:
        yaml_content = yaml_content.replace(
            '\n  objects:',
            f'\n  teamcenter_url_template: {json.dumps(extras.url_template(tc_base))}\n  objects:', 1)
    session['teamcenter'] = {**tc_seen, 'included': with_tc}

    archive_stem = Path(session.get('archive_name', 'model')).stem
    yaml_name = f'{archive_stem}_fabric.txt'
    yaml_path = _session_dir(session_id) / yaml_name

    # Built once, so the bytes validated below are exactly the bytes a caller
    # is handed -- the leading comment line included. Reading the file back to
    # check it would be a second answer to the same question.
    document = '# Capella Fabric YAML\n' + yaml_content + '\n'
    with open(yaml_path, 'w', encoding='utf-8') as f:
        f.write(document)

    # Validated AFTER the write, deliberately: whoever has to diagnose this
    # needs the file in front of them, and the message names it.
    try:
        parsed = yaml.load(document, Loader=_FABRIC_LOADER)
    except yaml.YAMLError as exc:
        mark = getattr(exc, 'problem_mark', None)
        where = (f' at line {mark.line + 1}, column {mark.column + 1}'
                 if mark is not None else '')
        problem = getattr(exc, 'problem', None) or str(exc).splitlines()[0]
        raise FabricNotParseable(
            f'The generated fabric is not parseable YAML: {problem}{where}. '
            f'That is usually the capella_tools library being the wrong version '
            f'rather than the model being unusual -- the copy in use is '
            f'{_library_file_in_use()}. The output was still written to '
            f'{yaml_path}, so it can be inspected.') from exc

    # Counted from the parsed fabric. Counting 'primary_uuid:' in the text also
    # counted the schema header's own line, so it was always one too high.
    # Artifacts are entries too, but not model objects, so they are subtracted.
    object_count = len(parsed['model']['objects'] or []) - artifact_count

    return yaml_path, object_count, artifact_count


# ---------------------------------------------------------------------------
# Declarative patch (write)
# ---------------------------------------------------------------------------

# capellambse decl uses !uuid and !promise custom YAML tags; round-trip them
# through our pre-processing by subclassing the loader/dumper so we never
# touch the global yaml.SafeLoader / yaml.SafeDumper singletons.

class _UUIDRef:
    def __init__(self, value: str): self.value = value

class _PromiseRef:
    def __init__(self, value: str): self.value = value

class _PatchLoader(yaml.SafeLoader): pass
class _PatchDumper(yaml.SafeDumper): pass

_PatchLoader.add_constructor('!uuid',    lambda l, n: _UUIDRef(l.construct_scalar(n)))
_PatchLoader.add_constructor('!promise', lambda l, n: _PromiseRef(l.construct_scalar(n)))
_PatchDumper.add_representer(_UUIDRef,    lambda d, v: d.represent_scalar('!uuid', v.value))
_PatchDumper.add_representer(_PromiseRef, lambda d, v: d.represent_scalar('!promise', v.value))

# ARCADIA phase → required Capella class for function/activity children
_PHASE_FUNCTION_TYPE: dict[str, str] = {
    'OA': 'OperationalActivity',
    'SA': 'SystemFunction',
    'LA': 'LogicalFunction',
    'PA': 'PhysicalFunction',
}

# extend: attribute names that hold function/activity children
_FUNCTION_ATTRS = frozenset({
    'functions', 'owned_functions',
    'activities', 'owned_activities',
})

# ARCADIA phase → required Capella class for component children
# SA/LA use 'components'; PA uses 'owned_components' (→ ownedPhysicalComponents in XML).
# Without _type the declarative engine creates malformed Part objects instead of
# real PhysicalComponent/SystemComponent/LogicalComponent elements.
_PHASE_COMPONENT_TYPE: dict[str, str] = {
    'SA': 'SystemComponent',
    'LA': 'LogicalComponent',
    'PA': 'PhysicalComponent',
}

_COMPONENT_ATTRS = frozenset({
    'components',        # SA, LA  (→ ownedSystemComponents / ownedLogicalComponents)
    'owned_components',  # PA      (→ ownedPhysicalComponents)
})


# ---------------------------------------------------------------------------
# Diagram views — something the agent can hand a human to LOOK at
# ---------------------------------------------------------------------------

# Aspects capellambse-context-diagrams registers on model elements. Probed on
# Trail Power at 0.8.2, and the spread is the reason this is a list rather than
# a hardcoded `.context_diagram`:
#
#   context_diagram    11 of 13 element types
#   realization_view   components and functions at every layer
#   data_flow_view     Capability
#   tree_view          Class
#   (none)             FunctionalExchange -- and there are 112 of those in
#                      Trail Power, the single most numerous type in the model
#
# So a hardcoded attribute would fail on the commonest element a user might ask
# about. Discovery also means a new aspect in a later release appears without a
# code change here, and an upgrade cannot leave a stale list quietly wrong.
_VIEW_ASPECTS: tuple[str, ...] = (
    'context_diagram',
    'realization_view',
    'data_flow_view',
    'tree_view',
    'interface_context_diagram',
    'cable_tree_view',
)


def available_aspects(obj) -> list[str]:
    """Which generated views this element supports, in preference order.

    Checked against the CLASS, never the instance: on a capellambse diagram
    object, attribute access is itself a render, so probing an instance with
    hasattr() would draw the diagram just to ask whether it could.
    """
    cls = type(obj)
    return [a for a in _VIEW_ASPECTS if a in dir(cls)]


def view_targets(model, target: str) -> tuple[object, str]:
    """Resolve a uuid or name to (object, kind) where kind is element|diagram.

    A diagram is tried first: a diagram and an element can share a name, and
    asking for "[PAB] Structure" plainly means the diagram.
    """
    for d in _all_diagrams(model):
        if str(getattr(d, 'uuid', '')) == target or getattr(d, 'name', None) == target:
            return d, 'diagram'
    try:
        obj = model.by_uuid(target)
    except Exception:
        obj = None
    if obj is None:
        for phase in BROWSE_PHASES:
            for label in get_phase_types().get(phase, []):
                for info in search_by_name(model, phase, label, target):
                    if info['name'] == target:
                        return model.by_uuid(info['uuid']), 'element'
        raise ValueError(f"No diagram or element matches {target!r}")
    return obj, 'element'


def _svg_img(svg: str) -> str:
    """Embed an SVG as a sandboxed <img> data URI rather than inline markup.

    Inline <svg> executes any <script> it contains; an <img> never does. The
    SVG here is rendered from a CUSTOMER'S model, whose element names and
    descriptions we do not control, so the safe default costs nothing and
    removes the question entirely. The page stays one self-contained file
    either way.

    base64 rather than percent-encoding: predictable ~33% overhead instead of
    a worst case that depends on how much of the payload needs escaping.
    """
    data = base64.b64encode(svg.encode('utf-8')).decode('ascii')
    return f'<img alt="diagram" src="data:image/svg+xml;base64,{data}">'


_VIEW_CSS = """
 body{font:15px/1.55 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;
      background:#f8fafc;color:#1e293b}
 .wrap{max-width:1100px;margin:0 auto;padding:24px 16px}
 h1{font-size:1.4rem;margin:0 0 .15rem}
 .sub{color:#64748b;font-size:.85rem;margin-bottom:1.25rem}
 .card{background:#fff;border:1px solid #e2e8f0;border-radius:10px;
       padding:16px;margin-bottom:18px;overflow:auto}
 .card img{max-width:100%;height:auto;display:block}
 table{border-collapse:collapse;width:100%;font-size:.88rem}
 th,td{text-align:left;padding:.4rem .6rem;border-bottom:1px solid #f1f5f9;
       vertical-align:top}
 th{color:#475569;font-weight:600}
 td.t{color:#64748b;white-space:nowrap}
 .foot{color:#94a3b8;font-size:.78rem;margin-top:1.5rem}
 @media (prefers-color-scheme:dark){
   body{background:#0f172a;color:#e2e8f0}
   .card{background:#1e293b;border-color:#334155}
   th{color:#94a3b8} td.t{color:#94a3b8}
   th,td{border-bottom-color:#334155}
 }
"""


def render_view_html(obj, kind: str, aspect: str, svg: str,
                     elements: list[dict], commit: str,
                     layout: str = 'computed', tc_url: str = '') -> str:
    """One self-contained page: the picture, and what is in it.

    EVERY model-derived string goes through html.escape. This is the hazard the
    YAML work did NOT have: there, a stray character broke a parser loudly;
    here, an element named with markup would be injected into a page a human
    opens in a browser. yaml_safe/yaml_str are the wrong tools and must not be
    reached for out of habit -- different format, different escaping.
    """
    e = html.escape
    name = e(str(getattr(obj, 'name', '') or '(unnamed)'))
    title = f"{name} — {e(aspect.replace('_', ' '))}"

    def tc_link(url: str) -> str:
        return (f'<a href="{e(url)}" target="_blank" rel="noopener noreferrer">'
                'Open in Teamcenter</a>') if url else ''

    linked = bool(tc_url) or any((i.get('plm') or {}).get('url') for i in elements)

    rows = []
    for info in elements:
        link = tc_link((info.get('plm') or {}).get('url', ''))
        rows.append(
            '<tr>'
            f'<td>{e(str(info.get("name", "")))}</td>'
            f'<td class="t">{e(str(info.get("type", "")))}</td>'
            f'<td class="t">{e(str(info.get("layer", "")))}</td>'
            f'<td class="t">{e(str(info.get("uuid", "")))}</td>'
            + (f'<td class="t">{link}</td>' if linked else '')
            + '</tr>'
        )
    table = (
        '<table><thead><tr><th>Name</th><th>Type</th><th>Layer</th>'
        '<th>UUID</th>' + ('<th>Teamcenter</th>' if linked else '')
        + '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table>'
        if rows else '<p class="sub">No related elements resolved.</p>'
    )

    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{title}</title><style>{_VIEW_CSS}</style></head><body><div class="wrap">'
        f'<h1>{title}</h1>'
        f'<div class="sub">{e(kind)} · model at commit {e(commit)}'
        + (f' · {tc_link(tc_url)}' if tc_url else '') + '</div>'
        f'<div class="card">{_svg_img(svg)}</div>'
        f'<div class="card">{table}</div>'
        '<div class="foot">Generated by Cartenza from the Capella model. '
        'The diagram is an image; the table lists what it shows. '
        + ('Positions are the ones saved in the model, so a connection may not '
           'meet its box exactly.' if layout == 'stored' else '')
        + '</div>'
        '</div></body></html>'
    )


# ---------------------------------------------------------------------------
# View links -- a capability in the URL, because the route cannot authenticate
# ---------------------------------------------------------------------------
#
# FastMCP.custom_route's own docstring says it plainly: "Routes using this
# decorator will not require authorization." The page is a customer's model
# content on a public path, so the URL has to carry its own proof.
#
# CAPELLA_VIEW_SECRET if set; otherwise one generated per process. A standalone
# deployment then needs no configuration at all, and its links simply stop
# working after a restart -- honest, and no weaker, since the session they
# point into is gone by then anyway.
#
# Deliberately NOT CARTENZA_CONNECT_SECRET_KEY. That is a Fernet key for
# credentials, and reusing one secret for a second purpose is a habit this
# project has already been bitten by.

VIEW_TTL_SECONDS = 4 * 3600  # matches deploy/cleanup_sessions.sh MAXAGE_HOURS

_VIEW_SECRET = ((os.environ.get('CAPELLA_VIEW_SECRET') or '').strip()
                or secrets.token_urlsafe(32))


def view_token(session_id: str, filename: str, exp: int) -> str:
    """A token good for exactly one page, in one session, until one moment.

    All three are signed together on purpose: a token handed out for one view
    cannot be replayed against another file, or against the same filename in
    somebody else's session.
    """
    msg = f'{session_id}|{filename}|{exp}'.encode('utf-8')
    return hmac.new(_VIEW_SECRET.encode('utf-8'), msg, hashlib.sha256).hexdigest()[:32]


def verify_view_token(session_id: str, filename: str, exp: str | int,
                      token: str) -> bool:
    """True only for an untampered, unexpired token. Never raises."""
    try:
        exp_i = int(exp)
    except (TypeError, ValueError):
        return False
    if not hmac.compare_digest(view_token(session_id, filename, exp_i), token or ''):
        return False
    return time.time() < exp_i


def servable_view_path(session_id: str, filename: str) -> Path | None:
    """The file a /view request names, or None if it is not ours to serve.

    The same two guards app.py:/view has used since the feature shipped, in one
    place now that a second route needs them: the name must be one we generate,
    and the resolved path must still be inside the session directory, so a
    crafted name cannot walk out of it.
    """
    if not (filename.startswith('view_') and filename.endswith('.html')):
        return None
    try:
        base = _session_dir(session_id).resolve()
        target = (base / filename).resolve()
    except Exception:
        return None
    if base not in target.parents or not target.exists():
        return None
    return target


# ---------------------------------------------------------------------------
# Authored diagrams: draw them as the model stores them
# ---------------------------------------------------------------------------
#
# capellambse takes box positions from the .aird but RE-DERIVES where each edge
# meets its box, and that computation fails outright on real models: 12 of Trail
# Power's 88 authored diagrams, 9 of them PAB, die on a bare
# `assert len(intersections) > 0` in diagram/_diagram.py. One of them
# (Demo 2[PAB]) hands it two points 2e-12 apart, so the segment it tries to
# intersect is degenerate -- the arithmetic is the bug, not the model. Reported
# from After_Treatment_System as "S2S Nodes Only ... doesn't intersect
# {'top', 'right'}".
#
# capellambse ships the switch for this, as AIRD_NOSNAP, and with snapping off
# the stored endpoints are used verbatim. Which is what an authored diagram
# wants anyway: the point of one is that a human placed it.
#
# NOT used through the environment variable, which is the obvious-looking answer
# and the wrong one: SNAPPING is read ONCE at import, so AIRD_NOSNAP would have
# to go in the systemd unit and would then apply to generated views too. Those
# lay themselves out with ELK and snap correctly; their output is asserted
# byte-for-byte unchanged in tests/test_diagram_views.py.
#
# The second relaxation is svgwrite's attribute validation. capellambse emits
# `rx` on a `<use>`, which is not valid SVG and which svgwrite refuses, costing
# [LDFB] Convert Light to Electrical Energy its render. A browser ignores an
# attribute it does not know, so the picture was never the problem.

_RENDER_LOCK = threading.Lock()
"""Serializes rendering, because stored_layout() flips process-global state.

A tool call runs in a worker thread, so two renders can overlap and one can
silently relax the other's geometry. Serializing costs throughput -- a cold ELK
render measured 30.8s on the droplet -- and is accepted on purpose: rendering is
CPU-bound on a single droplet, so running two at once buys little, and a lock is
easier to trust than a documented race. Revisit with that trade in hand.
"""


@contextlib.contextmanager
def stored_layout():
    """Render from the layout saved in the model instead of a recomputed one.

    Both SNAPPING bindings have to be set. `_diagram` reads the bare global,
    `aird/_edge_factories.py` reads `diagram.SNAPPING`, and the package-level
    re-export is a separate binding -- assigning one does not touch the other.

    `Parameter.debug` is a property rather than a plain attribute, so the
    descriptor itself is swapped out and put back.
    """
    import svgwrite.params  # noqa: PLC0415 -- a transitive dep of capellambse
    from capellambse import diagram as _diagram_pkg  # noqa: PLC0415
    from capellambse.diagram import _diagram as _diagram_mod  # noqa: PLC0415

    prev = (_diagram_pkg.SNAPPING, _diagram_mod.SNAPPING,
            svgwrite.params.Parameter.debug)
    _diagram_pkg.SNAPPING = False
    _diagram_mod.SNAPPING = False
    svgwrite.params.Parameter.debug = property(lambda self: False)
    try:
        yield
    finally:
        (_diagram_pkg.SNAPPING, _diagram_mod.SNAPPING,
         svgwrite.params.Parameter.debug) = prev


def render_diagram_view(session: dict, target: str, aspect: str = '',
                        commit: str = '', include_teamcenter: bool = False,
                        teamcenter_base_url: str = '') -> dict:
    """Render one view of the model as a self-contained HTML page.

    `target` is a uuid or name, resolving to an existing diagram or to a model
    element whose view is GENERATED (capellambse-context-diagrams). Measured
    warm on Trail Power: 0.1-1.4s and 1.4KB-106KB per view.

    Writes into the session directory and returns the path -- never the body.
    A standalone deployment opens that file directly; a Cartenza agent asks for
    the body separately and promotes it to an html artifact. Returning it
    always would spend a user's context on bytes they are about to read in a
    browser (cousin_back_log/note-0140).

    `artifact_name` is the name the caller should store it under, keyed by
    (target, commit) so an unchanged model is a cache hit. The server owns the
    naming rule so the two sides cannot disagree about what a hit looks like.
    It is None when no commit is known -- the website path unpacks a zip and
    has no git history, so there is nothing to key on and nothing to cache.

    With `teamcenter_base_url` the page links to Teamcenter, and the name is
    also keyed by that address: a saved page without links must not be reused
    when links were asked for. `include_teamcenter` alone returns the target's
    ids in the response and leaves the page as it was.
    """
    tc_base = extras.normalise_base(teamcenter_base_url)
    aird_path = Path(session['aird_path'])
    session_id = session['session_id']
    model = open_model(aird_path, resources=session.get('resources') or None)

    obj, kind = view_targets(model, target)

    def _nodes_of(diagram):
        """The model elements a rendered diagram actually shows.

        Read from the diagram's own nodes rather than walked from the model, so
        the list matches the picture instead of our idea of what should be in
        it. Only valid AFTER render -- the node list is populated by the
        layout, and a cold read returns nothing.

        The two kinds of diagram hand back different things, which is the
        trap here. An AUTHORED diagram yields diagram elements that reference
        the model through `.target`. A GENERATED one yields the model elements
        themselves, with no `.target` at all. Filtering on `.target` therefore
        silently discarded every node of every generated view -- measured on
        Trail Power's Boost, whose six neighbours all arrive as bare
        LogicalComponents. Take the target when there is one, the node itself
        otherwise.
        """
        out = []
        for n in getattr(diagram, 'nodes', []):
            element = getattr(n, 'target', None) or n
            if getattr(element, 'uuid', None) is None:
                continue
            if _is_port(element):
                continue
            try:
                out.append(_object_info(element, tc_base=tc_base))
            except Exception:
                continue
        return out

    if kind == 'diagram':
        # An authored diagram, drawn from the positions the model already holds.
        chosen, layout = 'diagram', 'stored'
        with _RENDER_LOCK, stored_layout():
            svg = obj.render('svg')
            # Inside the block on purpose -- .nodes is populated by the render.
            shown = _nodes_of(obj)
    else:
        aspects = available_aspects(obj)
        if not aspects:
            # Distinguish "this type has no view" from "nothing has a view".
            # The aspects are attributes capellambse-context-diagrams registers
            # on capellambse's classes, so a deployment that skipped installing
            # it reaches this same branch for EVERY element -- and the message
            # below would blame the element type, sending someone to look at
            # their model instead of at the venv.
            try:
                import capellambse_context_diagrams  # noqa: F401,PLC0415
            except ImportError:
                raise ValueError(
                    "No generated views are available at all: "
                    "capellambse-context-diagrams is not installed in this "
                    "environment. Install it (it is pinned in requirements.txt) "
                    "and restart the service."
                ) from None
            raise ValueError(
                f"{type(obj).__name__} {getattr(obj, 'name', '')!r} has no generated "
                "view. FunctionalExchange is the common case -- ask for one of its "
                "functions, or for a diagram by name."
            )
        if aspect and aspect not in aspects:
            raise ValueError(
                f"{type(obj).__name__} supports {', '.join(aspects)}, not {aspect!r}."
            )
        chosen, layout = aspect or aspects[0], 'computed'
        # Takes the same lock, without relaxing anything: an authored render in
        # another thread must not quietly turn this one's snapping off.
        with _RENDER_LOCK:
            # Bind the diagram once. Attribute access on one of these IS a
            # render, so reading the aspect twice lays the graph out twice.
            generated = getattr(obj, chosen)
            svg = generated.render('svg')
            # Was [_object_info(obj)] -- the target and nothing else, which
            # made every context diagram report exactly one element however
            # much it showed: the deployed server reported 1 for all 21
            # Residential_AC components while their SVGs ranged 11KB-61KB. The
            # point of the list is to name what is in the picture, and it was
            # naming what had been asked for instead. The fallback stays for
            # the genuine single-node case -- a top-level component with no
            # neighbours at its layer.
            shown = _nodes_of(generated) or [_object_info(obj, tc_base=tc_base)]

    if isinstance(svg, bytes):
        svg = svg.decode('utf-8')

    about = _object_info(obj, include_teamcenter, tc_base)
    page = render_view_html(obj, kind, chosen, svg, shown, commit or 'unknown',
                            layout, (about.get('plm') or {}).get('url', ''))

    out_dir = _session_dir(session_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[^A-Za-z0-9._-]', '_', f"{getattr(obj, 'uuid', target)}__{chosen}")
    if tc_base:
        safe += '__tc' + hashlib.sha256(tc_base.encode('utf-8')).hexdigest()[:8]
    out_path = out_dir / f'view_{safe}.html'
    # newline='' so the bytes on disk are the bytes we built, on every
    # platform. Without it Windows rewrites each line ending on the way out,
    # and the file is then larger than the 'bytes' we report and than what
    # the /view route serves -- 13861 on disk against 13840 reported,
    # measured. An HTML page is happy with LF, and a page that is
    # byte-identical everywhere is one fewer thing that behaves differently
    # on the droplet than on a laptop.
    out_path.write_text(page, encoding='utf-8', newline='')

    return {
        'path': str(out_path),
        'kind': kind,
        'aspect': chosen,
        'aspects_available': available_aspects(obj) if kind == 'element' else ['diagram'],
        'name': getattr(obj, 'name', '') or '',
        # The page is written as UTF-8, so its length in CHARACTERS is not its
        # length on the wire -- 52814 against 52819 for the AFT Canister, the
        # difference being a few non-ASCII characters in model text. A field
        # named 'bytes' that an agent is told to check before relaying should
        # be the number that decides whether relaying is possible.
        'bytes': len(page.encode('utf-8')),
        'elements': len(shown),
        'layout': layout,
        'artifact_name': (f'capella_views/{safe}__{commit[:7]}.html' if commit else None),
        **{key: about[key] for key in ('management', 'plm') if key in about},
    }


def _resolve_phase_for_uuid(model, uuid_str: str) -> str:
    """Walk the parent chain from a UUID'd object to determine its Capella layer."""
    try:
        current = model.by_uuid(uuid_str)
        for _ in range(20):
            phase = _layer_from_type(type(current).__name__)
            if phase != '—':
                return phase
            parent = getattr(current, 'parent', None) or getattr(current, 'owner', None)
            if parent is None or parent is current:
                break
            current = parent
    except Exception:
        pass
    return '—'


def _is_function_object(obj) -> bool:
    """True if obj is itself a Function/Activity, as opposed to a Component or Pkg."""
    name = type(obj).__name__
    return name.endswith('Function') or name.endswith('Activity')


def _pa_child_function_attr() -> str | None:
    """The attribute of PhysicalFunction that holds its child functions.

    capellambse 0.8.1 binds PhysicalFunction.functions to PhysicalComponent by
    mistake and has no other attribute for them (Fabric_MCP_Issues/OBS-0001).
    A correct one is added beside it rather than over it, because fabrics
    read `functions` and would change. None on a capellambse too old for this.
    """
    containment = getattr(capellambse_model, 'Containment', None)
    namespace = getattr(capellambse_pa, 'NS', None)
    physical = capellambse_pa.PhysicalFunction
    if containment is None or namespace is None:
        return None
    for name in dir(physical):
        found = getattr(physical, name, None)
        if isinstance(found, containment) and found.role_tag == 'ownedFunctions':
            return name
    added = containment('ownedFunctions', (namespace, 'PhysicalFunction'))
    added.__set_name__(physical, 'owned_functions')
    physical.owned_functions = added
    return 'owned_functions'


_PA_CHILD_FUNCTIONS = _pa_child_function_attr()


def _use_pa_child_functions(children: dict) -> None:
    """Move `functions:` to the attribute that works, at every depth."""
    if 'functions' not in children and 'owned_functions' not in children:
        return
    if _PA_CHILD_FUNCTIONS is None:
        raise ValueError(
            "This server's capellambse cannot create child functions under a "
            "PhysicalFunction. Create them in Capella.")
    found = [c for key in ('functions', 'owned_functions') for c in children.pop(key, None) or []]
    children[_PA_CHILD_FUNCTIONS] = found
    for child in found:
        if isinstance(child, dict):
            child['_type'] = 'PhysicalFunction'
            _use_pa_child_functions(child)


def _components_in_functions(model) -> int:
    """How many components sit inside a function, which is never valid. A
    patch shape that still reaches the broken attribute above adds one."""
    xsi = '{http://www.w3.org/2001/XMLSchema-instance}type'
    return sum((e.getparent().get(xsi) or '').endswith(':PhysicalFunction')
               for tree in model._loader.trees.values()
               for e in tree.root.iter('ownedPhysicalComponents'))


def _enforce_function_types(model, patch_data: list) -> None:
    """Inject/correct _type on function/activity children based on each parent's phase."""
    for item in patch_data:
        if not isinstance(item, dict):
            continue
        parent_ref = item.get('parent')
        if not isinstance(parent_ref, _UUIDRef):
            continue
        phase = _resolve_phase_for_uuid(model, parent_ref.value)
        correct_type = _PHASE_FUNCTION_TYPE.get(phase)
        if not correct_type:
            continue
        extend = item.get('extend', {})
        if not isinstance(extend, dict):
            continue
        if phase == 'PA' and type(model.by_uuid(parent_ref.value)).__name__ == 'PhysicalFunction':
            _use_pa_child_functions(extend)
        for attr in _FUNCTION_ATTRS:
            for child in extend.get(attr, []):
                if isinstance(child, dict):
                    child['_type'] = correct_type  # inject if absent, correct if wrong
                    if phase == 'PA':
                        _use_pa_child_functions(child)


# --- OBS-0002: declarative exchange creation --------------------------------

# The one class that may own an exchange with no ports. Everything else
# connects two ports, and connections.plan() decides whether it may.
# Deliberately a CLASS check and not `_resolve_phase_for_uuid(...) == 'OA'`:
# OA is not uniformly port-free. Operational *entities* exchange through
# CommunicationMean, whose role_tag is ownedComponentExchanges and whose
# endpoints are Entity.ports -- so a phase check would wave entity-level
# exchanges straight through the gap note-0017 closed. Keep it on the class.
_EXCHANGE_OWNER_CLASS = 'OperationalActivity'

# Tags that mean "the author wrote HTML on purpose". Anything else containing
# '<' is escaped -- see _description_for_html.
_HTML_TAG_HINTS = ('<p', '<br', '<b>', '<i>', '<em', '<strong', '<ul', '<ol',
                   '<li', '<div', '<span', '<a ', '<h1', '<h2', '<h3', '<table')


def _description_for_html(text: str) -> str:
    """Escape a plain-text description so capellambse's HTML repair can't eat it.

    FunctionalExchange.description is an HTMLStringPOD whose _to_xml runs
    helpers.repair_html. That handles a bare '&' and most stray '<' correctly,
    but a word in angle brackets is parsed as a tag and rewritten: measured,
    "moved <see note>" becomes "moved <see note=''/>", which renders as
    nothing. The text is lost with no error -- the exact failure class this
    change exists to avoid. So a description containing '<' but none of the
    tags an author would actually type is escaped; anything already shaped
    like markup passes through for repair_html to handle properly.
    """
    if '<' not in text and '&' not in text:
        return text
    lowered = text.lower()
    if any(hint in lowered for hint in _HTML_TAG_HINTS):
        return text
    return html.escape(text, quote=False)


def _resolve_exchange_endpoint(model, ref, label: str, name: str):
    """Resolve one end of a connection, or raise saying why not. Whether the
    two ends may be connected is decided later, when both are known.

    Deliberately NOT routed through _resolve_phase_for_uuid: that swallows
    every exception and returns the '-' sentinel, so "this uuid is not in the
    model" and "this uuid is a diagram" come back identical. The author needs
    to know which happened, because the two fixes are different.
    """
    if isinstance(ref, _PromiseRef):
        raise ValueError(
            f"exchange: '{name}' gives {label} as !promise {ref.value} -- wiring an "
            "activity or port created in the SAME patch is not supported yet. Create "
            "them in one patch, then wire them in the next, using the uuids the first "
            "one returns under 'created'."
        )
    if not isinstance(ref, _UUIDRef):
        if ref is None:
            raise ValueError(
                f"exchange: '{name}' is missing {label}:. Both endpoints are required; "
                f"this tool does not infer a direction. Add {label}: !uuid <uuid>."
            )
        raise ValueError(
            f"exchange: '{name}' gives {label} as a plain value ({ref!r}), not a tagged "
            f"reference. Write {label}: !uuid {ref} instead. An untagged value would go "
            "through as an unvalidated IDREF, which is the corruption note-0017 exists "
            "to prevent."
        )
    try:
        obj = model.by_uuid(ref.value)
    except Exception:
        raise ValueError(
            f"exchange: '{name}' {label} uuid {ref.value} is not in this model. Nothing "
            "was changed. Find it with search_model_objects or browse_model (object_type "
            "'Activity' at OA, or 'Function Port', 'Component Port' and 'Physical Port' at "
            "SA, LA and PA) and use the uuid it reports. "
            "A uuid from an earlier session goes stale if the model moved on -- "
            "pull_model_changes first if that is likely."
        ) from None
    return obj


def _require_activity(obj, label: str, name: str) -> None:
    """An interaction with an activity at one end needs one at the other."""
    actual = type(obj).__name__
    if actual != _EXCHANGE_OWNER_CLASS:
        raise ValueError(
            f"exchange: '{name}' {label} uuid {obj.uuid} is a {actual} "
            f"({getattr(obj, 'name', '?')!r}), not an {_EXCHANGE_OWNER_CLASS}. An OA "
            "interaction connects two operational activities directly, with no ports. "
            "Entity-level communication (CommunicationMean) is not created here: draw it "
            "in the Capella desktop editor (note-0017)."
        )


def _activity_ancestry(obj) -> list[str]:
    """Root-ward uuid chain for an activity, itself first.

    Including the object itself is deliberate: it makes a parent/child pair
    resolve to the parent, which is what Capella does. The hop cap and the
    self-reference guard mirror _resolve_phase_for_uuid; the cap is higher
    because this walks containment rather than going just far enough to name
    a layer.
    """
    chain: list[str] = []
    current = obj
    for _ in range(50):
        uuid_val = getattr(current, 'uuid', None)
        if not uuid_val:
            break
        chain.append(uuid_val)
        parent = getattr(current, 'parent', None)
        if parent is None or parent is current:
            break
        current = parent
    return chain


def _lca_for_exchange(model, source, target, name: str) -> str:
    """The activity that should own this exchange: its endpoints' lowest common
    ancestor, which is where Capella itself files a FunctionalExchange.
    """
    tgt_seen = set(_activity_ancestry(target))
    for uuid_val in _activity_ancestry(source):
        if uuid_val not in tgt_seen:
            continue
        owner = model.by_uuid(uuid_val)
        if type(owner).__name__ == _EXCHANGE_OWNER_CLASS:
            return uuid_val
        raise ValueError(
            f"exchange: '{name}' endpoints {getattr(source, 'name', '?')!r} and "
            f"{getattr(target, 'name', '?')!r} have no common {_EXCHANGE_OWNER_CLASS} to "
            "own the interaction -- their nearest shared container is "
            f"{getattr(owner, 'name', '?')!r}, a {type(owner).__name__}, which has no "
            "exchanges attribute. Nothing was changed. Nest both activities under a "
            "shared parent activity, or pass owner: !uuid <activity> naming one that "
            "contains them both."
        )
    raise ValueError(
        f"exchange: '{name}' endpoints {getattr(source, 'name', '?')!r} and "
        f"{getattr(target, 'name', '?')!r} share no common ancestor, so no activity can "
        "own the interaction (Capella files a FunctionalExchange under the lowest common "
        "ancestor of its endpoints). Nothing was changed. They are most likely in "
        "separate activity trees."
    )


def _expand_port_exchange(model, item: dict, spec: dict, source, target) -> dict:
    """Rewrite one `exchange:` between two ports, and return its read-back check."""
    name = spec['name']
    owner = None
    if spec.get('owner') is not None:
        owner = _resolve_exchange_endpoint(model, spec['owner'], 'owner', name)
    planned = connections.plan(model, source, target, name, owner)
    promise_id = spec.get('promise_id') or f"_xch_{uuid.uuid4().hex}"
    source, target = planned['ends']
    ends = [_UUIDRef(source.uuid), _UUIDRef(target.uuid)]
    child: dict = {'_type': planned['class'], 'name': name, 'promise_id': promise_id}
    if planned['class'] == 'PhysicalLink':
        child['ends'] = ends
    else:
        child['source'], child['target'] = ends
    if planned['kind']:
        child['kind'] = planned['kind']
    if spec.get('description') is not None:
        child['description'] = _description_for_html(str(spec['description']))
    if spec.get('summary') is not None:
        child['summary'] = spec['summary']
    item.clear()
    item['parent'] = _UUIDRef(planned['owner'].uuid)
    item['extend'] = {planned['attribute']: [child]}
    return {'promise_id': promise_id, 'name': name, 'class': planned['class'],
            'kind': planned['kind'], 'source': source.uuid, 'target': target.uuid,
            'owner': planned['owner'].uuid}


def _expand_exchanges(model, patch_data: list) -> list[dict]:
    """Rewrite each `exchange:` entry into the canonical parent/extend form,
    computing the owner so the author never has to name it (OBS-0002).

    Two ports are connected by whatever their kind calls for; see
    connections.plan. What follows is about activities, which have no ports.

    An interaction is owned by the activity ABOVE the two it connects, not by
    either endpoint -- so writing the canonical form makes the author know the
    activity tree, which is precisely what a declarative format should spare
    them. Here they give two endpoints and the server works out the owner.

    Runs FIRST in _preprocess_patch, ahead of the guard, so what it produces
    is checked like any hand-written patch. The other way round, a shorthand
    entry carries no `exchanges` key for the guard to inspect, and the
    allow-decision ends up living in two places -- which is how a hole ships.

    Returns one descriptor per created exchange for apply_patch to verify
    after decl.apply(), following _default_cardinality_promises' pattern:
    source and target are unconstrained references that capellambse will not
    check, so reading them back is the only evidence they landed where asked.
    """
    checks: list[dict] = []
    for position, item in enumerate(patch_data, start=1):
        if not isinstance(item, dict) or 'exchange' not in item:
            continue
        if any(key in item for key in ('parent', 'extend', 'set')):
            raise ValueError(
                f"Patch entry #{position} uses both the exchange: shorthand and "
                "parent:/extend:/set:. Use one or the other -- the exchange: form "
                "computes its own owner."
            )
        spec = item['exchange']
        if not isinstance(spec, dict):
            raise ValueError(
                f"Patch entry #{position}: exchange: must be a mapping carrying name, "
                "source and target."
            )
        name = spec.get('name')
        if not name:
            raise ValueError(
                f"exchange: entry #{position} has no name:. An interaction must be "
                "named -- an unnamed FunctionalExchange is indistinguishable from the "
                "hand-drawn ones this is meant to replace. Add name: <interaction name>."
            )
        source = _resolve_exchange_endpoint(model, spec.get('source'), 'source', name)
        target = _resolve_exchange_endpoint(model, spec.get('target'), 'target', name)
        if _EXCHANGE_OWNER_CLASS not in (type(source).__name__, type(target).__name__):
            checks.append(_expand_port_exchange(model, item, spec, source, target))
            continue
        _require_activity(source, 'source', name)
        _require_activity(target, 'target', name)
        if source.uuid == target.uuid:
            raise ValueError(
                f"exchange: '{name}' has the same activity "
                f"({getattr(source, 'name', '?')!r}) as both source and target. Capella "
                "permits a self-loop structurally, but it is almost always a copied "
                "uuid. If one is genuinely intended, draw it in the desktop editor."
            )

        if spec.get('owner') is not None:
            owner_obj = _resolve_exchange_endpoint(model, spec['owner'], 'owner', name)
            _require_activity(owner_obj, 'owner', name)
            shared = set(_activity_ancestry(source)) & set(_activity_ancestry(target))
            if owner_obj.uuid not in shared:
                raise ValueError(
                    f"exchange: '{name}' owner: {getattr(owner_obj, 'name', '?')!r} does "
                    "not contain both endpoints. An explicit owner must be the lowest "
                    "common ancestor or an activity above it, or the interaction is "
                    "filed in a branch unrelated to what it connects. Omit owner: to "
                    "have it computed."
                )
            owner_uuid = owner_obj.uuid
        else:
            owner_uuid = _lca_for_exchange(model, source, target, name)

        promise_id = spec.get('promise_id') or f"_xch_{uuid.uuid4().hex}"
        child: dict = {
            '_type': 'FunctionalExchange',
            'name': name,
            'source': _UUIDRef(source.uuid),
            'target': _UUIDRef(target.uuid),
            'promise_id': promise_id,
        }
        if spec.get('description') is not None:
            child['description'] = _description_for_html(str(spec['description']))
        if spec.get('summary') is not None:
            child['summary'] = spec['summary']

        # Replace the shorthand entry in place, preserving author order --
        # decl applies entries in sequence and a later one may use this promise.
        item.clear()
        item['parent'] = _UUIDRef(owner_uuid)
        item['extend'] = {'exchanges': [child]}

        checks.append({
            'promise_id': promise_id,
            'name': name,
            'source': source.uuid,
            'target': target.uuid,
            'owner': owner_uuid,
        })
    return checks


def _refuse_hidden_connections(node, top: bool = False) -> None:
    """Refuse a connection created anywhere but a patch entry's own extend:.

    Nested inside a new element, or under sync:, its ends cannot be checked:
    an exchange with no ends at all used to be accepted that way.
    """
    if isinstance(node, list):
        for value in node:
            _refuse_hidden_connections(value)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in connections.ATTRIBUTES and not top:
                raise ValueError(
                    f"{key}: is nested inside another element or used outside extend:, so its "
                    "ends cannot be checked. Create the elements and their ports first, then "
                    "connect them with the exchange: form in a later patch (note-0017).")
            _refuse_hidden_connections(value)


def _reject_unsupported_exchange_creation(model, patch_data: list) -> None:
    """Check every connection a patch creates (note-0017, OBS-0002).

    capellambse accepts almost anything as an exchange's source and target,
    and verify_model does not notice, so an unchecked patch reports "ok" while
    the model is wrong. The exchange: form has been expanded by now, so it and
    a hand-written entry pass the same checks here.

    Activities connect directly. Everything else connects two ports. The test
    is the parent's CLASS, not the OA phase: operational entities do have
    ports, and their CommunicationMeans stay refused.

    Renaming an existing exchange with set: name: never reaches this.
    """
    for item in patch_data:
        if not isinstance(item, dict):
            continue
        for key, value in item.items():
            _refuse_hidden_connections(value, top=key == 'extend')
        extend = item.get('extend', {})
        if not isinstance(extend, dict):
            continue
        for attribute in sorted(connections.ATTRIBUTES & extend.keys()):
            _check_connections(model, item.get('parent'), attribute, extend[attribute])


def _check_connections(model, parent_ref, attribute: str, children) -> None:
    if not isinstance(parent_ref, _UUIDRef):
        raise ValueError(
            f"apply_model_patch cannot create {attribute} under a parent given as "
            f"{'!promise' if isinstance(parent_ref, _PromiseRef) else 'that value'}"
            " -- the owner has to exist already so it can be checked. Create the "
            "elements in one patch, then wire them in the next (OBS-0002)."
        )
    try:
        parent_obj = model.by_uuid(parent_ref.value)
    except Exception:
        raise ValueError(
            f"apply_model_patch cannot create {attribute} under parent uuid "
            f"{parent_ref.value} -- it is not in this model. Nothing was changed."
        ) from None
    parent_class = type(parent_obj).__name__
    for child in children if isinstance(children, list) else [children]:
        if not isinstance(child, dict):
            raise ValueError(f"{attribute}: takes new connections only.")
        name = child.get('name')
        if not name:
            raise ValueError(f"A new entry in {attribute}: has no name:.")
        ends = ((child.get('ends') or [None, None]) if attribute == 'physical_links'
                else [child.get('source'), child.get('target')])
        if not isinstance(ends, list) or len(ends) != 2:
            raise ValueError(f"'{name}' needs ends: [!uuid <port>, !uuid <port>]. The "
                             "exchange: form writes this for you.")
        for label, ref in zip(('source', 'target'), ends):
            if not isinstance(ref, _UUIDRef):
                raise ValueError(
                    f"{attribute}: '{name}' under {getattr(parent_obj, 'name', '?')!r} has no valid "
                    f"{label}: -- it must be !uuid <uuid>. An untagged or missing one "
                    "becomes a dangling reference nothing downstream catches (note-0017). "
                    "The exchange: shorthand resolves and checks both ends for you."
                )
        source, target = (_resolve_exchange_endpoint(model, ref, label, name)
                          for label, ref in zip(('source', 'target'), ends))
        if parent_class == _EXCHANGE_OWNER_CLASS and attribute == 'exchanges':
            _require_activity(source, 'source', name)
            _require_activity(target, 'target', name)
            continue
        planned = connections.plan(model, source, target, name, parent_obj)
        if (planned['attribute'] != attribute
                or child.get('_type', planned['class']) != planned['class']):
            raise ValueError(f"'{name}' is a {planned['class']}, which a {parent_class} holds in "
                             f"{planned['attribute']}:, not {attribute}:.")
        if planned['kind'] and child.setdefault('kind', planned['kind']) != planned['kind']:
            raise ValueError(f"'{name}' must have kind {planned['kind']} between these ports. "
                             "Leave kind: out to have it set.")
        if planned['kind']:
            child['source'], child['target'] = (_UUIDRef(end.uuid) for end in planned['ends'])


_PORT_ATTRS = frozenset({'outputs', 'inputs', 'ports', 'physical_ports'})


def _check_port_children(owner_name, nature: str | None, children: dict) -> None:
    """Check the new ports among `children`, at any depth. `nature` is their
    owner's, and None at SA and LA, where components have none."""
    for attribute, entries in children.items():
        for child in entries if isinstance(entries, list) else []:
            if not isinstance(child, dict):
                continue
            kind = child.get('_type')
            if attribute in _PORT_ATTRS or kind in connections.CONNECTS:
                where = f"New port '{child.get('name') or ''}' on {owner_name!r}"
                if not child.get('name'):
                    raise ValueError(f"{where} has no name:. Name it after its interface.")
                if attribute == 'physical_ports' or kind == 'PhysicalPort':
                    if nature not in (None, 'NODE'):
                        raise ValueError(f"{where}: physical ports belong on nodes "
                                         f"(nature: NODE). This component is {nature}.")
                elif attribute == 'ports' or kind == 'ComponentPort':
                    if (child.setdefault('kind', 'FLOW') == 'FLOW'
                            and child.get('orientation') not in ('IN', 'OUT', 'INOUT')):
                        raise ValueError(f"{where} needs orientation: IN, OUT or INOUT.")
            _check_port_children(
                child.get('name'),
                None if nature is None else str(child.get('nature') or 'UNSET'), child)


def _check_new_ports(model, patch_data: list) -> None:
    """Check the ports a patch creates. Their owner may be new as well."""
    promised: dict[str, dict] = {}

    def index(node) -> None:
        if isinstance(node, dict):
            if node.get('promise_id'):
                promised[str(node['promise_id'])] = node
            node = list(node.values())
        if isinstance(node, list):
            for value in node:
                index(value)

    index(patch_data)
    for item in patch_data:
        if not isinstance(item, dict) or not isinstance(item.get('extend'), dict):
            continue
        ref, name, nature = item.get('parent'), 'its parent', None
        if isinstance(ref, _UUIDRef):
            try:
                parent = model.by_uuid(ref.value)
            except Exception:
                continue  # decl.apply reports this one
            name = getattr(parent, 'name', name)
            if type(parent).__name__ in ('PhysicalComponent', 'PhysicalComponentPkg'):
                nature = getattr(getattr(parent, 'nature', None), 'name', None) or 'UNSET'
        elif isinstance(ref, _PromiseRef) and ref.value in promised:
            name = promised[ref.value].get('name')
            nature = promised[ref.value].get('nature')
        changes = item.get('set')
        if nature and isinstance(changes, dict) and changes.get('nature'):
            nature = str(changes['nature'])
        _check_port_children(name, nature, item['extend'])


def _take_deploy_entries(model, patch_data: list) -> list[tuple]:
    """Remove the `deploy:` entries and return the Parts to link. capellambse
    cannot create a deployment from a patch, so these are applied directly."""
    deployments: list[tuple] = []
    remaining: list = []
    for position, item in enumerate(patch_data, start=1):
        if not isinstance(item, dict) or 'deploy' not in item:
            remaining.append(item)
            continue
        where = f"Patch entry #{position} (deploy)"
        spec = item['deploy']
        if len(item) != 1 or not isinstance(spec, dict) or set(spec) != {'behavior', 'node'}:
            raise ValueError(f"{where}: must stand alone and takes behavior: and node:.")
        found = []
        for label in ('behavior', 'node'):
            if not isinstance(spec[label], _UUIDRef):
                raise ValueError(f"{where}: {label} must be !uuid <component> and already exist.")
            try:
                found.append(model.by_uuid(spec[label].value))
            except Exception:
                raise ValueError(f"{where}: no element has uuid {spec[label].value}.") from None
        pair = connections.check_deployment(model, *found, where)
        if any(pair[0].uuid == earlier[0].uuid for earlier in deployments):
            raise ValueError(f"{where}: this patch already deploys {found[0].name!r}.")
        deployments.append(pair)
    patch_data[:] = remaining
    return deployments


def _normalize_pa_component_key(model, patch_data: list) -> None:
    """Rewrite extend: components: -> extend: owned_components: for PA-phase
    parents, but only when this model's PhysicalComponent class actually has
    the owned_components/related_components split (note-0021).

    Current capellambse deprecates PhysicalComponent.components as a
    non-model-coupled computed property (related_components), moving the
    real containment to owned_components -- extending 'components' directly
    raises "not model-coupled" from capellambse's generic decl engine. But
    older capellambse installs (still common among Siemens customers on
    Capella 6.1-era tooling) predate that split: there, 'components' IS the
    real, model-coupled containment, and rewriting it would break instead of
    fix. Capella_Tools' own capellambse_yaml_manager.py already defends this
    exact same way (`hasattr(type(obj), "related_components")`) -- mirrored
    here so this tool supports both.
    """
    for item in patch_data:
        if not isinstance(item, dict):
            continue
        parent_ref = item.get('parent')
        if not isinstance(parent_ref, _UUIDRef):
            continue
        if _resolve_phase_for_uuid(model, parent_ref.value) != 'PA':
            continue
        extend = item.get('extend', {})
        if not isinstance(extend, dict) or 'components' not in extend:
            continue
        try:
            parent_obj = model.by_uuid(parent_ref.value)
        except Exception:
            continue
        if not hasattr(type(parent_obj), 'related_components'):
            continue  # older capellambse: components IS the real containment -- leave it
        children = extend.pop('components')
        extend.setdefault('owned_components', []).extend(children)


def _enforce_component_types(model, patch_data: list) -> None:
    """Inject _type on component children where absent to prevent Part object creation."""
    for item in patch_data:
        if not isinstance(item, dict):
            continue
        parent_ref = item.get('parent')
        if not isinstance(parent_ref, _UUIDRef):
            continue
        phase = _resolve_phase_for_uuid(model, parent_ref.value)
        correct_type = _PHASE_COMPONENT_TYPE.get(phase)
        if not correct_type:
            continue
        extend = item.get('extend', {})
        if not isinstance(extend, dict):
            continue
        for attr in _COMPONENT_ATTRS:
            for child in extend.get(attr, []):
                if isinstance(child, dict) and '_type' not in child:
                    child['_type'] = correct_type


def _pv_type_from_value(value) -> str | None:
    """Return the correct capellambse PropertyValue class name for a Python value."""
    if isinstance(value, bool):  return 'BooleanPropertyValue'   # bool before int!
    if isinstance(value, int):   return 'IntegerPropertyValue'
    if isinstance(value, float): return 'FloatPropertyValue'
    if isinstance(value, str):   return 'StringPropertyValue'
    return None


def _enforce_pv_types(patch_data: list) -> None:
    """Inject _type on PropertyValueGroup and property value children where absent.

    Also back-references each newly-extended group onto its owning component's
    applied_property_value_groups (note-0028): owned_property_value_groups
    (containment) and applied_property_value_groups (association) are
    independent Capella attributes, so a group created via `extend:
    property_value_groups:` alone is structurally present in the XML but never
    counted as "applied" -- Capella silently ignores it. Assigns a promise_id
    to the new group (if it doesn't already have one) and appends a matching
    !promise reference into the same parent's applied_property_value_groups.
    """
    for item in patch_data:
        if not isinstance(item, dict):
            continue
        for block_key in ('extend', 'set'):
            block = item.get(block_key, {})
            if not isinstance(block, dict):
                continue
            for pvg in block.get('property_value_groups', []):
                if not isinstance(pvg, dict):
                    continue
                if '_type' not in pvg:
                    pvg['_type'] = 'PropertyValueGroup'
                for pv in pvg.get('property_values', []):
                    if isinstance(pv, dict) and '_type' not in pv:
                        t = _pv_type_from_value(pv.get('value'))
                        if t:
                            pv['_type'] = t
                if block_key == 'extend':
                    promise_id = pvg.get('promise_id')
                    if not promise_id:
                        promise_id = f"_pvg_{uuid.uuid4().hex}"
                        pvg['promise_id'] = promise_id
                    block.setdefault('applied_property_value_groups', []).append(
                        _PromiseRef(promise_id)
                    )
            for pv in block.get('property_values', []):
                if isinstance(pv, dict) and '_type' not in pv:
                    t = _pv_type_from_value(pv.get('value'))
                    if t:
                        pv['_type'] = t


_PROPERTY_CARDINALITY_ATTRS = frozenset({'properties', 'owned_properties', 'owned_features'})


def _default_cardinality_promises(patch_data: list) -> list[str]:
    """Ensure new Property/ExchangeItemElement children get a promise_id so
    their default min_card/max_card (note-0044 item 1, cousin_back_log) can
    be stamped after decl.apply() creates them.

    Capella Studio defaults a new property's/exchange-item-element's Min/Max
    Card to 1/1; apply_model_patch previously left it unset entirely.
    Confirmed empirically: neither decl.py's YAML engine nor a plain scalar/
    dict assignment can create a fresh min_card/max_card -- both are
    Single-wrapped Containment references to a whole LiteralNumericValue
    object, and every generic-engine path only knows how to append into
    lists or mutate an *existing* sub-object, never create a new one into
    an empty Single slot. The only way found: after the real object exists,
    assign capellambse.model.NewObject('LiteralNumericValue', value='1')
    directly via Python (bypassing decl.py entirely for this one step).
    That requires a real object reference, which doesn't exist until
    decl.apply() runs -- so this pass only ensures every such child has a
    promise_id (generating one if absent), and apply_patch resolves those
    promises against decl.apply()'s own return value afterward to do the
    actual stamping. Skips any child that already specifies its own
    min_card/max_card -- explicit intent in the patch is never overridden.
    """
    promise_ids: list[str] = []

    def _ensure_promise(child: dict) -> None:
        if 'min_card' in child or 'max_card' in child:
            return
        promise_id = child.get('promise_id')
        if not promise_id:
            promise_id = f"_card_{uuid.uuid4().hex}"
            child['promise_id'] = promise_id
        promise_ids.append(promise_id)

    for item in patch_data:
        if not isinstance(item, dict):
            continue
        extend = item.get('extend', {})
        if not isinstance(extend, dict):
            continue
        for attr in _PROPERTY_CARDINALITY_ATTRS | {'elements'}:
            for child in extend.get(attr, []):
                if isinstance(child, dict):
                    _ensure_promise(child)
        for ei in extend.get('exchange_items', []):
            if not isinstance(ei, dict):
                continue
            for child in ei.get('elements', []):
                if isinstance(child, dict):
                    _ensure_promise(child)

    return promise_ids


def _verify_created_exchanges(promises, checks: list[dict]) -> None:
    """Read each created exchange or link back and raise if it isn't what was asked.

    This has to happen here rather than in verify_model, for two reasons.
    verify_model loads the model from disk, so by the time it ran the bad
    exchange would already be committed -- and note-0017 recorded that it
    does not detect this shape of corruption anyway.

    Raising is safe to treat as fatal: apply_patch opened a fresh model and
    model.save() is the only write, so an exception from here returns the
    standard error dict with the in-memory tree dropped and the working copy
    byte-identical. Nothing to roll back.

    source and target are the point. They are unconstrained references --
    capellambse will let an exchange point at a capability, a component, or
    nothing -- so reading them back is the only evidence the IDREFs landed
    where the patch asked. The owner is checked too, which catches the
    exchange being filed somewhere other than the computed ancestor.
    """
    for check in checks:
        obj = promises.get(decl.Promise(check['promise_id']))
        if obj is None:
            raise ValueError(
                f"apply_model_patch reported creating the interaction "
                f"{check['name']!r} but it cannot be read back. The model was NOT "
                "saved and the working copy is unchanged. This is a tool defect, not "
                "a problem with the patch -- please report it with the patch that "
                "produced it."
            )
        actual_class = type(obj).__name__
        observed = {
            'class': actual_class,
            'source': getattr(getattr(obj, 'source', None), 'uuid', None),
            'target': getattr(getattr(obj, 'target', None), 'uuid', None),
            'owner': getattr(getattr(obj, 'parent', None), 'uuid', None),
        }
        if actual_class == 'PhysicalLink':
            observed['source'], observed['target'] = ([e.uuid for e in obj.ends] + [None, None])[:2]
        expected = {
            'class': check.get('class', 'FunctionalExchange'),
            'source': check['source'],
            'target': check['target'],
            'owner': check['owner'],
        }
        if check.get('kind'):
            observed['kind'], expected['kind'] = obj.kind.name, check['kind']
        wrong = [k for k in expected if observed[k] != expected[k]]
        if wrong:
            detail = '; '.join(
                f"{k} is {observed[k]!r}, expected {expected[k]!r}" for k in wrong
            )
            raise ValueError(
                f"apply_model_patch created the interaction {check['name']!r} but it did "
                f"not verify: {detail}. The model was NOT saved and the working copy is "
                "unchanged -- re-read it with browse_model before retrying. This is a "
                "tool defect, not a problem with the patch; please report it with the "
                "patch that produced it."
            )


_MANAGEMENT_KEYS = {'progress_status', 'review', 'select', 'elements', 'include_children'}
_SELECT_KEYS = {'phase', 'object_type', 'name_query', 'current_status', 'nature'}


def _select_for_management(model, select, where: str) -> list:
    """The elements a management `select:` names, main model only."""
    if not isinstance(select, dict) or set(select) - _SELECT_KEYS:
        raise ValueError(f"{where}: select takes {', '.join(sorted(_SELECT_KEYS))}.")
    phase = str(select.get('phase') or '').strip().upper()
    wanted = re.sub(r'[_-]+', ' ', str(select.get('object_type') or '')).strip().lower()
    types = {t.lower(): t for t in get_phase_types().get(phase, [])}
    if wanted not in types:
        raise ValueError(
            f"{where}: select needs a phase (OA, SA, LA, PA) and an object_type "
            f"that list_object_types() lists for it. Got {select.get('phase')!r} / "
            f"{select.get('object_type')!r}.")
    rows = search_by_name(model, phase, types[wanted], str(select.get('name_query') or ''))
    if 'nature' in select:
        nature = str(select['nature']).strip().upper()
        if nature not in ('NODE', 'BEHAVIOR') or phase != 'PA':
            raise ValueError(f"{where}: nature is NODE or BEHAVIOR, and applies to PA "
                             f"components only. Got {select['nature']!r} at {phase}.")
        rows = [r for r in rows if r.get('nature') == nature]
    found = [model.by_uuid(u) for u in dict.fromkeys(r['uuid'] for r in rows)]
    found = [o for o in found if extras.in_main_model(model, o)]
    if 'current_status' in select:
        found = [o for o in found if extras.can_hold_status(o)
                 and extras.status_name(o) == select['current_status']]
    return found


def _take_management_entries(model, patch_data: list) -> list[dict]:
    """Remove the `management:` entries from a patch and validate them.

    capellambse can set a status only by the uuid of a literal that differs in
    every model, and cannot clear one at all, so these are applied directly.
    Everything that can be refused is refused here, before anything changes.
    """
    changes: list[dict] = []
    remaining: list = []
    for position, item in enumerate(patch_data, start=1):
        if not isinstance(item, dict) or 'management' not in item:
            remaining.append(item)
            continue
        where = f"Patch entry #{position} (management)"
        spec = item['management']
        if len(item) != 1 or not isinstance(spec, dict) or set(spec) - _MANAGEMENT_KEYS:
            raise ValueError(
                f"{where}: must stand alone and takes only "
                f"{', '.join(sorted(_MANAGEMENT_KEYS))}.")
        if not {'progress_status', 'review'} & set(spec):
            raise ValueError(f"{where}: give progress_status, review or both.")
        if not isinstance(spec.get('include_children', False), bool):
            raise ValueError(f"{where}: include_children must be true or false.")

        literals = extras.status_literals(model)
        select = spec.get('select')
        names = [spec.get('progress_status')]
        if isinstance(select, dict):
            names.append(select.get('current_status'))
        for name in names:
            if name is not None and name not in literals:
                raise ValueError(
                    f"{where}: this model has no progress status {name!r}. "
                    f"It defines: {', '.join(literals) or 'none'}.")
        if not isinstance(spec.get('review'), (str, type(None))):
            raise ValueError(f"{where}: review must be text, or null to clear it.")

        listed = spec.get('elements') or []
        if not isinstance(listed, list):
            raise ValueError(f"{where}: elements must be a list of uuids.")
        targets: dict[str, object] = {}
        for ref in listed:
            wanted = str(ref.value if isinstance(ref, _UUIDRef) else ref)
            try:
                obj = model.by_uuid(wanted)
            except Exception:
                raise ValueError(f"{where}: no element has uuid {wanted}.") from None
            if not extras.in_main_model(model, obj):
                raise ValueError(
                    f"{where}: {wanted} belongs to a dependency library. "
                    "Change it in that library's own repository.")
            targets[wanted] = obj
        if select is not None:
            for obj in _select_for_management(model, select, where):
                targets[str(obj.uuid)] = obj
        if not targets:
            raise ValueError(f"{where}: no elements match, so there is nothing to set.")
        for key, obj in targets.items():
            if not extras.can_hold_status(obj):
                raise ValueError(
                    f"{where}: {type(obj).__name__} {key} cannot take a status or review "
                    "here. Requirements have neither, and a diagram's are set in Capella.")

        skipped = 0
        if spec.get('include_children'):
            for parent in list(targets.values()):
                for element in model._loader.iterdescendants(parent._element):
                    if not element.get('id') or element.get('id') in targets:
                        continue
                    try:
                        child = model.by_uuid(element.get('id'))
                        wanted_child = extras.worth_a_status(child)
                    except Exception:
                        wanted_child = False
                    if wanted_child:
                        targets[element.get('id')] = child
                    else:
                        skipped += 1
        changes.append({'spec': spec, 'targets': list(targets.values()),
                        'literals': literals, 'children_skipped': skipped})
    patch_data[:] = remaining
    return changes


def _apply_management(changes: list[dict]) -> list[dict]:
    """Set what _take_management_entries validated, and report what changed."""
    reports = []
    for change in changes:
        spec = change['spec']
        changed, previous = 0, {}
        for obj in change['targets']:
            before = (extras.status_name(obj), obj._element.get('review') or None)
            if 'progress_status' in spec:
                label = before[0] or 'not set'
                previous[label] = previous.get(label, 0) + 1
                extras.set_status(obj, change['literals'].get(spec['progress_status']))
            if 'review' in spec:
                extras.set_review(obj, spec['review'])
            changed += before != (extras.status_name(obj), obj._element.get('review') or None)
        report = {'changed': changed, 'already_set': len(change['targets']) - changed}
        if 'progress_status' in spec:
            report['previous_status'] = previous
        if spec.get('include_children'):
            report['children_skipped'] = change['children_skipped']
        reports.append(report)
    return reports


def _save_model(model) -> None:
    """Save, allowing for the one harmless reason capellambse refuses.

    A model published with Publication for Capella references a .traceability
    file. capellambse does not know that type, so it marks the model possibly
    corrupt and then refuses every save (Fabric_MCP_Issues/OBS-0022). The file
    holds no model content and is never written here, and the clone is a git
    checkout, so the previous state is recoverable. Any other ignored file may
    be real model content and is still refused. So are uuids repeated across
    files, checked here because capellambse 0.8.1's own check never fires: it
    compares each file against a set it does not fill.
    """
    try:
        model.save()
        return
    except CorruptModelError:
        ignored = set()
        for tree in model._loader.trees.values():
            refs = [h.split('#')[0] for h in tree.root.xpath('.//referencedAnalysis/@href')]
            refs += tree.root.xpath('.//semanticResources/text()')
            ignored |= {urllib.parse.unquote(str(r)) for r in refs
                        if Path(urllib.parse.unquote(str(r))).suffix not in VALID_EXTS}
        if not ignored:
            raise
        unknown = sorted(r for r in ignored if not r.endswith('.traceability'))
        if unknown:
            raise ValueError(
                'Not saved: the model references files this server cannot read, so '
                f'saving could lose content: {", ".join(unknown)}') from None
    seen: set[str] = set()
    for path, tree in model._loader.trees.items():
        ids = set(tree.enumerate_uuids())
        if seen & ids:
            raise ValueError(
                f'Not saved: {path.name} repeats uuids already used in another file '
                f'of this model, for example {sorted(seen & ids)[0]}.')
        seen |= ids
    model.save(i_have_a_recent_backup=True)


def _author_promises(node) -> list[str]:
    """Every promise_id the author wrote, in order."""
    if isinstance(node, list):
        return [p for value in node for p in _author_promises(value)]
    if isinstance(node, dict):
        own = [str(node['promise_id'])] if node.get('promise_id') else []
        return own + _author_promises(list(node.values()))
    return []


_TEXT_KEYS = ('name', 'long_name', 'summary', 'description', 'prefix', 'promise_id')


def _refuse_coerced_text(node, path: str = 'patch') -> None:
    """Refuse a name that YAML read as a boolean or number.

    An unquoted Off, On, Yes or No is a boolean to YAML 1.1, so a state named
    Off reached capellambse as False and failed with "Argument must be bytes
    or unicode, got 'bool'" -- found building a state machine (OBS-0039).
    The original spelling is gone by then, so the patch is refused with the fix.
    """
    if isinstance(node, list):
        for i, item in enumerate(node):
            _refuse_coerced_text(item, f'{path}[{i}]')
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in _TEXT_KEYS and isinstance(value, (bool, int, float)):
                if isinstance(value, bool):
                    shown = 'true, yes or on' if value else 'false, no or off'
                    kind = 'a boolean'
                else:
                    shown, kind = value, 'a number'
                raise ValueError(
                    f"{path}: {key}: was read as {kind} ({shown}), not text. "
                    f"Quote it, for example {key}: \"Off\".")
            _refuse_coerced_text(value, f'{path}.{key}')


def _preprocess_patch(model, patch_yaml: str) -> tuple[
        str, list[str], list[dict], list[dict], list[tuple], list[str], list[dict]]:
    """Parse patch YAML, enforce ARCADIA type conventions, re-serialize.

    Returns the processed YAML, any promise_ids needing a default
    min_card/max_card stamped after decl.apply() runs (note-0044), a
    descriptor per connection created via the exchange: shorthand for
    apply_patch to read back afterwards (OBS-0002), the validated management:
    and deploy: entries for apply_patch to carry out, the author's own
    promise_ids, and the guard: and expression: entries (OBS-0039).
    """
    try:
        patch_data = yaml.load(patch_yaml, Loader=_PatchLoader)
    except yaml.YAMLError:
        return patch_yaml, [], [], [], [], [], []  # pass through; decl.apply() will surface the error
    if not isinstance(patch_data, list):
        return patch_yaml, [], [], [], [], [], []
    _refuse_coerced_text(patch_data)
    management = _take_management_entries(model, patch_data)
    deployments = _take_deploy_entries(model, patch_data)
    texts = state_machines.take_text_entries(patch_data, _UUIDRef, _PromiseRef)
    author_promises = _author_promises(patch_data)
    # Expansion first, so the guard below inspects what it produced.
    exchange_checks = _expand_exchanges(model, patch_data)
    _reject_unsupported_exchange_creation(model, patch_data)
    _check_new_ports(model, patch_data)
    _normalize_pa_component_key(model, patch_data)
    _enforce_function_types(model, patch_data)
    _enforce_component_types(model, patch_data)
    _enforce_pv_types(patch_data)
    cardinality_promise_ids = _default_cardinality_promises(patch_data)
    processed = yaml.dump(patch_data, Dumper=_PatchDumper, default_flow_style=False, allow_unicode=True)
    return (processed, cardinality_promise_ids, exchange_checks, management,
            deployments, author_promises, texts)


def apply_patch(session: dict, patch_yaml: str) -> dict:
    """Apply a declarative YAML patch to the model and save it to disk."""
    aird_path = Path(session['aird_path'])
    model = open_model(aird_path, resources=session.get('resources') or None)
    try:
        (processed_yaml, cardinality_promise_ids, exchange_checks,
         management, deployments, author_promises, texts) = _preprocess_patch(model, patch_yaml)
        misplaced = _components_in_functions(model)
        before = state_machines.snapshot(model)
        # A patch holding only guard:/expression: entries leaves nothing for decl.
        promises = (decl.apply(model, io.StringIO(processed_yaml))
                    if processed_yaml.strip() not in ('', '[]') else {})
        _verify_created_exchanges(promises, exchange_checks)
        # States: what Capella adds on creation, then what it would refuse to draw.
        new_states = state_machines.complete(model, before)
        state_machines.check(model, before, new_states)
        state_machines.resolve_text_targets(model, texts, promises, decl.Promise)
        written = state_machines.apply_text(model, texts)
        state_machines.verify_text(model, written)
        if _components_in_functions(model) > misplaced:
            raise ValueError(
                "Not saved: this patch would put a component inside a function. For child "
                "functions at PA, name the parent function with !uuid.")
        for behavior_part, node_part in deployments:
            connections.deploy(behavior_part, node_part)
        for pid in cardinality_promise_ids:
            obj = promises.get(decl.Promise(pid))
            if obj is None:
                continue
            if getattr(obj, 'min_card', 'n/a') is None:
                obj.min_card = capellambse_model.NewObject('LiteralNumericValue', value='1')
            if getattr(obj, 'max_card', 'n/a') is None:
                obj.max_card = capellambse_model.NewObject('LiteralNumericValue', value='1')
        managed = _apply_management(management)
        # The next patch connects what this one made, and needs the uuids.
        created = [{'promise_id': pid, 'uuid': str(obj.uuid), 'type': type(obj).__name__,
                    'name': getattr(obj, 'name', '') or ''}
                   for pid in author_promises
                   if (obj := promises.get(decl.Promise(pid))) is not None]
        _save_model(model)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}
    return {"status": "ok",
            **({"created": created} if created else {}),
            **({"texts": written} if written else {}),
            **({"deployed": len(deployments)} if deployments else {}),
            **({"management": managed} if managed else {})}


# ---------------------------------------------------------------------------
# Verification / quality scan
# ---------------------------------------------------------------------------

_VERIFY_ACCESSORS: dict[str, dict[str, object]] = {
    "OA": {
        "entities":   lambda m: m.oa.all_entities,
        "activities": lambda m: m.oa.all_activities,
    },
    "SA": {
        "components": lambda m: m.sa.all_components,
        "functions":  lambda m: m.sa.all_functions,
    },
    "LA": {
        "components": lambda m: m.la.all_components,
        "functions":  lambda m: m.la.all_functions,
    },
    "PA": {
        "components": lambda m: m.pa.all_components,
        "functions":  lambda m: m.pa.all_functions,
    },
}


def verify_phase(session: dict, phase: str) -> dict:
    """Scan a model phase for common quality issues."""
    accessors = _VERIFY_ACCESSORS.get(phase.upper())
    if not accessors:
        return {"status": "error", "message": f"Unknown phase: {phase}. Use OA, SA, LA, or PA."}

    model = open_model(Path(session['aird_path']), resources=session.get('resources') or None)
    findings: dict[str, list[dict]] = {}

    for label, getter in accessors.items():
        unnamed = [_object_info(o) for o in getter(model) if not getattr(o, 'name', '').strip()]
        if unnamed:
            findings[f"unnamed_{label}"] = unnamed

    if phase.upper() in ("SA", "LA", "PA"):
        fn_getter = accessors.get("functions")
        if fn_getter:
            unallocated = []
            for fn in fn_getter(model):
                try:
                    if not fn.allocating_components:
                        unallocated.append(_object_info(fn))
                except Exception:
                    pass
            if unallocated:
                findings["unallocated_functions"] = unallocated

    return {
        "phase": phase.upper(),
        "findings": findings,
        "total_issues": sum(len(v) for v in findings.values()),
    }
