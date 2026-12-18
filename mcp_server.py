# Copyright 2024-2026 Open Sun Power, LLC
# SPDX-License-Identifier: Apache-2.0
# mcp_server.py — Capella Fabric Generator MCP Server
#
# Exposes the same browse / resolve / generate workflow as the web app,
# but sources Capella models from GitHub repositories instead of ZIP uploads.
#
# Transport: streamable-http  (POST /mcp)
# Port:      8001  (web app runs on 8000)
#
# Usage:
#   python mcp_server.py
#
# Claude Desktop config (~/.claude/claude_desktop_config.json):
#   {
#     "mcpServers": {
#       "capella-fabric": {
#         "url": "https://mcp.innovatingwithcapella.com/mcp"
#       }
#     }
#   }

import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Make sure Capella_Tools is importable (mirrors capella_service.py bootstrap)
_CAPELLA_TOOLS = Path(os.environ.get('CAPELLA_TOOLS_PATH', r'C:\apps\.metadata\Capella_Tools'))
if str(_CAPELLA_TOOLS) not in sys.path:
    sys.path.insert(0, str(_CAPELLA_TOOLS))

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import Response
import capella_service as svc
import git_service as git_svc

# ---------------------------------------------------------------------------
# Optional Cartenza integration (cousin_back_log/note-0086)
#
# A well-behaved agent's safety layer refuses to pass a raw PAT as a tool-call
# argument -- correctly, and by design. That made clone_capella_repo
# uncallable by an agent even when its own registered scope granted access to
# the repo. knowledge-repo solved this once already with begin_connect: the
# agent hands the human a plain, non-secret URL, the human authorizes in a
# browser, and the agent redeems a code that never carries the secret itself.
#
# kp-auth is an OPTIONAL dependency and stays that way. Installed (Cartenza
# deployment): the credential-free path lights up. Absent (anyone running this
# server standalone): every tool below behaves exactly as it always has, with
# github_pat passed directly. Same binary, no fork.
# ---------------------------------------------------------------------------
try:
    from auth.connect import (  # type: ignore
        mint_connect_code,
        redeem_connect_code,
        consume_connect_code,
        resolve_oauth_credential,
        resolve_scoped_credential,
    )
    _AUTH_AVAILABLE = True
except ImportError:
    _AUTH_AVAILABLE = False

_CONNECT_BASE_URL = os.environ.get('KP_CONNECT_BASE_URL', '').rstrip('/')
# Tags codes minted here so they can't be redeemed by kp-knowledge-repo, which
# shares the same connect_codes table once co-deployed.
_CONNECT_AUDIENCE = 'capella'

def _not_configured_msg(server: str) -> str:
    """The plain refusal, naming whichever server produced it."""
    return (
        f"Credential-free connect isn't configured on {server} — pass"
        " github_pat directly instead."
    )


#: How this server identifies itself in error messages. Two capella-fabric
#: deployments exist -- the standalone droplet (mcp.innovatingwithcapella.com,
#: no auth DB) and the Cartenza co-deploy (capella.cartenza.ai) -- and they
#: answer a failed begin_connect with sentences that read almost identically.
#:
#: On 2026-11-15 that cost a support cycle: a genuine co-deploy fault was fixed,
#: and an hour later the same user hit the standalone, because a stale URL had
#: been copied out of an old system prompt during a reconnect. Same message,
#: different box, no way to tell from the text.
#:
#: Naming the host in the message makes a wrong-endpoint paste self-diagnosing:
#: the reader sees which server actually answered. Endpoints hand-typed into
#: system prompts go stale silently, which is the failure list_my_scopes exists
#: to remove (cousin_back_log/DEC-0003) and which happened anyway.
_SERVER_LABEL = os.environ.get('CAPELLA_SERVER_LABEL', '').strip()


def _server_phrase() -> str:
    """The host's name if the deployment gave one, else 'this server'.

    Substituted into the sentence rather than appended as a parenthetical, so
    the message reads as prose either way: "BROKEN on capella.cartenza.ai" or
    "BROKEN on this server". Unlabelled says nothing it cannot support -- a
    label guessed from hostname(1) would be worse than none, because the
    production droplet still answers to its original name and would announce
    itself as a dev box.
    """
    return _SERVER_LABEL or "this server"


#: Where a co-deploy keeps the kp tree. Overridable because the path is a
#: deployment choice, not a property of this code; the default is what
#: CARTENZA_DEPLOY.md specifies.
_KP_TREE_CANDIDATES = (
    os.environ.get('KP_TREE_PATH', ''),
    '/opt/knowledge_partner/kp',
)


def _kp_auth_on_disk() -> Path | None:
    """The kp tree holding the auth package, if it is on this machine.

    Looks for the package directory rather than trying an import: the import is
    what already failed, and the question here is *why*. Code present but
    unimportable means a sys.path problem and nothing else.
    """
    for base in _KP_TREE_CANDIDATES:
        if base and (Path(base) / 'auth' / '__init__.py').is_file():
            return Path(base)
    return None


def _no_auth_msg(with_host: bool = True) -> str:
    """Why the credential-free path is unavailable, and whose problem it is.

    The plain refusal alone is the right answer on the standalone Capella Fabric
    droplet, which has no Cartenza auth database and never will -- there, "pass
    github_pat" is genuinely the route.

    On a Cartenza co-deploy it is the wrong answer twice over. The advice is
    impossible for the client that needs this path most (an agent whose safety
    layer refuses to carry a raw PAT is exactly why begin_connect exists), and
    it points at the user when the fault is server-side. A real production user
    hit this: their agent reported the failure, reasonably declined to take a
    pasted token, and told them to go authorize the repo on the Cartenza site --
    which could not have helped, because the agent_id path is disabled by the
    same missing import. They would have authorized, retried, and failed
    identically.

    So distinguish the two by whether this server was *meant* to have the auth
    DB. KP_CONNECT_BASE_URL or CARTENZA_DB_PATH being set means someone
    configured a co-deploy, and kp-auth failing to import is then a deployment
    fault with a known cause: `pip install -e kp/auth` builds a valid but EMPTY
    wheel, so the code is reached only via PYTHONPATH (CARTENZA_DEPLOY.md, and
    cousin_back_log/note-0086).
    """
    # Strongest signal first: is the auth package sitting on this disk?
    #
    # Env vars alone are not enough, and the production failure is exactly why.
    # capella.cartenza.ai was an open item at the prod cutover, so the likely
    # cause there is that /etc/capella-mcp.env was never populated -- which
    # means KP_CONNECT_BASE_URL and CARTENZA_DB_PATH are unset too, and an
    # env-var test would call that box "standalone" and tell its operator
    # nothing is wrong. The unit deliberately uses `EnvironmentFile=-` so a
    # missing file is not a startup error, which is what lets this state exist
    # quietly.
    #
    # Finding kp/auth/__init__.py on disk while `import auth.connect` fails is
    # unambiguous: the code is here, it is just not on sys.path. That is the
    # empty-wheel/PYTHONPATH fault, and nothing else looks like it.
    # The boot report passes with_host=False: its first line already names the
    # host, and a journal entry that repeats itself gets skimmed. A tool error
    # always names it -- that reader has no other context.
    server = _server_phrase() if with_host else "this server"

    auth_tree = _kp_auth_on_disk()
    if auth_tree:
        return (
            f"Credential-free connect is BROKEN on {server}, and the"
            " cause is"
            f" visible on disk: kp-auth is installed at {auth_tree} but"
            " `import auth.connect` fails, so it is not on sys.path. begin_connect"
            " AND the agent_id reconnect path are both dead. This is a server-side"
            " fault, NOT a missing user authorization -- do not tell the user to"
            " authorize the repo on the Cartenza site, because the path that would"
            " use their authorization is the one that is disabled."
            f" Fix: set PYTHONPATH={auth_tree} in /etc/capella-mcp.env and restart"
            " capella-mcp. (`pip install -e kp/auth` reports success and installs an"
            " empty wheel, which is why this looks installed. See"
            " CARTENZA_DEPLOY.md, 'Optional fourth app'.)"
        )

    configured_for_cartenza = bool(
        _CONNECT_BASE_URL or os.environ.get('CARTENZA_DB_PATH')
    )
    if not configured_for_cartenza:
        return (
            _not_configured_msg(server)
            + " This is the expected answer on a standalone Capella Fabric server,"
              " which has no Cartenza auth database. If you cannot pass a"
              " credential at all, you need the Cartenza-hosted capella endpoint"
              " rather than this one — tell the user that, rather than asking them"
              " to authorize anything."
        )
    return (
        f"Credential-free connect is BROKEN on {server}, not"
        " unconfigured: it is set"
        " up as a Cartenza co-deploy (KP_CONNECT_BASE_URL and/or CARTENZA_DB_PATH are"
        " set) but kp-auth could not be imported, so begin_connect AND the agent_id"
        " reconnect path are both dead. This is a server-side fault."
        " Do NOT tell the user to authorize the repo on the Cartenza site — that"
        " cannot help, because the path that would use their authorization is the one"
        " that is disabled. Whoever runs the server: PYTHONPATH must include the kp"
        " directory, because `pip install -e kp/auth` installs an empty wheel"
        " (CARTENZA_DEPLOY.md, 'Optional fourth app')."
    )


def _startup_report() -> list[str]:
    """What this server can and cannot do, said out loud at boot.

    kp-auth is an OPTIONAL dependency, so its absence is caught by
    `except ImportError` and the server starts perfectly: no failure, no log
    line, no clue. On 2026-11-15 that silence meant a customer discovered the
    credential-free path was missing, hours before the operator did -- and the
    cause (an empty wheel from `pip install -e kp/auth`) had been diagnosed and
    written into CARTENZA_DEPLOY.md months earlier. The knowledge existed; the
    system had no way to act on it, because documentation does not fire.

    This fires. It runs once at boot, names the host, and states whether
    begin_connect is actually live -- so a deploy tells the operator, in a log
    they already read, instead of a user telling them later.

    It also catches a second silent misconfiguration the error messages hide:
    kp-auth importable but KP_CONNECT_BASE_URL unset. begin_connect then fails
    with a completely different message ("env var not set"), so a server can be
    half-configured and look fine until someone calls the tool.

    Returns lines rather than printing them, so a test can read them without
    capturing a stream or starting a server.
    """
    who = _SERVER_LABEL or "unnamed (set CAPELLA_SERVER_LABEL)"
    lines = [f"capella-fabric starting - server: {who}"]

    if not _AUTH_AVAILABLE:
        lines.append("  credential-free connect: DISABLED (kp-auth not importable)")
        lines.append("  " + _no_auth_msg(with_host=False))
    elif not _CONNECT_BASE_URL:
        lines.append("  credential-free connect: DISABLED (kp-auth imported OK, but"
                     " KP_CONNECT_BASE_URL is not set, so begin_connect cannot build"
                     " a connect URL). Set it in /etc/capella-mcp.env and restart.")
    else:
        lines.append(f"  credential-free connect: ENABLED via {_CONNECT_BASE_URL}")
    return lines


def _find_aird_in(directory: Path) -> Path | None:
    """Return the first .aird file found recursively under directory, or None."""
    hits = list(directory.rglob('*.aird'))
    return hits[0] if hits else None


def _resolve_object_type(phase: str, object_type: str) -> str | None:
    """Return the canonical object_type key for the given phase, or None if unrecognised.

    Matching is case-insensitive and tolerates underscores/hyphens in place of spaces,
    so "functional_chain", "Functional Chain", and "functional chain" all resolve to
    "Functional Chain".
    """
    valid = svc.get_phase_types().get(phase, [])
    needle = object_type.strip().lower().replace('_', ' ').replace('-', ' ')
    for t in valid:
        if t.lower() == needle:
            return t
    return None


mcp = FastMCP(
    "Capella Fabric Generator",
    host='127.0.0.1',
    port=8001,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "mcp.innovatingwithcapella.com",
            # Cartenza co-deploy (note-0086): the same binary served from the
            # Cartenza droplet, where kp-auth is installed and the
            # credential-free connect path is live. A hostname missing from
            # this list 421s every request -- it is not a config-file setting.
            "capella.cartenza.ai",
            "dev.capella.cartenza.ai",
            "127.0.0.1:*",
            "localhost:*",
            "[::1]:*",
        ],
    ),
    instructions=(
        "This server is for the Capella model itself (OA/SA/LA/PA layers, requirements, "
        "diagrams) — it is NOT for logging notes/observations/decisions about the work. "
        "For that, use knowledge_repo (add_log_entry/append_log_entry), a separate MCP server "
        "(cousin_back_log/note-0050 — a real ChatGPT session once reached for the wrong MCP "
        "server for a logging task and had to be manually redirected; check which server a task "
        "actually belongs to before guessing when several are connected). "
        "Use clone_capella_repo first to establish a session. "
        "If your own safety layer blocks credential-shaped tool-call arguments (a raw "
        "github_pat value), don't try to disguise or reformat them — use "
        "begin_connect(agent_id, repo_url, branch) instead: it returns a plain, non-secret URL "
        "for the human to open in a browser and authorize there, then call "
        "clone_capella_repo(connect_code=...) with no github_pat/repo_url/branch needed "
        "(cousin_back_log/NOTE-0062, note-0086). Requires a registered agent first, at "
        "/onboarding/agents on the Cartenza site. On that connect page, 'Connect via GitHub' "
        "is better than pasting a PAT: one GitHub authorization also covers the model's library "
        "repos, so add_dependency_repo then needs no credential at all. "
        "Two things about connect codes that save the human unnecessary browser trips: a code is "
        "consumed only when a clone actually SUCCEEDS, so if clone_capella_repo fails (bad branch, "
        "empty repo, no .aird) retry with the SAME code rather than asking for a new link — the "
        "error message says so explicitly. And a link has two clocks: 4 hours for the user to "
        "authorize it after begin_connect, then 1 hour for you to redeem it once they have. Only "
        "expiry in one of those windows, or a successful clone, means the user genuinely needs a "
        "new link -- if they say they authorized it, redeem rather than reissuing. "
        "Sessions are disposable and are swept about 4 hours after last use; a session_id that has "
        "gone quiet that long, or one that predates a server restart, is gone and needs a fresh "
        "clone. That is a new authorization event, so batch model work rather than re-cloning "
        "between every step. "
        "If the model depends on library repos, call add_dependency_repo for each before browsing. "
        "Call list_object_types() to discover valid phase/object_type combinations before browsing. "
        "The '* Package' types (Component, Function, Capability, Interface, Data, Requirement, "
        "and Entity/Activity at OA) list the model's own package tree for that phase -- use them "
        "to navigate structure, and to get the parent uuid apply_model_patch needs when adding an "
        "element into a specific package. Imported requirements live in a 'Requirement Package' "
        "(a CapellaModule), which may sit above all four layers and so shows under every phase. "
        "A requirement imported from a document often has an EMPTY name, with its title in "
        "long_name and its ID in prefix (REQ-000004/A) -- so a row shows the title and a "
        "prefix field, and name_query matches name, long_name and prefix alike. Search by "
        "the title or the ID; do not conclude a requirement is unnamed. Its text comes "
        "through as HTML-escaped rich text, so unescape and strip tags to read the shall "
        "statement. "
        "Actors are components (entities at OA) flagged is_actor: true -- capellambse has no "
        "separate actor class, so type alone looks identical. Browse object_type='Actor' to list "
        "only actors; 'Component' still includes them. Don't treat two similarly named components "
        "as duplicates without checking is_actor: an actor paired with a behavior component is a "
        "deliberate pattern. "
        "A physical component also carries nature: NODE or BEHAVIOR. A node and the behavior "
        "deployed on it often share a name but are separate objects, each with its own status "
        "and Teamcenter object, so check nature before choosing one. "
        "Then browse or resolve UUIDs, then generate_fabric to get the YAML content. "
        "When the human asks to SEE something rather than be told about it, use "
        "render_diagram_view. It takes a uuid or name and renders one self-contained "
        "HTML page: an existing diagram, or a view GENERATED around a model element, "
        "which works even when no authored diagram shows that element well. CHECK "
        "BEFORE RENDERING -- the response carries artifact_name, keyed by the element "
        "and the model commit; if an html artifact of that name is already in the "
        "human's workspace repo, the model has not changed and you should just link "
        "to it. Otherwise HAND OVER THE RETURNED url -- a signed link to the page, "
        "good for about four hours. Never relay the page body: it is 2KB-110KB, a "
        "44KB one could not be passed into another tool call, and the diagram ended "
        "up re-described in prose rather than shown (OBS-0023). To preserve a view "
        "beyond the session, write it as an html artifact and hand over THAT viewer "
        "link instead: on Cartenza, workspace-manager's write_workspace_artifact with "
        "source_url=the url (it fetches the page itself, so the bytes never cross the "
        "conversation), then generate_artifact_viewer_link for a link that does not "
        "expire. artifact_name is \"<package>/<name>\" -- split it on the slash, so the "
        "package is capella_views and the name is the rest; keeping that split "
        "consistent is what lets the check above find it again. "
        "If the human PASTES a diagram image, treat it as a selector rather than "
        "content: read the title off the image and render that diagram from the model. "
        "The rendered page carries full resolution, an element table with uuids and the "
        "model commit, none of which a screenshot has, and the pasted image itself "
        "cannot be preserved at all -- the artifact pipeline is text only. An element may offer several aspects (a "
        "context view, a realization view across layers) -- aspects_available lists "
        "them, so offer the choice instead of guessing. Some elements have none: a "
        "FunctionalExchange has no generated view, and the error says so. "
        "An existing diagram is drawn from the layout saved in the model, so it "
        "matches what someone laid out in Capella; a generated view is laid out "
        "fresh. The response says which, as layout=stored or layout=computed. "
        "generate_fabric also folds in PUBLISHED REQUIREMENTS automatically when the repo carries "
        "a <model>.traceability file beside the .aird -- written by Publication for Capella, "
        "typically linking model elements to Polarion work items. Those appear in the YAML as "
        "entries with type 'Traceability_Artifact Polarion Workitem Requirement', carrying an "
        "identifier (e.g. VS-1518), a url you can cite, and the model elements they link to; the "
        "response reports how many as traceability_artifacts. Only artifacts linked to elements "
        "in your selection are included, so this answers 'which requirements bear on what I am "
        "looking at' -- it is NOT a coverage list, and a count of 0 means either no traceability "
        "file or no linked requirements for this selection, not that the model lacks requirements. "
        "Requirement coverage questions belong to the publishing tool, which has the whole set. "
        "MANAGEMENT PROPERTIES: an object whose Progress Status or Review is set carries "
        "management: {progress_status, review}. Treat the status as that element's maturity, "
        "and say so when you rely on something marked DRAFT or REWORK_NECESSARY. No "
        "management field means neither is set. To set them in bulk, use a management: entry "
        "in apply_model_patch -- one entry covers hundreds of elements: "
        "- management: {progress_status: TO_BE_REVIEWED, select: {phase: PA, object_type: "
        "Component}}. select also takes name_query, nature (NODE or BEHAVIOR, at PA) and current_status "
        "(null finds elements with none); elements: [uuid, ...] names them directly; include_children: true also "
        "covers the named elements contained in each, but not ports, parts or property "
        "values; review: sets the review text; null clears either. Set only what the human "
        "asked for: REVIEWED_OK records a person's judgement, so never choose it yourself. "
        "Diagrams show theirs but are set in Capella; requirements have neither. "
        "TEAMCENTER: ids and links are off by default to keep responses small. Switch them on "
        "only when the human wants them. include_teamcenter=true adds plm: {system, tcuid, "
        "stable_tc_id, item_id, rev}. For links, ask the human ONCE for their Active Workspace "
        "address -- it is not in the model -- and pass it as teamcenter_base_url from then on. "
        "A link opens the revision recorded when the model was last saved to Teamcenter, and "
        "an object without plm has not been saved there. A requirement may be managed in "
        "Teamcenter (plm) or Polarion (a Traceability_Artifact); report each with its own "
        "system and do not prefer either. "
        "apply_model_patch uses py-capellambse's declarative format: target existing elements "
        "with !uuid <uuid>, use set: to update attributes and extend: to add children, and "
        "promise_id:/!promise for forward-references within the same patch. The server "
        "pre-processes patch YAML and auto-injects _type in three cases, so you may omit it "
        "entirely: function/activity children of extend: functions:/owned_functions:/"
        "activities:/owned_activities: get OperationalActivity (OA) / SystemFunction (SA) / "
        "LogicalFunction (LA) / PhysicalFunction (PA) based on the parent's phase; component "
        "children of extend: components: (SA -> SystemComponent, LA -> LogicalComponent) or "
        "extend: owned_components: (PA -> PhysicalComponent) get the matching type -- without "
        "_type, capellambse creates malformed Part objects instead. At the PA phase "
        "specifically, always use owned_components:, not components: -- PhysicalComponent."
        "components is a deprecated, non-model-coupled property on current capellambse and "
        "extending it raises 'not model-coupled'; owned_components is the real containment. "
        "(Older capellambse installs that predate this split don't have this quirk -- there "
        "components: is already the real containment and works as-is.) Property value children "
        "of extend: property_value_groups: get StringPropertyValue/FloatPropertyValue/"
        "IntegerPropertyValue/BooleanPropertyValue from the Python value's type, and "
        "PropertyValueGroup on the group itself; creating a group this way also automatically "
        "back-references it onto the parent's applied_property_value_groups in the same patch "
        "-- no separate follow-up patch is needed for Capella to treat the group as applied. "
        "Explicit _type values are always respected; auto-injection only fills in when absent. "
        "OA INTERACTIONS between operational activities CAN be created, with the exchange: "
        "entry form, instead of the human wiring each one by hand. Give "
        "name, source and target (both operational activities) and the server works out the "
        "owning activity itself: Capella files an interaction under the LOWEST COMMON ANCESTOR "
        "of its endpoints, not under either endpoint, so you do not need to know the activity "
        "tree. It also reads source/target/owner back after creating and refuses without "
        "saving anything if any of them is not what was asked for. Example:\n"
        "- exchange:\n"
        "    name: Charger State\n"
        "    description: The charger's current state, each second\n"
        "    source: !uuid <activity-uuid>\n"
        "    target: !uuid <activity-uuid>\n"
        "Optional: owner: !uuid <activity> to file it higher than the computed ancestor, and "
        "promise_id: to reference it later in the same patch. description is an HTML field; "
        "plain text is escaped for you. Endpoints must be !uuid -- an untagged value is "
        "refused rather than written as an unvalidated reference, and an end created in the "
        "SAME patch (!promise) is not supported: create first, connect in the next patch. "
        "AT SA, LA AND PA a connection joins two PORTS. Work in three patches, each using the "
        "uuids the last one returned under 'created' (one for every promise_id you give): "
        "(1) the functions or components; (2) their ports -- extend: outputs:/inputs: on a "
        "function, ports: with orientation: IN, OUT or INOUT on a component, physical_ports: on "
        "a node; (3) exchange: entries between ports, in the same form as above. The ports "
        "decide what is created: a functional exchange, a component exchange or a physical "
        "link. Between a component and one inside it the result is a delegation, and both ports "
        "face the same way. Ports are the interface that replicas reuse, so tell the human which "
        "ports you plan before creating them, and reuse an existing port where the source shows "
        "one interface; one port can carry several connections. browse_model lists 'Function "
        "Port', 'Component Port' and 'Physical Port', and a name search also matches the port's "
        "owner. To put a PA behavior on a node, add "
        "- deploy: {behavior: !uuid <uuid>, node: !uuid <uuid>}. "
        "STATE MACHINES can be built by patch: on a component (an entity at OA), extend: "
        "state_machines: [{name, regions: [{name, states: [...], transitions: [...]}]}]. A state is "
        "{name} (a State), or {_type: Mode|InitialPseudoState|FinalState|..., name}; a transition is "
        "{name, source, destination, triggers: [...], effects: [...]} with !promise or !uuid ends. "
        "Triggers are time or change events (created under the layer's data package with extend: "
        "state_events: [{_type: TimeEvent, kind: AT|AFTER, name}] or ChangeEvent), exchange items or "
        "exchanges; effects are functions, exchanges or exchange items. Write a guard or an event's "
        "expression with - guard: {transition: !promise|!uuid, text: ...} and - expression: {event: "
        "..., text: ...}; a second guard: replaces the text, including on an empty guard the engineer "
        "made in Capella. The server adds what Capella adds (each region's state list, each state's "
        "empty sub-region) and refuses a transition into an initial state, a second one out of it, "
        "ends in another machine, and States mixed with Modes. Propose the states and transitions "
        "to the human before writing them. browse_model lists 'State Machine', 'State', "
        "'Transition' (with from/to) and 'State Event'; the fabric of a machine lists every "
        "transition with source, destination, triggers, guard text and effects. Quote On, Off, Yes "
        "and No wherever they appear as a name or promise_id (name: \"Off\"): YAML reads them "
        "unquoted as booleans, and the patch is refused. Lay out the MSM diagram in Capella. "
        "OA entity CommunicationMeans are still drawn in Capella, and so are diagrams. Renaming "
        "existing exchanges and links via set: name: works throughout. "
        "Data-modeling elements -- Data Package, Class, Association, Exchange Item, Exchange "
        "Item Element, Data Type -- are browsable via browse_model/search_model_objects under "
        "any phase (searched model-wide, since they live under a DataPkg, not one architecture "
        "layer). Data Type covers primitive types (Integer, Boolean, Float, String, etc, "
        "usually in a Predefined Types DataPkg) -- resolve one this way and reference its uuid "
        "in a Class property's type:, which already works fine once you have the uuid. "
        "Diagram browsing IS scoped to the phase you pass. A diagram's phase is determined from "
        "the layer containing the element it targets -- NOT from its 'viewpoint' field, which is "
        "the Sirius viewpoint and groups diagram KINDS rather than Arcadia layers: every "
        "functional-chain, sequence, state-machine and class diagram reports viewpoint 'Common' "
        "whichever layer it was drawn in (26 of 88 diagrams on a real model, spanning SA, LA and "
        "PA together). So do not read 'viewpoint' as a layer -- read the 'layer' field, which "
        "each diagram result carries and which reports the real one (OA/SA/LA/PA/EPBS). "
        "The only diagrams shown under every phase are those belonging to none: EPBS diagrams, "
        "and any whose target cannot be resolved. Those appear everywhere rather than being "
        "hidden from all four, so no diagram is ever unreachable. "
        "Naming/describing any of these, or a FunctionalExchange, works via plain set: name:/"
        "set: description:, no special handling needed. Creating a Class (extend: classes: "
        "under a DataPkg), a Property on it (extend: owned_properties: -- despite being a "
        "Filter, this works correctly, no owned_features: workaround needed), an Association "
        "connecting two classes (extend: associations: with nested extend: members: Property "
        "ends, each type: !uuid/!promise a class), and allocating an ExchangeItem onto a "
        "FunctionalExchange (extend: exchanged_items: [!promise ...] -- a reference, not "
        "nested creation) all work with no _type injection needed. New Property/"
        "ExchangeItemElement children (properties:/owned_properties:/owned_features:/"
        "elements:) get min card: 1 / max card: 1 stamped automatically, matching what "
        "Capella Studio itself defaults to -- decl.py has no way to create a fresh "
        "min_card/max_card into an empty Single container from patch YAML, so this happens "
        "via a direct Python NewObject('LiteralNumericValue', value='1') assignment after "
        "decl.apply() creates the real object, not through the YAML engine. An explicit "
        "*custom* cardinality (e.g. min_card: 0) still isn't supported via patch YAML -- "
        "set a non-default Min/Max Card in the Capella desktop editor. "
        "Call verify_model after patching to scan for quality issues, then "
        "push_model_changes to sync to GitHub. "
        "When someone else is working on the same model and pushes a change, call "
        "pull_model_changes to pick it up in this session -- no new authorization, unlike a "
        "re-clone. It only fast-forwards: if both sides have new commits it changes nothing and "
        "reports the divergence; discard_local_changes=True takes the remote's version and lists "
        "what was dropped so it can be reapplied. Re-browse after pulling, since UUIDs may change. "
        "Call cleanup_session when done to release disk space. "
        "© Open Sun Power, LLC — Apache 2.0."
    ),
)


# ---------------------------------------------------------------------------
# Tool 1 — Clone repo and create session
# ---------------------------------------------------------------------------

@mcp.tool()
def begin_connect(agent_id: str, repo_url: str, branch: str = "main") -> dict:
    """Start a credential-free connect — the alternative to passing github_pat.

    For clients whose safety layer blocks credential-shaped tool-call arguments.
    Never pass a PAT or api_key to this tool, or any tool — that's the whole
    point. Checks the request against the given agent's *registered* scope
    (register one at /onboarding/agents) before issuing anything; an
    out-of-scope repo/branch is rejected here, not silently allowed.

    Returns a one-time link. Show it to the human as a plain URL — it's not a
    secret, safe to print verbatim. They open it in a browser (out of your own
    tool-call channel entirely) and authorize there. Once they've done that,
    call clone_capella_repo(connect_code=<code>) — no github_pat, repo_url or
    branch needed, they're resolved from the code.

    Prefer "Connect via GitHub" on that page over pasting a PAT: a GitHub
    authorization covers the model repo AND its library repos, so
    add_dependency_repo then needs no further credential. A pasted PAT is a
    single-use snapshot and each dependency would need its own connect code.

    Args:
        agent_id: A registered agent's id (from /onboarding/agents).
        repo_url: HTTPS URL of the Capella model repo to connect.
        branch: Branch to connect (default: main).
    """
    if not _AUTH_AVAILABLE:
        return {"error": _no_auth_msg()}
    if not _CONNECT_BASE_URL:
        return {"error": "KP_CONNECT_BASE_URL env var not set"}

    minted = mint_connect_code(
        agent_id=agent_id, remote_url=repo_url, branch=branch,
        audience=_CONNECT_AUDIENCE,
    )
    if "error" in minted:
        return minted

    return {
        "connect_url": f"{_CONNECT_BASE_URL}/connect?code={minted['code']}",
        "expires_in_minutes": minted["expires_in_minutes"],
        "message": "Show this URL to the user — it's not a secret. They open it in a browser to "
                   "authorize; you never see their credential. Once they've done that, call "
                   "clone_capella_repo(connect_code=...).",
    }


@mcp.tool()
def clone_capella_repo(
    repo_url: str = "",
    github_pat: str = "",
    branch: str = "",
    include_realized: bool = False,
    include_realizing: bool = False,
    connect_code: str = "",
    agent_id: str = "",
) -> dict:
    """Clone a GitHub repository containing a Capella model.

    Returns a session_id used by all subsequent tools.
    If the model depends on library repos, call add_dependency_repo next.

    Two ways to authenticate — use whichever fits your client:
    - **`github_pat` directly** — fine for clients that can safely pass a PAT
      as a tool-call argument (e.g. Claude Code, with the PAT sourced from an
      environment variable, never authored by the model).
    - **`connect_code`** (from `begin_connect`) — for clients whose safety
      layer blocks credential-shaped tool-call arguments. No `github_pat`/
      `repo_url`/`branch` needed in that case; they're resolved server-side
      from the code, which a human already authorized in a browser. The model
      never sees the actual credential.
    - **`repo_url` + `agent_id`, no credential at all** — for a repo this agent
      is scoped to that its owner has already connected with "Connect with
      GitHub". Reuses that standing authorization, so resuming after a lost
      session costs the user nothing. Falls back to the message above if there
      is no stored authorization to reuse.

    Args:
        repo_url: HTTPS URL of the GitHub repository
                  (e.g. https://github.com/owner/repo or https://github.com/owner/repo.git).
                  Omit when using connect_code.
        github_pat: GitHub personal access token with repo read access.
                    Omit when using connect_code.
        branch: Git branch to clone (default: repo's default branch).
                Omit when using connect_code — the branch is whatever
                begin_connect scoped this code to.
        include_realized: Include realized references in the generated fabric
        include_realizing: Include realizing references in the generated fabric
        connect_code: A code from begin_connect, in place of repo_url/github_pat/branch.
        agent_id: This agent's registered id. With repo_url and no credential,
                  reconnects using the authorization its owner already gave.
    """
    oauth_connection_id = None
    # The agent scope's permission, on the two scoped paths. The credential
    # they hand over is the owner's own GitHub token, which can always write,
    # so this is the only thing that keeps a read scope read-only
    # (cousin_back_log/note-0161). None on the direct-PAT path.
    scope_permission = None
    if connect_code:
        if not _AUTH_AVAILABLE:
            return {"error": _no_auth_msg()}
        resolved = redeem_connect_code(connect_code, audience=_CONNECT_AUDIENCE)
        if "error" in resolved:
            return resolved
        repo_url = resolved["remote_url"]
        github_pat = resolved["pat"]
        branch = resolved["branch"] or ""
        # An id, not a secret -- lets add_dependency_repo re-resolve the same
        # live GitHub authorization for library repos without a second human
        # round trip (note-0086). None on the PAT path, which is single-use.
        oauth_connection_id = resolved["oauth_connection_id"]
        scope_permission = resolved.get("permission")
    elif repo_url and not github_pat and agent_id and _AUTH_AVAILABLE:
        # The standing authorization path. A lost session used to cost a fresh
        # browser trip even though the user's GitHub authorization was still
        # valid in the database -- the whole re-authorization tax OBS-0003
        # measured (cousin_back_log/note-0104). The agent's registered scope is
        # the gate; the error explains what the user needs to do when there's
        # nothing to reuse.
        scoped = resolve_scoped_credential(agent_id, repo_url, branch)
        if "error" in scoped:
            return scoped
        repo_url = scoped["remote_url"]
        github_pat = scoped["pat"]
        branch = scoped["branch"] or ""
        oauth_connection_id = scoped["oauth_connection_id"]
        scope_permission = scoped.get("permission")
    elif repo_url and agent_id and not github_pat and not _AUTH_AVAILABLE:
        # The agent did everything right -- repo_url plus its registered
        # agent_id, the documented credential-free reconnect -- and the branch
        # above was skipped only because kp-auth is missing. Falling through to
        # the generic message below listed `(repo_url and agent_id)` as an
        # option the agent had *just* used, which reads as "your authorization
        # isn't stored" and sends the user to the Cartenza site to fix something
        # that isn't broken. Name the real fault instead.
        return {"error": _no_auth_msg()}
    elif not repo_url or not github_pat:
        return {"error": "Provide either (repo_url and github_pat), connect_code, "
                         "or (repo_url and agent_id) for a repo already connected with GitHub."}

    # Both failure paths below run BEFORE consume_connect_code, so the code is
    # still live. Say so explicitly: the invariant was previously documented
    # only in source comments, so a real user rediscovered it by trial and
    # (reasonably) declined to rely on it, paying for extra browser round trips
    # instead (After_Treatment_System_Notebook/Fabric_MCP_Issues OBS-0003).
    retry_hint = (" Your connect_code was NOT consumed — fix the cause and call "
                  "clone_capella_repo again with the same code. Only ask the user "
                  "for a new link if it has genuinely lapsed (4 hours to authorize, "
                  "then 1 hour to redeem).") if connect_code else ""

    session_id = svc.create_session()
    try:
        git_svc.clone_repo(repo_url, github_pat, session_id, branch=branch)
    except Exception as exc:
        svc.cleanup_session(session_id)
        return {"error": f"{exc}{retry_hint}"}

    aird_path = svc.find_aird_file(session_id)
    if aird_path is None:
        svc.cleanup_session(session_id)
        return {"error": "No .aird file found in the repository." + retry_hint}

    archive_name = repo_url.rstrip('/').split('/')[-1].removesuffix('.git')
    svc.save_session(session_id, {
        'session_id':        session_id,
        'archive_name':      archive_name,
        'aird_path':         str(aird_path),
        'resolved_uuids':    [],
        'include_realized':  include_realized,
        'include_realizing': include_realizing,
        'yaml_path':         None,
        'resources':         {},
        'oauth_connection_id': oauth_connection_id,
        'scope_permission':  scope_permission,
    })

    if connect_code:
        # Burn the code only now that the clone actually succeeded -- a
        # transient git failure must not spend the one use the human granted.
        consume_connect_code(connect_code)

    return {
        "session_id": session_id,
        "aird_file":  aird_path.name,
        "message":    f"Cloned '{archive_name}'. Use session_id for subsequent calls.",
        # Which commit this session holds. A session never refreshes its clone
        # on its own, so this is the answer to "is what I'm reading current?" --
        # and pull_model_changes moves it. Reported here because the same
        # question, asked of a knowledge repo, cost a live investigation into a
        # caching layer that doesn't exist (Fabric_MCP_Issues/OBS-0012).
        **_head_summary(session_id),
    }


# ---------------------------------------------------------------------------
# Tool 2 — Browse model objects by phase + type
# ---------------------------------------------------------------------------

@mcp.tool()
def browse_model(
    session_id: str, phase: str, object_type: str,
    include_teamcenter: bool = False, teamcenter_base_url: str = "",
) -> list[dict]:
    """List all objects of a given type within a Capella model phase.

    Call list_object_types() first to see valid phase/object_type combinations.
    object_type matching is case-insensitive (e.g. "functional chain" works).

    Args:
        session_id:  Session ID returned by clone_capella_repo
        phase:       One of OA, SA, LA, PA
        object_type: Object type within that phase — call list_object_types() for valid values
        include_teamcenter:  add each object's Teamcenter ids as `plm`
        teamcenter_base_url: the user's Active Workspace address; adds links, implies the ids
    """
    canonical = _resolve_object_type(phase, object_type)
    if canonical is None:
        valid = svc.get_phase_types().get(phase, [])
        return [{"error": f"Unknown object_type '{object_type}' for phase {phase}. Valid types: {valid}"}]
    try:
        session = svc.load_session(session_id)
        model   = svc.open_model(Path(session['aird_path']), resources=session.get('resources') or None)
        return svc.search_by_name(model, phase, canonical, '',
                                  include_teamcenter, teamcenter_base_url)
    except Exception as exc:
        return [{"error": str(exc)}]


# ---------------------------------------------------------------------------
# Tool 3 — Search model objects by name
# ---------------------------------------------------------------------------

@mcp.tool()
def search_model_objects(
    session_id:  str,
    phase:       str,
    object_type: str,
    name_query:  str,
    include_teamcenter: bool = False,
    teamcenter_base_url: str = "",
) -> list[dict]:
    """Search model objects by name (case-insensitive substring match).

    Call list_object_types() first to see valid phase/object_type combinations.
    object_type matching is case-insensitive (e.g. "functional chain" works).

    Args:
        session_id:  Session ID returned by clone_capella_repo
        phase:       One of OA, SA, LA, PA
        object_type: Object type within that phase — call list_object_types() for valid values
        name_query:  Substring to match against object names
        include_teamcenter:  add each object's Teamcenter ids as `plm`
        teamcenter_base_url: the user's Active Workspace address; adds links, implies the ids
    """
    canonical = _resolve_object_type(phase, object_type)
    if canonical is None:
        valid = svc.get_phase_types().get(phase, [])
        return [{"error": f"Unknown object_type '{object_type}' for phase {phase}. Valid types: {valid}"}]
    try:
        session = svc.load_session(session_id)
        model   = svc.open_model(Path(session['aird_path']), resources=session.get('resources') or None)
        return svc.search_by_name(model, phase, canonical, name_query,
                                  include_teamcenter, teamcenter_base_url)
    except Exception as exc:
        return [{"error": str(exc)}]


# ---------------------------------------------------------------------------
# Tool 4 — Resolve UUIDs and save to session
# ---------------------------------------------------------------------------

@mcp.tool()
def resolve_model_uuids(
    session_id: str, uuids: list[str],
    include_teamcenter: bool = False, teamcenter_base_url: str = "",
) -> dict:
    """Resolve UUIDs to model objects and save them to the session for fabric generation.

    Args:
        session_id: Session ID returned by clone_capella_repo
        uuids:      List of Capella object UUIDs to resolve
        include_teamcenter:  add each object's Teamcenter ids as `plm`
        teamcenter_base_url: the user's Active Workspace address; adds links, implies the ids
    """
    try:
        session              = svc.load_session(session_id)
        model                = svc.open_model(Path(session['aird_path']), resources=session.get('resources') or None)
        resolved, not_found  = svc.resolve_uuids(
            model, uuids, include_teamcenter, teamcenter_base_url)
        session['resolved_uuids'] = [r['uuid'] for r in resolved]
        svc.save_session(session_id, session)
        return {"resolved": resolved, "not_found": not_found}
    except Exception as exc:
        return {"error": str(exc)}


# ---------------------------------------------------------------------------
# Tool 5 — Generate YAML fabric
# ---------------------------------------------------------------------------

@mcp.tool()
def generate_fabric(
    session_id: str,
    include_teamcenter: bool = False, teamcenter_base_url: str = "",
) -> dict:
    """Generate a YAML fabric for the resolved UUIDs in the session.

    Call resolve_model_uuids (or browse_model) first to populate the UUID list.

    Teamcenter ids are left out by default because they make a large fabric
    noticeably bigger. The response's `teamcenter` counts how many objects have
    them. With a base URL, the fabric carries one `teamcenter_url_template`;
    put an object's tcuid in it to get its link.

    Args:
        session_id: Session ID returned by clone_capella_repo
        include_teamcenter:  add each object's Teamcenter ids as `plm`
        teamcenter_base_url: the user's Active Workspace address; adds links, implies the ids
    """
    try:
        session = svc.load_session(session_id)
        yaml_path, obj_count, artifact_count = svc.generate_fabric(
            session, include_teamcenter, teamcenter_base_url)
        content = yaml_path.read_text(encoding='utf-8')
        return {
            "yaml_content":  content,
            "object_count":  obj_count,
            # Published artifacts folded in from a .traceability file beside the
            # .aird, when the repo carries one. Reported separately because they
            # are not model objects, and because an agent cannot otherwise tell
            # whether a fabric with none means "no traceability file" or "no
            # requirements linked to this selection" (cousin_back_log/note-0135).
            "traceability_artifacts": artifact_count,
            "teamcenter":    session["teamcenter"],
            "filename":      yaml_path.name,
        }
    except Exception as exc:
        return {"error": str(exc)}



# ---------------------------------------------------------------------------
# Serving a rendered view — a URL to hand over, not bytes to relay
# ---------------------------------------------------------------------------
#
# The whole reason this exists: a 44KB page came back inline from
# include_html=true, the agent could not pass it into another tool call, and
# fell back to re-describing the diagram in prose -- the exact behaviour the
# feature was built to replace (Fabric_MCP_Issues/OBS-0023). A link costs a
# hundred bytes of context and lands the page where it belongs.
#
# This route is NOT authenticated -- custom_route cannot be -- so the URL
# carries a capability token instead (svc.view_token). Everything it can reach
# is a view_*.html inside one session directory.

# CSP for a page that embeds its SVG as a data-URI <img> and styles inline, and
# needs nothing else at all. Model text that escaped our escaping still could
# not phone home from inside this.
_VIEW_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'"


@mcp.custom_route('/view/{session_id}/{filename}', methods=['GET'])
async def serve_view(request) -> Response:
    """Serve one rendered view to a browser, on proof of a signed URL.

    Every failure is the same bare 404: a distinct "bad token" and "no such
    file" would tell someone probing which half they had got right.
    """
    session_id = request.path_params['session_id']
    filename = request.path_params['filename']
    if not svc.verify_view_token(session_id, filename,
                                 request.query_params.get('exp', ''),
                                 request.query_params.get('t', '')):
        return Response('Not found', status_code=404, media_type='text/plain')
    target = svc.servable_view_path(session_id, filename)
    if target is None:
        return Response('Not found', status_code=404, media_type='text/plain')
    return Response(
        target.read_bytes(),
        media_type='text/html; charset=utf-8',
        headers={
            'Content-Security-Policy': _VIEW_CSP,
            'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer',
            'Cache-Control': 'private, max-age=300',
        },
    )


def _public_base_url() -> str:
    """Where a browser reaches this server, from the request that is in flight.

    CAPELLA_PUBLIC_BASE_URL wins when set, for a deployment fronted by
    something that rewrites differently. Otherwise it is read off the request:
    nginx forwards both Host and X-Forwarded-Proto for /mcp and /view alike.

    Trusting the Host header is safe HERE specifically: FastMCP's DNS-rebinding
    protection rejects a host that is not in allowed_hosts above, with a 421,
    before this code runs at all. A forged Host never reaches a tool.
    """
    configured = os.environ.get('CAPELLA_PUBLIC_BASE_URL', '').strip().rstrip('/')
    if configured:
        return configured
    try:
        request = mcp.get_context().request_context.request
        host = request.headers.get('host', '')
        if not host:
            return ''
        # Chained proxies append rather than replace, so this can be a list.
        fwd = request.headers.get('x-forwarded-proto', '').split(',')[0].strip()
        scheme = fwd or request.url.scheme
        return f'{scheme}://{host}'
    except Exception:
        return ''


def _view_url(session_id: str, path: str) -> tuple[str, int] | tuple[None, None]:
    """An absolute, signed, expiring URL for a page already on disk."""
    base = _public_base_url()
    if not base:
        return None, None
    filename = Path(path).name
    exp = int(time.time()) + svc.VIEW_TTL_SECONDS
    token = svc.view_token(session_id, filename, exp)
    return f'{base}/view/{session_id}/{filename}?exp={exp}&t={token}', exp


# ---------------------------------------------------------------------------
# Tool — Render a view of the model for the human to LOOK at
# ---------------------------------------------------------------------------

@mcp.tool()
def render_diagram_view(
    session_id:   str,
    target:       str,
    aspect:       str = "",
    include_html: bool = False,
    include_teamcenter: bool = False,
    teamcenter_base_url: str = "",
) -> dict:
    """Render one view of the model as a self-contained HTML page to hand over.

    Use when the human asks to SEE something rather than be told about it.

    `target` is a uuid or a name. It resolves to an existing diagram, or to a
    model element whose view is GENERATED around it -- so this works even when
    no authored diagram shows that element well, which is the usual case for a
    single component someone is asking about.

    A PASTED DIAGRAM IMAGE IS A SELECTOR, NOT CONTENT. When the human pastes a
    screenshot of a diagram, read its title off the image and resolve that as
    `target` rather than describing the picture back to them. The rendered page
    is strictly better than the paste for every later purpose: full resolution,
    an element table with uuids, and the model commit it was drawn from, which
    a screenshot can never carry. Nothing can preserve the pasted image itself
    -- the artifact pipeline is text only -- so re-rendering is also the only
    route to keeping it.

    HAND OVER `url`. The response carries a ready-made link to the rendered
    page, signed and good for about four hours. Give it to the human as a
    markdown link and stop -- that is the whole delivery. The page itself is
    2KB-110KB and must never travel through the conversation: a 44KB page was
    relayed once, could not be passed into another tool call, and the view ended
    up being re-described in prose instead of shown
    (Fabric_MCP_Issues/OBS-0023).

    CHECK BEFORE YOU RENDER. The response also carries `artifact_name`, keyed by
    the element and the model's commit. If an html artifact of that name already
    exists in the human's workspace repo, the view has been made before and the
    model has not changed since: just generate a viewer link for it and stop.
    Rendering again costs time and tokens and produces an identical page.

    To PRESERVE a view beyond the session, write it as an html artifact and
    hand over that viewer link instead -- the `url` here dies with the session,
    by design, because it is a conversational handoff. On Cartenza that is
    workspace-manager: `write_workspace_artifact(source_url=url, ...)`, which
    fetches the page itself so it never crosses the conversation, then
    `generate_artifact_viewer_link` for a link that does not expire.
    `artifact_name` is "<package>/<name>" -- split it on the slash, so the
    package is `capella_views` and the name is the rest. Keeping that split
    consistent is what lets the CHECK below find it again next time.

    include_html=true returns the body, for the rare case where you must have
    the bytes in hand. Check `bytes` first: anything above a few KB cannot be
    relayed, and asking for it wastes the human's context for nothing.

    Running this server standalone, with no Cartenza workspace to write to:
    ignore artifact_name; `url` is the handoff, or `path` to open the file
    directly. The page is complete on its own and needs nothing else.

    An existing diagram is drawn from the positions saved in the model, so the
    picture matches what someone laid out in Capella. `layout` says which was
    used: "stored" for an authored diagram, "computed" for a generated view.

    An element may support more than one aspect -- typically a context view and
    a realization view across layers. `aspects_available` lists what this one
    has; offer the human the choice rather than guessing. Some elements support
    none at all (a FunctionalExchange has no generated view), and the error says
    so rather than failing obscurely.

    Args:
        session_id:   Session ID returned by clone_capella_repo
        target:       uuid or name of a model element, or of an existing diagram
        aspect:       which view, when the element offers several; omit for its default
        include_html: return the page body too; prefer the returned url
        include_teamcenter:  return the target's Teamcenter ids as `plm`
        teamcenter_base_url: the user's Active Workspace address; puts Open in
                             Teamcenter links on the page
    """
    try:
        session = svc.load_session(session_id)
        commit = _head_summary(session_id).get("commit", "") or ""
        result = svc.render_diagram_view(
            session, target, aspect=aspect, commit=commit,
            include_teamcenter=include_teamcenter,
            teamcenter_base_url=teamcenter_base_url)
        # The link is the deliverable (OBS-0023). It is absent only when the
        # public base URL cannot be determined -- running over stdio, say --
        # and then `path` is still the handoff it always was.
        url, exp = _view_url(session_id, result["path"])
        if url:
            result["url"] = url
            result["url_expires_at"] = datetime.fromtimestamp(
                exp, timezone.utc).isoformat(timespec="seconds")
        if include_html:
            result["html"] = Path(result["path"]).read_text(encoding="utf-8")
        return result
    except Exception as exc:
        return {"error": str(exc)}

# ---------------------------------------------------------------------------
# Tool 6 — Add a dependency library repository to the session
# ---------------------------------------------------------------------------

@mcp.tool()
def add_dependency_repo(
    session_id:    str,
    repo_url:      str,
    resource_name: str,
    github_pat:    str = "",
    branch:        str = "",
) -> dict:
    """Clone a dependency library repository and register it with the session.

    Call after clone_capella_repo, before browse_model or generate_fabric.
    resource_name must match the name used in the main model's cross-references
    (e.g. "Bike BrakeSystem Library"). Can be called multiple times for multiple libraries.

    github_pat is optional. If the session was started with a connect_code that
    the human fulfilled by choosing "Connect via GitHub", that one GitHub
    authorization already covers their library repos too — omit github_pat and
    it is reused automatically, no further browser round trip. If they fulfilled
    it by pasting a PAT instead, that snapshot is single-use by design and this
    tool will say so; run begin_connect again for this dependency (or prefer the
    GitHub option next time).

    Args:
        session_id:    Session ID returned by clone_capella_repo
        repo_url:      HTTPS URL of the dependency repository
        resource_name: Name this library is referenced by in the main model
        github_pat:    GitHub PAT with repo read access. Omit to reuse the
                       session's existing GitHub authorization.
        branch:        Git branch to clone (default: repo's default branch)
    """
    try:
        session  = svc.load_session(session_id)
    except Exception as exc:
        return {"error": str(exc)}

    if not github_pat:
        conn_id = session.get('oauth_connection_id')
        if not conn_id:
            return {"error": "This session has no reusable GitHub authorization — it was started "
                             "with a PAT, or with a connect code the user fulfilled by pasting a "
                             "PAT (single-use by design). Pass github_pat, or call begin_connect "
                             "again for this dependency repo."}
        if not _AUTH_AVAILABLE:
            return {"error": _no_auth_msg()}
        # Decrypt fresh per call from the connection id held in session.json --
        # the id is not itself a secret (note-0086).
        github_pat = resolve_oauth_credential(conn_id) or ""
        if not github_pat:
            return {"error": "The GitHub connection this session was authorized with no longer exists. "
                             "Pass github_pat, or call begin_connect again."}

    try:
        safe_dir = re.sub(r'[^\w\-]', '_', resource_name)
        dep_dir  = svc._session_dir(session_id) / 'deps' / safe_dir
        git_svc.clone_to_dir(repo_url, github_pat, dep_dir, branch=branch)
    except Exception as exc:
        return {"error": str(exc)}

    aird = _find_aird_in(dep_dir)
    if aird is None:
        return {"error": f"No .aird file found in dependency repo '{resource_name}'."}

    model_folder = str(aird.parent)
    session.setdefault('resources', {})[resource_name] = {"path": model_folder}
    svc.save_session(session_id, session)
    return {
        "resource_name": resource_name,
        "model_folder":  model_folder,
        "aird_file":     aird.name,
        "message":       f"Dependency '{resource_name}' registered. Proceed with browse_model or generate_fabric.",
    }


# ---------------------------------------------------------------------------
# Tool 7 — List valid object types (no session required)
# ---------------------------------------------------------------------------

@mcp.tool()
def list_object_types() -> dict:
    """Return all valid phase and object_type values for browse_model and search_model_objects.

    Call this before browse_model if unsure what object types exist for a phase.
    Returns a dict mapping phase (OA/SA/LA/PA) to a list of valid object_type strings.
    No session required.
    """
    return svc.get_phase_types()


# ---------------------------------------------------------------------------
# Tools 8-10 — Write / verify / push
# ---------------------------------------------------------------------------

@mcp.tool()
def apply_model_patch(
    session_id: str,
    patch_yaml: str,
    commit_message: str,
    author_name: str = "",
    author_email: str = "",
) -> dict:
    """Apply a declarative YAML patch to the Capella model, save, and git-commit.

    Uses py-capellambse's decl.apply() format. Target existing elements with
    `!uuid <uuid>` and use `set:` to update properties or `extend:` to add
    children. Use `promise_id:` / `!promise` for forward-references within the
    same patch. See this server's own `instructions` (returned at connection
    time) for the full `_type` auto-injection rules (function/activity,
    component, property-value), the PA-phase `owned_components:` requirement,
    the automatic property-value-group back-reference, and how
    connections are checked.

    The result's `created` gives the uuid behind every `promise_id` you wrote.
    The next patch needs those uuids: at SA, LA and PA, create the elements,
    then their ports, then the connections, in three patches.
    Call push_model_changes afterward to sync to GitHub.

    patch_yaml examples (YAML string):

        # Add a child component and function — _type auto-injected from phase:
        - parent: !uuid <parent-component-uuid>
          extend:
            components:
              - name: New Subsystem
            functions:
              - name: Process Input Data

        # Add a property value group — _type auto-injected, and the group is
        # automatically applied to the parent in this same patch (no second
        # patch needed):
        - parent: !uuid <component-uuid>
          extend:
            property_value_groups:
              - name: Mass
                property_values:
                  - name: units
                    value: kg          # str → StringPropertyValue
                  - name: value
                    value: 12.5        # float → FloatPropertyValue

        # Wire an OA interaction between two operational activities. No
        # parent: — the owning activity is computed as the endpoints' lowest
        # common ancestor, which is where Capella files an interaction:
        - exchange:
            name: Charger State
            description: The charger's current state, each second
            source: !uuid <source-activity-uuid>
            target: !uuid <target-activity-uuid>

        # Add ports (second patch), then connect them (third patch). The same
        # exchange: form makes a functional exchange, component exchange or
        # physical link, depending on the ports:
        - parent: !uuid <function-uuid>
          extend:
            outputs: [{name: Exhaust Temperature, promise_id: t_out}]
        - parent: !uuid <component-uuid>
          extend:
            ports: [{name: CAN, orientation: INOUT, promise_id: can}]
        - parent: !uuid <node-uuid>
          extend:
            physical_ports: [{name: Harness J1, promise_id: j1}]

        # Put a PA behavior on a node:
        - deploy: {behavior: !uuid <component-uuid>, node: !uuid <component-uuid>}

        # A state machine on a component, with its trigger events. Ends are
        # !promise within the patch or !uuid; guards and event expressions are
        # written with guard:/expression: (a second one replaces the text):
        - parent: !uuid <data-package-uuid>
          extend:
            state_events:
              - {_type: TimeEvent, name: Brew Timeout, kind: AFTER, promise_id: te}
              - {_type: ChangeEvent, name: Water at Temp, promise_id: ce}
        - parent: !uuid <component-uuid>
          extend:
            state_machines:
              - name: Brew Controller states
                regions:
                  - name: Default Region
                    states:
                      - {_type: InitialPseudoState, name: Start, promise_id: s0}
                      - {name: Idle, promise_id: idle}
                      - {name: Heating, promise_id: heat}
                    transitions:
                      - {name: Power on, source: !promise s0, destination: !promise idle}
                      - {name: Heat, source: !promise idle, destination: !promise heat,
                         triggers: [!promise ce], effects: [!uuid <function-uuid>], promise_id: t1}
                      - {name: Timed out, source: !promise heat, destination: !promise idle,
                         triggers: [!promise te]}
        - guard: {transition: !promise t1, text: "WaterTemp < 92 C"}
        - expression: {event: !promise te, text: "240 s"}

        # Set Progress Status and/or Review on many elements at once. Choose
        # them with select:, elements: or both. A property left out is not
        # touched; null clears it. Set only what the human asked for --
        # REVIEWED_OK records a person's judgement, never yours. select: also
        # takes nature: NODE or BEHAVIOR for PA components.
        - management:
            progress_status: TO_BE_REVIEWED
            review: Check the mass budget
            select: {phase: PA, object_type: Component, name_query: sensor, current_status: DRAFT}
            elements: [<uuid>, <uuid>]
            include_children: false

    Args:
        session_id:     Session ID from clone_capella_repo.
        patch_yaml:     Declarative YAML document (list of patch entries).
        commit_message: Git commit message describing this change.
        author_name:    Git author name (e.g. "Tony Komar"). Defaults to the
                        server's configured git identity if omitted.
        author_email:   Git author e-mail address.
    """
    try:
        session = svc.load_session(session_id)
        result  = svc.apply_patch(session, patch_yaml)
        if result['status'] != 'ok':
            return result
        commit_result = git_svc.commit_changes(
            session_id, commit_message, author_name, author_email
        )
        return {"patch": result, "commit": commit_result}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


@mcp.tool()
def push_model_changes(session_id: str) -> dict:
    """Push all committed model changes to the remote GitHub repository.

    Call after one or more apply_model_patch calls when ready to persist.
    The session's git remote already carries credentials from clone_capella_repo.

    Args:
        session_id: Session ID from clone_capella_repo.
    """
    try:
        if svc.load_session(session_id).get('scope_permission') == 'read':
            return {"status": "error",
                    "message": "This agent's scope for this model is read-only, so nothing was "
                               "pushed (your changes are committed in this session only). To write "
                               "here, the owner changes the scope to write at /onboarding/repos; "
                               "then start a new session with clone_capella_repo."}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}
    session, problem = _refresh_origin_credential(session_id)
    if problem:
        return problem
    try:
        return git_svc.push_changes(session_id)
    except Exception as exc:
        return {"status": "error", "message": _scrub_credential(str(exc))}


@mcp.tool()
def pull_model_changes(session_id: str, discard_local_changes: bool = False) -> dict:
    """Bring this session up to date with changes someone else pushed — no new authorization.

    For working on a model together: someone edits in Capella Studio and pushes,
    and this picks that up in the existing session instead of re-cloning, which
    on the credential-free path would cost a new browser authorization every turn.

    Fast-forward only; model files are never merged automatically. Returns a
    status of:
      - "pulled"     — incoming commits applied; each is listed with author and message.
      - "up_to_date" — nothing new on the remote.
      - "diverged"   — the remote AND this session both have new commits. Nothing is
                       changed; both sides are listed.

    On "diverged", this session's unpushed work is still intact. To take the
    remote's version instead, call again with discard_local_changes=True — the
    discarded commits are listed so you can reapply them. Never set it without
    telling the user what will be discarded.

    After a pull, element UUIDs may have changed: re-browse before patching.

    Args:
        session_id:            Session ID from clone_capella_repo.
        discard_local_changes: Reset to the remote, dropping this session's unpushed
                               commits. Only when "diverged" and the user agrees.
    """
    session, problem = _refresh_origin_credential(session_id)
    if problem:
        return problem
    try:
        result = git_svc.pull_changes(session_id, discard_local_changes=discard_local_changes)
    except Exception as exc:
        return {"status": "error", "message": _scrub_credential(str(exc))}

    # A pull can rename or move the model file; keep the session pointing at it.
    if result.get("status") == "pulled":
        aird = Path(session.get('aird_path', ''))
        if not aird.exists():
            found = _find_aird_in(svc._session_dir(session_id) / 'unpacked')
            if found is None:
                result["warning"] = "No .aird model file found after pulling."
            else:
                session['aird_path'] = str(found)
                session['resolved_uuids'] = []
                svc.save_session(session_id, session)
                result["warning"] = f"The model file moved to {found.name}; the session now points at it."
    # Where the session sits now -- the same field clone reports, so "up to
    # date" and "pulled" can be checked against the remote rather than trusted.
    result.update(_head_summary(session_id))
    return result


def _head_summary(session_id: str) -> dict:
    """The commit this session's clone is on: {"commit", "committed_at"}.

    Best-effort -- an odd checkout returns {} rather than failing a clone or a
    pull that already succeeded.
    """
    try:
        import subprocess  # noqa: PLC0415
        result = subprocess.run(
            ["git", "-C", str(svc._session_dir(session_id) / "unpacked"),
             "log", "-1", "--format=%h|%cI"],
            capture_output=True, text=True,
        )
        if result.returncode != 0 or "|" not in result.stdout:
            return {}
        commit, committed_at = result.stdout.strip().split("|", 1)
        return {"commit": commit, "committed_at": committed_at}
    except Exception:
        return {}


def _scrub_credential(text: str) -> str:
    """Remove any credential embedded in a remote URL from an error message."""
    return re.sub(r'(https?://)[^/@\s]*@', r'\1', text)


def _refresh_origin_credential(session_id: str):
    """Load the session and point origin at a current credential.

    Shared by push and pull, both of which talk to the remote through the URL
    clone_capella_repo wrote. An OAuth-authorized session can outlive its 8-hour
    access token; re-resolving here keeps that from failing mid-work
    (cousin_back_log/note-0093). PAT sessions carry no connection id and skip
    this, as does a standalone deployment without kp-auth.

    Returns (session, None) on success, or (None, error_dict).
    """
    try:
        session = svc.load_session(session_id)
    except Exception as exc:
        return None, {"status": "error", "message": str(exc)}
    conn_id = session.get('oauth_connection_id')
    if conn_id and _AUTH_AVAILABLE:
        token = resolve_oauth_credential(conn_id) or ""
        if not token:
            return None, {"status": "error",
                          "message": "The GitHub authorization for this session has expired or been "
                                     "revoked. Any model changes are still committed locally. Ask the "
                                     "user to reconnect, then start a new session and re-apply, or pass "
                                     "a PAT via clone_capella_repo."}
        try:
            git_svc.repoint_origin(session_id, token)
        except Exception:
            pass  # let the git operation report the real failure
    return session, None


@mcp.tool()
def verify_model(session_id: str, phase: str) -> dict:
    """Scan a model phase for common quality issues.

    Checks performed:
      - Elements with missing or empty names
      - Functions not allocated to any component (SA / LA / PA)

    Returns findings grouped by category with object info for each issue.
    An empty findings dict means no issues were found.

    Args:
        session_id: Session ID from clone_capella_repo.
        phase:      OA, SA, LA, or PA.
    """
    try:
        session = svc.load_session(session_id)
        return svc.verify_phase(session, phase)
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


# ---------------------------------------------------------------------------
# Tool 11 — Cleanup
# ---------------------------------------------------------------------------

@mcp.tool()
def cleanup_session(session_id: str) -> dict:
    """Delete the cloned repository and all session temp files.

    Args:
        session_id: Session ID returned by clone_capella_repo
    """
    svc.cleanup_session(session_id)
    return {"status": "cleaned up", "session_id": session_id}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    # stderr, never stdout: under a stdio transport stdout is the JSON-RPC
    # channel and a banner there corrupts the session. Harmless under
    # streamable-http, but the habit has to hold for both.
    for _line in _startup_report():
        print(_line, file=sys.stderr, flush=True)
    mcp.run(transport='streamable-http')
