# Copyright 2024-2026 Open Sun Power, LLC
# SPDX-License-Identifier: Apache-2.0
"""Teamcenter ids and management properties of a Capella model element.

Teamcenter (Fabric_MCP_Issues/OBS-0024): the Siemens integration stores each
mapped element's ids in an ``smw:TcItemRevision`` extension on the element
itself, so reading them needs no index that could go stale. Diagrams are the
exception: their ids exist only in the project's ``smw:TcRflpGraph`` JSON.
The ids are refreshed only by an explicit save to Teamcenter.

Management: Capella's Progress Status and Review. Elements hold them as
``status`` and ``review``; diagrams hold them as annotations in the .aird.

The readers return None rather than raise. They decorate every row of every
browse, and bad data in one extension must not cost the caller the answer.
"""

import json
import urllib.parse
import weakref

_XSI_TYPE = '{http://www.w3.org/2001/XMLSchema-instance}type'
_STATUS_SOURCE = 'http://www.polarsys.org/capella/core/ProgressStatus'
_REVIEW_SOURCE = 'http://www.polarsys.org/capella/core/StatusReview'

#: Verified by hand against a real Active Workspace for a project and a requirement.
_AW_ROUTE = '#/com.siemens.splm.clientfx.tcui.xrt.showObject?uid='


# ---------------------------------------------------------------------------
# Teamcenter
# ---------------------------------------------------------------------------

def normalise_base(url: str) -> str:
    """The Active Workspace base URL, ending in '/', or '' for a blank input.

    Accepts a full link copied from the browser: everything from '?' or '#'
    on is dropped. The result becomes an href on a page a person opens, so
    anything other than plain http(s) is refused.
    """
    text = (url or '').strip()
    if not text:
        return ''
    problem = ('teamcenter_base_url must be the http(s) address of Active Workspace, '
               'for example https://teamcenter.example.com/')
    try:
        parts = urllib.parse.urlsplit(text)
        host = parts.hostname
        parts.port  # noqa: B018 -- raises ValueError when malformed
    except ValueError:
        raise ValueError(problem) from None
    if parts.scheme not in ('http', 'https') or not host:
        raise ValueError(problem)
    if '@' in parts.netloc:
        raise ValueError('teamcenter_base_url must not contain a user name or password.')
    if any(c.isspace() or c in '"\'<>`{}' or ord(c) in (92, 127)
           for c in parts.netloc + parts.path):
        raise ValueError(problem)
    return f'{parts.scheme}://{parts.netloc}{parts.path.rstrip("/")}/'


def url_template(base: str) -> str:
    """The link for any object, with a literal {tcuid} to fill in."""
    return f'{base}{_AW_ROUTE}{{tcuid}}'


def object_url(base: str, tcuid: str) -> str:
    # '$' occurs in real uids and is legal here, so it is left as it is. That
    # keeps this identical to what an agent gets by filling in url_template.
    return f'{base}{_AW_ROUTE}{urllib.parse.quote(tcuid, safe="$")}'


_DIAGRAM_IDS: 'weakref.WeakKeyDictionary' = weakref.WeakKeyDictionary()


def _diagram_ids(loader) -> dict:
    """DiagramId -> tcuid, parsed once per opened model."""
    if loader in _DIAGRAM_IDS:
        return _DIAGRAM_IDS[loader]
    found: dict = {}
    for tree in loader.trees.values():
        for ext in tree.root.iter('ownedExtensions'):
            if ext.get(_XSI_TYPE) != 'smw:TcRflpGraph':
                continue
            try:
                nodes = json.loads(ext.get('ancestor') or '{}').get('nodes') or []
                for node in nodes:
                    if (node.get('properties') or {}).get('type') == 'DDiagram':
                        tcuid = (node.get('plmPk') or {}).get('tcuid')
                        if tcuid:
                            found[node.get('umlID')] = tcuid
            except (ValueError, AttributeError, TypeError):
                continue
    _DIAGRAM_IDS[loader] = found
    return found


def _is_descriptor(element) -> bool:
    return element.get('repPath') is not None


def plm_ids(obj) -> dict | None:
    """The element's Teamcenter ids, or None when it has no mapping."""
    try:
        element = obj._element
        if _is_descriptor(element):
            # The graph keys a diagram by its representation, which is what
            # repPath points at. The descriptor's own uid is a different id.
            rep = element.get('repPath').rpartition('#')[2]
            tcuid = _diagram_ids(obj._model._loader).get(rep)
            return {'system': 'Teamcenter', 'tcuid': tcuid} if tcuid else None
        for ext in element.iterchildren('ownedExtensions'):
            if ext.get(_XSI_TYPE) == 'smw:TcItemRevision' and ext.get('tcuid'):
                ids = {'system': 'Teamcenter', 'tcuid': ext.get('tcuid')}
                for key, attr in (('stable_tc_id', 'stableTcId'),
                                  ('item_id', 'itemId'), ('rev', 'revisionId')):
                    if ext.get(attr):
                        ids[key] = ext.get(attr)
                return ids
    except Exception:  # noqa: BLE001 -- see the module docstring
        pass
    return None


# ---------------------------------------------------------------------------
# Management properties: reading
# ---------------------------------------------------------------------------

def _diagram_management(obj) -> dict:
    out = {}
    for note in obj._element.iterchildren('eAnnotations'):
        if note.get('source') == _STATUS_SOURCE:
            for ref in note.iterchildren('references'):
                literal = obj._model.by_uuid((ref.get('href') or '').rpartition('#')[2])
                out['progress_status'] = str(literal.name)
        elif note.get('source') == _REVIEW_SOURCE:
            for detail in note.iterchildren('details'):
                if (detail.get('value') or '').strip():
                    out['review'] = detail.get('value')
    return out


def status_name(obj) -> str | None:
    """The element's Progress Status by name, or None when unset."""
    literal = getattr(obj, 'status', None)
    return str(literal.name) if literal is not None else None


def management(obj) -> dict | None:
    """{progress_status, review}, only the ones that are set; None for neither."""
    out: dict = {}
    try:
        if _is_descriptor(obj._element):
            out = _diagram_management(obj)
        elif can_hold_status(obj):
            review = obj._element.get('review')
            if review and review.strip():
                out['review'] = review
            status = status_name(obj)
            if status:
                out = {'progress_status': status, **out}
    except Exception:  # noqa: BLE001 -- see the module docstring
        pass
    return out or None


# ---------------------------------------------------------------------------
# Management properties: setting
# ---------------------------------------------------------------------------

def _is_a(obj, class_name: str) -> bool:
    return any(c.__name__ == class_name for c in type(obj).__mro__)


def can_hold_status(obj) -> bool:
    """True for a Capella element. Requirements and diagrams are not."""
    return _is_a(obj, 'CapellaElement')


def worth_a_status(obj) -> bool:
    """Whether include_children should reach this element.

    Containment also holds ports, parts, property values and unnamed
    allocation links. Nobody reviews those one by one, and marking them would
    bury the elements people do review.
    """
    return (_is_a(obj, 'NamedElement') and can_hold_status(obj)
            and bool((getattr(obj, 'name', '') or '').strip())
            and not type(obj).__name__.endswith('Port')
            and not any(_is_a(obj, c) for c in (
                'Part', 'AbstractPropertyValue', 'PropertyValueGroup',
                'EnumerationPropertyType', 'EnumerationPropertyLiteral')))


def in_main_model(model, obj) -> bool:
    """False for an element that lives in a dependency library."""
    root = obj._element.getroottree().getroot()
    return any(tree.root is root for path, tree in model._loader.trees.items()
               if path.parts[0] == '\0')


def status_literals(model) -> dict:
    """Progress Status name -> literal object, as the main model defines them."""
    out = {}
    for path, tree in model._loader.trees.items():
        if path.parts[0] != '\0':
            continue
        for kind in tree.root.iter('ownedEnumerationPropertyTypes'):
            if kind.get('name') == 'ProgressStatus':
                for literal in kind.iterchildren('ownedLiterals'):
                    out.setdefault(literal.get('name'), model.by_uuid(literal.get('id')))
    return out


def set_status(obj, literal) -> None:
    """Set the status, or clear it with None, which capellambse refuses to do."""
    if literal is not None:
        obj.status = literal
        return
    obj._element.attrib.pop('status', None)
    for child in list(obj._element.iterchildren('status')):
        obj._element.remove(child)


def set_review(obj, text: str | None) -> None:
    if text:
        obj.review = text
    else:
        obj._element.attrib.pop('review', None)
