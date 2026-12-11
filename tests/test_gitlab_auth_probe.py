"""A GitLab token is sent the way the host accepts it, not the way the hostname suggests.

Why this exists (2026-12-11). On the setup page, "Verify" against a model on
code.siemens.com answered "repository reachable: no -- fatal: unable to get
password from user", with a token stored. It is the notebook's note-0002 step 6
defect again, in this product: a Siemens Code token does git over basic auth
only, and the hostname's guess for a GitLab host is a PRIVATE-TOKEN header.

The probe that should have found that out existed and never ran.
``_probe`` skipped it whenever ``remote.mechanism`` was set, and since the
desktop foundation was extracted (mcp_desktop ``c644ea9``), ``Remote.mechanism``
falls back to the hostname's guess -- so it is never empty. ``verify`` never
probed at all, and the clone reported the guess as the *proven* mechanism, so
the setup page would have saved it to the profile.

**What this does not prove.** No offline remote accepts one HTTP mechanism and
refuses another, so git's runner is replaced by a fake host that accepts a
token only in the URL. The live proof is the engineer's own repository.
"""

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from capella_bundle import session  # noqa: E402
from mcp_desktop import gitwork  # noqa: E402

failures = []
TOKEN = "CSC-not-a-real-token-0000000000"
GITLAB = "https://code.siemens.com/group/some_model"


def check(label, ok, detail=""):
    print(f"  {'ok  ' if ok else 'FAIL'} {label}")
    if not ok:
        failures.append(f"{label}: {detail}")


calls = []


def basic_only_host(*args, **kwargs):
    """Accepts the token in the URL; answers the header the way git does."""
    calls.append(args)
    if "ls-remote" not in args:
        raise AssertionError(f"unexpected git call {args}")
    if any("PRIVATE-TOKEN" in a for a in args):
        return subprocess.CompletedProcess(args, 128, "", "fatal: unable to get password from user")
    if any(TOKEN in a for a in args):
        return subprocess.CompletedProcess(args, 0, "0123abc\trefs/heads/main\n", "")
    return subprocess.CompletedProcess(args, 128, "", "fatal: could not read Username")


def refuses_everything(*args, **kwargs):
    calls.append(args)
    return subprocess.CompletedProcess(args, 128, "", "fatal: unable to get password from user")


real = gitwork.run_git
try:
    # -----------------------------------------------------------------------
    print("\n1. The premise: the hostname guesses the header, and the guess is never empty")
    fresh = gitwork.Remote(url=GITLAB, pat=TOKEN)
    check("a GitLab host is guessed as the header", fresh.mechanism == gitwork.AUTH_HEADER, fresh.mechanism)
    check("...while nothing is proven", fresh.auth == "", fresh.auth)

    # -----------------------------------------------------------------------
    print("\n2. Verify asks the host, and a basic-only token is reachable")
    gitwork.run_git = basic_only_host
    calls.clear()
    heads, problem = session._remote_heads(fresh)
    check("reachable, with the branch the host advertises", heads == {"main"} and not problem,
          f"{heads} {problem!r}")
    check("the header was tried first and basic auth second",
          len(calls) >= 2 and any("PRIVATE-TOKEN" in a for a in calls[0])
          and any(TOKEN in a for a in calls[1]), str(calls))
    check("the token never appears in a message", TOKEN not in problem)

    # -----------------------------------------------------------------------
    print("\n3. The clone path probes too, and records what it proved")
    calls.clear()
    proven = session._probe(fresh, "test model")
    check("the probe ran", len(calls) >= 1, str(calls))
    check("basic auth is recorded as proven", proven.auth == gitwork.AUTH_BASIC, proven.auth)

    calls.clear()
    again = session._probe(proven, "test model")
    check("an already proven mechanism is not probed again", not calls and again.auth == gitwork.AUTH_BASIC,
          str(calls))

    calls.clear()
    stored = gitwork.Remote(url=GITLAB, pat=TOKEN, auth=gitwork.AUTH_BASIC)
    heads, problem = session._remote_heads(stored)
    check("verify uses a stored mechanism without probing", heads == {"main"} and len(calls) == 1,
          f"{heads} {problem!r} {calls}")

    # -----------------------------------------------------------------------
    print("\n4. A token the host refuses every way says so, instead of 'no password'")
    gitwork.run_git = refuses_everything
    heads, problem = session._remote_heads(gitwork.Remote(url=GITLAB, pat=TOKEN))
    check("not reachable", not heads and problem, problem)
    check("the message says a credential was given and refused",
          "did not authenticate" in problem and "not a missing token" in problem, problem)
    check("...and names both attempts", "header" in problem and "basic" in problem, problem)
    check("the token never appears in it", TOKEN not in problem)

    # -----------------------------------------------------------------------
    print("\n5. A public remote is not probed")
    gitwork.run_git = basic_only_host
    calls.clear()
    session._remote_heads(gitwork.Remote(url=GITLAB))
    check("one plain ls-remote, no credential", len(calls) == 1
          and not any("PRIVATE-TOKEN" in a for a in calls[0]), str(calls))
finally:
    gitwork.run_git = real

# ---------------------------------------------------------------------------
print("\n6. A guessed mechanism is never reported as proven")
src = (REPO / "capella_bundle" / "session.py").read_text(encoding="utf-8")
check("no result reports remote.mechanism as 'auth'", '"auth": remote.mechanism' not in src)


# ---------------------------------------------------------------------------
# The rest uses real git repositories in a temporary folder.
# ---------------------------------------------------------------------------
import shutil  # noqa: E402
import tempfile  # noqa: E402
from types import SimpleNamespace  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="auth_probe_"))
OLD = "CSC-old-token-replaced-on-the-setup-page-00000000000"


def git(cwd, *args):
    r = subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com",
                        "-c", "init.defaultBranch=main", *args],
                       cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def cfg_for(clone, branch, url=GITLAB, pat="", auth=""):
    return SimpleNamespace(name="test model", clone_dir=Path(clone), branch=branch,
                           remote_url=url, pat=pat, auth=auth)


try:
    # -----------------------------------------------------------------------
    print("\n7. Refreshing a clone probes when nothing is proven, and never guesses")
    real_probe, real_point = gitwork.probe_auth, gitwork.point_origin_at
    applied = []
    gitwork.point_origin_at = lambda d, remote, **k: applied.append(remote)
    try:
        gitwork.probe_auth = lambda remote, **k: (gitwork.AUTH_BASIC, {})
        got = session.refresh_credential(cfg_for(TMP, "main", pat=TOKEN))
        check("an unknown mechanism is probed and the proven one applied",
              got == gitwork.AUTH_BASIC and applied and applied[-1].auth == gitwork.AUTH_BASIC,
              f"{got!r} {applied}")
        applied.clear()
        gitwork.probe_auth = lambda remote, **k: ("", {"header": "no", "basic": "no"})
        got = session.refresh_credential(cfg_for(TMP, "main", pat=TOKEN))
        check("when nothing authenticates, origin is left alone", got == "" and not applied,
              f"{got!r} {applied}")
        gitwork.probe_auth = lambda remote, **k: (_ for _ in ()).throw(AssertionError("probed"))
        got = session.refresh_credential(cfg_for(TMP, "main", pat=TOKEN, auth=gitwork.AUTH_BASIC))
        check("a recorded mechanism is used without probing", got == gitwork.AUTH_BASIC, got)
    finally:
        gitwork.probe_auth, gitwork.point_origin_at = real_probe, real_point

    # -----------------------------------------------------------------------
    print("\n8. The URL and the header always agree after a refresh")
    repo = TMP / "creds"
    repo.mkdir()
    git(repo, "init", "-q")
    stale = GITLAB.replace("https://", f"https://oauth2:{OLD}@")
    git(repo, "remote", "add", "origin", stale)

    def origin_and_header():
        url = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"],
                             capture_output=True, text=True).stdout.strip()
        hdr = subprocess.run(["git", "-C", str(repo), "config", "--get-all", "http.extraHeader"],
                             capture_output=True, text=True).stdout.strip()
        return url, hdr

    gitwork.point_origin_at(repo, gitwork.Remote(url=GITLAB, pat=TOKEN, auth=gitwork.AUTH_HEADER),
                            user_name="T", user_email="t@example.com")
    url, hdr = origin_and_header()
    check("header mode removes the old token from the URL", OLD not in url and "@" not in url, url)
    check("...and the header carries the current token", hdr == f"PRIVATE-TOKEN: {TOKEN}", hdr)

    gitwork.point_origin_at(repo, gitwork.Remote(url=GITLAB, pat=TOKEN, auth=gitwork.AUTH_BASIC),
                            user_name="T", user_email="t@example.com")
    url, hdr = origin_and_header()
    check("basic mode puts the current token in the URL", TOKEN in url, "token missing")
    check("...and removes the header", hdr == "", hdr)

    # -----------------------------------------------------------------------
    print("\n9. A clone follows the branch the profile names, when that loses nothing")
    origin = TMP / "origin.git"
    seed = TMP / "seed"
    git(TMP, "init", "-q", "--bare", str(origin))
    git(TMP, "clone", "-q", str(origin), str(seed))
    (seed / "README.md").write_text("readme\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "readme")
    git(seed, "push", "-q", "origin", "HEAD:main")
    git(seed, "checkout", "-q", "-b", "master")
    (seed / "model.aird").write_text("<aird/>\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "model")
    git(seed, "push", "-q", "origin", "master")
    url = origin.as_uri()

    def clone_main(name):
        d = TMP / name
        git(TMP, "clone", "-q", "--branch", "main", url, str(d))
        return d

    c = clone_main("clean")
    said = session.follow_branch(cfg_for(c, "master", url=url))
    check("a clean clone on the wrong branch is switched", session._current_branch(c) == "master"
          and "'main' to 'master'" in said, said)
    check("...and the model is then there", session.find_aird(c) is not None)
    check("the right branch needs nothing", session.follow_branch(cfg_for(c, "master", url=url)) == "")

    c = clone_main("unpushed")
    (c / "notes.txt").write_text("work\n")
    git(c, "add", ".")
    git(c, "commit", "-q", "-m", "unpushed work")
    try:
        session.follow_branch(cfg_for(c, "master", url=url))
        check("a clone with unpushed commits is refused", False, "no error")
    except session.ModelError as exc:
        check("a clone with unpushed commits is refused, saying how to keep the work",
              "not on the remote" in str(exc) and "push" in str(exc), str(exc))
    check("...and left on its branch", session._current_branch(c) == "main")

    c = clone_main("dirty")
    (c / "README.md").write_text("edited\n")
    try:
        session.follow_branch(cfg_for(c, "master", url=url))
        check("a clone with uncommitted changes is refused", False, "no error")
    except session.ModelError:
        check("a clone with uncommitted changes is refused", session._current_branch(c) == "main")

    try:
        session.follow_branch(cfg_for(clone_main("nobranch"), "release", url=url))
        check("a branch the remote lacks is refused", False, "no error")
    except session.ModelError as exc:
        check("a branch the remote lacks is refused", "fetching 'release' failed" in str(exc), str(exc))

    check("opening a model follows the branch",
          "switched = follow_branch(cfg)" in src and src.index("follow_branch(cfg)", src.index("def open_model"))
          < src.index("fast_forward(cfg)", src.index("def open_model")))
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"{len(failures)} FAILED")
    for f in failures:
        print("  -", f)
    sys.exit(1)
print("all passed")
