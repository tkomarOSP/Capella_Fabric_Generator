# Copyright 2024-2026 Open Sun Power, LLC
# SPDX-License-Identifier: Apache-2.0
"""Connecting existing ports, and deploying behaviors onto nodes (OBS-0002).

Functional exchanges, component exchanges and physical links all connect two
ports. capellambse barely checks what an exchange points at, and Capella opens
the result without complaint, so these rules are the only thing that stops a
patch from writing a connection that means nothing.

Ports are never created here. The engineer decides which ports an element has,
because they are the contract that replicas (REC/RPL) reuse.
"""

from collections import Counter

import element_extras as extras

_FUNCTIONS = ('SystemFunction', 'LogicalFunction', 'PhysicalFunction')
_COMPONENTS = ('SystemComponent', 'LogicalComponent', 'PhysicalComponent')
_COMPONENT_PKGS = tuple(f'{c}Pkg' for c in _COMPONENTS)

#: Port class -> what connects two of them.
CONNECTS = {
    'FunctionOutputPort': 'FunctionalExchange',
    'FunctionInputPort': 'FunctionalExchange',
    'ComponentPort': 'ComponentExchange',
    'PhysicalPort': 'PhysicalLink',
}
_OWNERS = {
    'FunctionalExchange': _FUNCTIONS,
    'ComponentExchange': _COMPONENTS + _COMPONENT_PKGS,
    'PhysicalLink': _COMPONENTS + _COMPONENT_PKGS,
}
#: The attributes that hold connections, in any patch entry.
ATTRIBUTES = frozenset({'exchanges', 'component_exchanges', 'physical_links'})


def class_of(obj) -> str:
    return type(obj).__name__


def _enum(obj, attr: str) -> str:
    return getattr(getattr(obj, attr, None), 'name', '') or ''


def attribute_for(connection: str, owner) -> str:
    """The attribute of `owner` that holds this class of connection."""
    if connection == 'PhysicalLink':
        return 'physical_links'
    if connection == 'ComponentExchange' and class_of(owner) in _COMPONENTS:
        return 'component_exchanges'
    return 'exchanges'


def direction(port) -> str:
    """IN, OUT, INOUT, or '' when the port has none."""
    fixed = {'FunctionOutputPort': 'OUT', 'FunctionInputPort': 'IN'}.get(class_of(port))
    found = fixed or _enum(port, 'orientation')
    return found if found in ('IN', 'OUT', 'INOUT') else ''


def counts(model) -> Counter:
    """How many connections each port has, by uuid. One pass over the model:
    asking capellambse port by port took minutes on a large one."""
    found: Counter = Counter()
    for tree in model._loader.trees.values():
        for e in tree.root.iter('ownedFunctionalExchanges', 'ownedComponentExchanges',
                                'ownedPhysicalLinks'):
            refs = [e.get(a) or '' for a in ('source', 'target', 'linkEnds')]
            refs += [c.get('href') or '' for c in e.iterchildren('source', 'target', 'linkEnds')]
            found.update(r.rpartition('#')[2] for ref in refs for r in ref.split() if '#' in r)
    return found


def ports_of(element) -> list:
    out = []
    for attr in ('outputs', 'inputs', 'ports', 'physical_ports'):
        out += list(getattr(element, attr, None) or [])
    return [p for p in out if class_of(p) in CONNECTS]


def _parts(component) -> list:
    return list(getattr(component, 'representing_parts', None) or [])


def ancestry(element) -> list:
    """The element and everything that contains it, nearest first.

    A component sits where its Part is, which is not always where the
    component itself is stored.
    """
    chain = []
    current = element
    while current is not None and getattr(current, 'uuid', None) and len(chain) < 50:
        if any(current.uuid == seen.uuid for seen in chain):
            break
        chain.append(current)
        parts = _parts(current) if class_of(current) in _COMPONENTS else []
        current = getattr(parts[0] if len(parts) == 1 else current, 'parent', None)
    return chain


def _label(port) -> str:
    return f"{getattr(port, 'name', '') or 'unnamed'!s} of {getattr(port.parent, 'name', '?')!r}"


def plan(model, source, target, name: str, owner=None) -> dict:
    """What to create between two ports: {class, owner, attribute, kind, ends}.

    `ends` can differ from the order given: Capella stores a delegation from
    the outer component to the inner one, even when the flow goes out. It
    accepts the other order but never draws it.

    Raises ValueError, naming the reason, for anything Capella would not draw.
    """
    where = f"exchange: '{name}'"
    for label, port in (('source', source), ('target', target)):
        if class_of(port) not in CONNECTS:
            ports = [f"{p.name} ({class_of(p)}{' ' + _enum(p, 'orientation') if class_of(p) == 'ComponentPort' else ''}) "
                     f"{p.uuid}" for p in ports_of(port)]
            raise ValueError(
                f"{where} {label} is a {class_of(port)} ({getattr(port, 'name', '?')!r}), not a "
                "port. At SA, LA and PA a connection runs between two ports. "
                + (f"Its ports: {'; '.join(ports[:20])}." if ports else
                   "It has no ports: create them in one patch, then connect them in the next."))
        if class_of(port.parent) not in _FUNCTIONS + _COMPONENTS:
            raise ValueError(
                f"{where} {label} belongs to a {class_of(port.parent)}. Only ports of SA, LA and "
                "PA functions and components can be connected here.")
        if not extras.in_main_model(model, port):
            raise ValueError(f"{where} {label} belongs to a dependency library. "
                             "Change it in that library's own repository.")
    connection = CONNECTS[class_of(source)]
    if connection != CONNECTS[class_of(target)]:
        raise ValueError(f"{where} connects a {class_of(source)} to a {class_of(target)}. "
                         "Both ends must be the same kind of port.")
    a, b = source.parent, target.parent
    if class_of(a) != class_of(b):
        raise ValueError(f"{where} connects a {class_of(a)} to a {class_of(b)}. "
                         "Both ends must be in the same layer.")
    if a.uuid == b.uuid:
        raise ValueError(f"{where} has both ends on {a.name!r}. Connect two different elements.")

    up_a, up_b = ancestry(a), ancestry(b)
    in_a, in_b = {x.uuid for x in up_a}, {x.uuid for x in up_b}
    nested = a.uuid in in_b or b.uuid in in_a
    kind = None
    ends = (source, target)
    if connection == 'FunctionalExchange':
        if class_of(source) != 'FunctionOutputPort' or class_of(target) != 'FunctionInputPort':
            raise ValueError(f"{where} must run from an output port to an input port. Got "
                             f"{class_of(source)} to {class_of(target)}.")
        if nested:
            raise ValueError(f"{where} connects {a.name!r} and {b.name!r}, but one contains the "
                             "other. Connect the contained functions instead.")
    else:
        for end in (a, b):
            if len(_parts(end)) > 1:
                raise ValueError(
                    f"{where}: {end.name!r} is used in {len(_parts(end))} places, so it is unclear "
                    "which one to connect. Draw this one in Capella.")
    if connection == 'PhysicalLink':
        for end in (a, b):
            require_node(end, where)
    elif connection == 'ComponentExchange':
        kinds = {_enum(source, 'kind'), _enum(target, 'kind')}
        if len(kinds) > 1:
            raise ValueError(f"{where} connects a FLOW port to a STANDARD port. "
                             "Both ends must be the same kind.")
        out, into = direction(source), direction(target)
        if nested:
            kind = 'DELEGATION'
            if out != into:
                raise ValueError(
                    f"{where} joins a component to one inside it, which is a delegation, so both "
                    f"ports must face the same way. {_label(source)} is {out or 'unset'}; "
                    f"{_label(target)} is {into or 'unset'}.")
            if b.uuid in in_a:
                ends = (target, source)
        else:
            kind = 'ASSEMBLY' if kinds == {'STANDARD'} else 'FLOW'
            if out == 'IN' or into == 'OUT':
                raise ValueError(f"{where} runs the wrong way: source {_label(source)} is "
                                 f"{out or 'unset'} and target {_label(target)} is {into or 'unset'}.")

    shared = [x for x in up_a if x.uuid in in_b]
    allowed = _OWNERS[connection]
    if owner is None:
        owner = shared[0] if shared else None
        if owner is None or class_of(owner) not in allowed:
            raise ValueError(
                f"{where}: nothing that contains both {a.name!r} and {b.name!r} can own a "
                f"{connection}. Their nearest shared container is "
                f"{f'a {class_of(owner)}' if owner is not None else 'missing'}.")
    elif owner.uuid not in {x.uuid for x in shared} or class_of(owner) not in allowed:
        raise ValueError(
            f"{where} cannot be owned by {getattr(owner, 'name', '?')!r} ({class_of(owner)}). The "
            f"owner of a {connection} must contain both ends. Leave owner: out to have it computed.")
    if not extras.in_main_model(model, owner):
        raise ValueError(f"{where} would be stored in a dependency library.")
    return {'class': connection, 'owner': owner, 'kind': kind, 'ends': ends,
            'attribute': attribute_for(connection, owner)}


def require_node(component, where: str) -> None:
    """At PA, only a node has physical ports. SA and LA have no such split."""
    if class_of(component) == 'PhysicalComponent' and _enum(component, 'nature') != 'NODE':
        raise ValueError(
            f"{where}: {component.name!r} is a {_enum(component, 'nature') or 'UNSET'} component. "
            "Physical ports and links belong on nodes (nature: NODE).")


# ---------------------------------------------------------------------------
# Deployment
# ---------------------------------------------------------------------------

def check_deployment(model, behavior, node, where: str) -> tuple:
    """The two Parts to link. Raises ValueError when they cannot be."""
    parts = []
    for label, obj, nature in (('behavior', behavior, 'BEHAVIOR'), ('node', node, 'NODE')):
        if class_of(obj) != 'PhysicalComponent' or _enum(obj, 'nature') != nature:
            raise ValueError(f"{where}: {label} must be a PA component with nature {nature}. "
                             f"{getattr(obj, 'name', '?')!r} is a {class_of(obj)} "
                             f"{_enum(obj, 'nature')}".rstrip() + '.')
        if not extras.in_main_model(model, obj):
            raise ValueError(f"{where}: {obj.name!r} belongs to a dependency library.")
        if len(_parts(obj)) != 1:
            raise ValueError(f"{where}: {obj.name!r} is used in {len(_parts(obj))} places, so it "
                             "is unclear which one to deploy. Do this one in Capella.")
        parts.append(_parts(obj)[0])
    for tree in model._loader.trees.values():
        for link in tree.root.iter('ownedDeploymentLinks'):
            if (link.get('deployedElement') or '').rpartition('#')[2] == parts[0].uuid:
                on = model.by_uuid(link.getparent().get('id'))
                raise ValueError(f"{where}: {behavior.name!r} is already deployed on {on.name!r}. "
                                 "Move it in Capella.")
    return tuple(parts)


def deploy(behavior_part, node_part) -> None:
    node_part.deployment_links.create(
        'PartDeploymentLink', deployed_element=behavior_part, location=node_part)
