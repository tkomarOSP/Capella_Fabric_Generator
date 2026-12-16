# Copyright 2024-2026 Open Sun Power, LLC
# SPDX-License-Identifier: Apache-2.0
"""State machines by patch (K-Cup compat_findings/OBS-0039).

capellambse creates a state machine, its regions, states and transitions from
a plain ``extend:``, and links source, destination, triggers and effects. Three
things it does not do, and Capella does:

* write the text of a guard or of an event's expression. The constraint's
  ``specification`` cannot be set through capellambse 0.8.1, so the
  OpaqueExpression is written here, as Capella writes it;
* list a region's states in ``involvedStates``;
* give every State and Mode an empty child region.

``complete`` does the last two after ``decl.apply``, and ``check`` refuses what
Capella would not draw. Both run before the one save, so a refusal leaves the
working copy byte-identical.
"""

import html

from lxml import etree

from capellambse.metamodel.information import datavalue

import element_extras as extras

#: Every class that sits in a region as a state.
STATES = frozenset({
    'State', 'Mode', 'FinalState', 'InitialPseudoState', 'TerminatePseudoState',
    'ForkPseudoState', 'JoinPseudoState', 'ChoicePseudoState',
    'DeepHistoryPseudoState', 'ShallowHistoryPseudoState',
    'EntryPointPseudoState', 'ExitPointPseudoState'})
#: The states that get a child region in Capella.
_COMPOSITE = frozenset({'State', 'Mode'})
EVENTS = frozenset({'TimeEvent', 'ChangeEvent'})
#: Every class a browse row for a state machine can be.
CLASSES = STATES | EVENTS | {'StateMachine', 'Region', 'StateTransition'}

_TRIGGERS = EVENTS | {'ExchangeItem', 'FunctionalExchange', 'ComponentExchange'}
_EFFECTS = frozenset({'SystemFunction', 'LogicalFunction', 'PhysicalFunction',
                      'OperationalActivity', 'FunctionalExchange', 'ComponentExchange',
                      'ExchangeItem'})
_OWNERS = frozenset({'Entity', 'SystemComponent', 'LogicalComponent', 'PhysicalComponent'})

LINKED_TEXT = 'capella:linkedText'


def class_of(obj) -> str:
    return type(obj).__name__


def target_of(transition):
    return getattr(transition, 'target' if hasattr(type(transition), 'target') else 'destination', None)


def effects_of(transition) -> list:
    return list(getattr(transition, 'effect' if hasattr(type(transition), 'effect') else 'effects'))


def machine_of(element):
    """The state machine an element (state, region, transition) belongs to."""
    node = element
    while node is not None:
        if class_of(node) == 'StateMachine':
            return node
        node = getattr(node, 'parent', None)
    return None


def spec_text(constraint) -> str | None:
    """The stored linked text of a constraint, or None if it has none."""
    for spec in constraint._element.iterfind('ownedSpecification'):
        bodies = [b.text or '' for b in spec.iterfind('bodies')]
        if bodies:
            return html.unescape(' '.join(bodies))
    return None


def write_spec(model, constraint, text: str) -> None:
    """Give a constraint `text`, replacing what it had, as Capella stores it:
    an OpaqueExpression whose one body is linked text (HTML, so escaped)."""
    for old in list(constraint._element.iterfind('ownedSpecification')):
        model._loader.idcache_remove(old)
        constraint._element.remove(old)
    expr = datavalue.OpaqueExpression(model, constraint._element, 'ownedSpecification',
                                      uuid=model._loader.generate_uuid(constraint._element))
    # capellambse pairs bodies with languages and refuses to set either alone,
    # so the two children are written directly, in Capella's order.
    etree.SubElement(expr._element, 'bodies').text = html.escape(text, quote=False)
    etree.SubElement(expr._element, 'languages').text = LINKED_TEXT


def snapshot(model) -> dict:
    """What exists before the patch, so `complete` and `check` touch only what it adds:
    {'regions': {region uuid: [state uuids]}, 'transitions': {uuid, ...}}."""
    return {'regions': {r.uuid: [s.uuid for s in r.states] for r in model.search('Region')},
            'transitions': {t.uuid for t in model.search('StateTransition')}}


def complete(model, before: dict) -> list:
    """Do what Capella does when it creates states, for what this patch added.
    Returns the states created by this patch."""
    regions = before['regions']
    new_states = []
    for region in model.search('Region'):
        states = [s.uuid for s in region.states]
        if states == regions.get(region.uuid, []):
            continue
        old = set(regions.get(region.uuid, []))
        new_states += [s for s in region.states if s.uuid not in old]
        listed = (region._element.get('involvedStates') or '').split()
        listed += [f'#{u}' for u in states if f'#{u}' not in listed]
        region._element.set('involvedStates', ' '.join(listed))
    for state in new_states:
        if class_of(state) in _COMPOSITE and not len(state.regions):
            state.regions.create(name='region')
    return new_states


def check(model, before: dict, new_states: list) -> None:
    """Refuse what this patch added that Capella would not draw."""
    new_regions = [r for r in model.search('Region') if r.uuid not in before['regions']]
    machines = {m.uuid: m for m in (machine_of(r) for r in new_regions) if m is not None}
    for m in machines.values():
        owner = getattr(m, 'parent', None)
        if class_of(owner) not in _OWNERS:
            raise ValueError(
                f"Not saved: the state machine {m.name!r} is on a {class_of(owner)}. "
                "Put it on a component (an entity at OA).")
        if not extras.in_main_model(model, owner):
            raise ValueError(f"Not saved: {owner.name!r} belongs to a dependency library.")
    for state in new_states:
        kind = class_of(state)
        if kind not in STATES:
            raise ValueError(f"Not saved: {kind} {state.name!r} cannot be a state.")
        machine = machine_of(state)
        kinds = {class_of(s) for r in _all_regions(machine) for s in r.states}
        if {'State', 'Mode'} <= kinds:
            raise ValueError(
                f"Not saved: the state machine {machine.name!r} would mix states and "
                "modes. Capella allows one or the other.")
    for t in model.search('StateTransition'):
        if t.uuid not in before['transitions']:
            check_transition(t)


def _all_regions(owner) -> list:
    out = []
    for region in getattr(owner, 'regions', []):
        out.append(region)
        for s in region.states:
            out += _all_regions(s)
    return out


def check_transition(t) -> None:
    name = t.name or '(unnamed)'
    src, dst = t.source, target_of(t)
    for label, end in (('source', src), ('destination', dst)):
        if end is None:
            raise ValueError(f"Not saved: the transition {name!r} has no {label}.")
        if class_of(end) not in STATES:
            raise ValueError(
                f"Not saved: the {label} of transition {name!r} is a {class_of(end)} "
                f"({getattr(end, 'name', '?')!r}). Give a state.")
    machine = machine_of(t)
    for label, end in (('source', src), ('destination', dst)):
        if machine_of(end) is None or machine_of(end).uuid != machine.uuid:
            raise ValueError(
                f"Not saved: the {label} of transition {name!r}, {end.name!r}, is in "
                "another state machine.")
    if class_of(dst) == 'InitialPseudoState':
        raise ValueError(f"Not saved: transition {name!r} goes into the initial state "
                         f"{dst.name!r}. Nothing enters an initial state.")
    if class_of(src) == 'InitialPseudoState' and len(src.outgoing_transitions) > 1:
        raise ValueError(f"Not saved: the initial state {src.name!r} would have "
                         f"{len(src.outgoing_transitions)} outgoing transitions. It takes one.")
    for trig in t.triggers:
        if class_of(trig) not in _TRIGGERS:
            raise ValueError(
                f"Not saved: transition {name!r} is triggered by a {class_of(trig)} "
                f"({getattr(trig, 'name', '?')!r}). A trigger is a time or change event, "
                "an exchange item, or an exchange.")
    for eff in effects_of(t):
        if class_of(eff) not in _EFFECTS:
            raise ValueError(
                f"Not saved: transition {name!r} has a {class_of(eff)} as an effect "
                f"({getattr(eff, 'name', '?')!r}). An effect is a function, an exchange "
                "or an exchange item.")


# ---- guard: and expression: entries -----------------------------------------

def take_text_entries(patch_data: list, uuid_type, promise_type) -> list[dict]:
    """Remove `guard:` and `expression:` entries and validate their shape. The
    target may be a promise from this patch, so it is resolved after apply."""
    taken: list[dict] = []
    remaining: list = []
    for position, item in enumerate(patch_data, start=1):
        key = next((k for k in ('guard', 'expression') if isinstance(item, dict) and k in item), None)
        if key is None:
            remaining.append(item)
            continue
        where = f"Patch entry #{position} ({key})"
        spec = item[key]
        target_key = 'transition' if key == 'guard' else 'event'
        if len(item) != 1 or not isinstance(spec, dict) or set(spec) != {target_key, 'text'}:
            raise ValueError(f"{where}: must stand alone and takes {target_key}: and text:.")
        ref = spec[target_key]
        if not isinstance(ref, (uuid_type, promise_type)):
            raise ValueError(f"{where}: {target_key} must be !uuid or !promise.")
        if not isinstance(spec['text'], str) or not spec['text'].strip():
            raise ValueError(f"{where}: text must be non-empty text. To remove a {key}, "
                             "do it in Capella.")
        taken.append({'key': key, 'where': where, 'ref': ref, 'text': spec['text'].strip(),
                      'promise': isinstance(ref, promise_type)})
    patch_data[:] = remaining
    return taken


def resolve_text_targets(model, entries: list[dict], promises, promise_cls) -> None:
    """Find each target and check its kind; still before anything is written."""
    for e in entries:
        try:
            obj = (promises.get(promise_cls(e['ref'].value)) if e['promise']
                   else model.by_uuid(e['ref'].value))
        except Exception:
            obj = None
        if obj is None:
            raise ValueError(f"{e['where']}: nothing matches {e['ref'].value!r}.")
        wanted = {'StateTransition'} if e['key'] == 'guard' else EVENTS
        if class_of(obj) not in wanted:
            raise ValueError(f"{e['where']}: {getattr(obj, 'name', '?')!r} is a {class_of(obj)}, "
                             f"not a {' or '.join(sorted(wanted))}.")
        if not extras.in_main_model(model, obj):
            raise ValueError(f"{e['where']}: {obj.name!r} belongs to a dependency library.")
        e['obj'] = obj


def apply_text(model, entries: list[dict]) -> list[dict]:
    """Write each guard or expression, and report it with its constraint's uuid."""
    done = []
    for e in entries:
        obj = e['obj']
        if e['key'] == 'guard':
            constraint = getattr(obj, 'guard', None)
            if constraint is None:
                constraint = obj.constraints.create(name='')
                obj.guard = constraint
        else:
            owned = list(obj.constraints)
            constraint = owned[0] if owned else obj.constraints.create(name='')
        write_spec(model, constraint, e['text'])
        done.append({'kind': e['key'], 'on': obj.uuid, 'constraint': constraint.uuid,
                     'text': e['text']})
    return done


def verify_text(model, done: list[dict]) -> None:
    """Read each written text back through the model, not through what we wrote."""
    for d in done:
        constraint = model.by_uuid(d['constraint'])
        if spec_text(constraint) != d['text']:
            raise ValueError(f"Not saved: the {d['kind']} on {d['on']} reads back as "
                             f"{spec_text(constraint)!r}, not {d['text']!r}. This is a tool defect.")
        if d['kind'] == 'guard':
            owner = model.by_uuid(d['on'])
            if getattr(owner.guard, 'uuid', None) != d['constraint']:
                raise ValueError(f"Not saved: the guard of {d['on']} did not link. "
                                 "This is a tool defect.")
