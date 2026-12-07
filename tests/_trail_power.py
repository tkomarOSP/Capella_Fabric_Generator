"""A private, editable copy of the Trail Power sample, for tests that write.

Import this first: it re-runs the test under capella-fabric's own venv and puts
both working trees on sys.path. Trail Power itself is a shared, version-
controlled model and is only ever read.
"""
import os
import subprocess
import sys
import warnings

_VENV_PY = r"c:\apps\Git_VSCode\Capella_Fabric_Generator\.venv\Scripts\python.exe"
if os.path.exists(_VENV_PY) and os.path.normcase(sys.executable) != os.path.normcase(_VENV_PY):
    sys.exit(subprocess.run([_VENV_PY, sys.argv[0]]).returncode)

warnings.filterwarnings("ignore")
os.environ["CAPELLA_TOOLS_PATH"] = r"c:\apps\Git_VSCode\Capella_Tools"
sys.path.insert(0, r"c:\apps\Git_VSCode\Capella_Tools")
sys.path.insert(0, r"c:\apps\Git_VSCode\Capella_Fabric_Generator")

import atexit
import logging
import shutil
import tempfile
from pathlib import Path

from lxml import etree

import capella_service as svc

logging.disable(logging.CRITICAL)
TMP = Path(tempfile.mkdtemp(prefix="trail_power_"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
svc._session_dir = lambda sid: TMP / "out"
(TMP / "out").mkdir()
os.chdir(TMP)  # the library writes capella_yaml_images/ into the cwd

SOURCE = Path(r"c:\apps\Git_VSCode\Capella_Tools\Trail_Power")
XSI = "{http://www.w3.org/2001/XMLSchema-instance}type"


def copy(name):
    work = TMP / name
    work.mkdir()
    for f in SOURCE.glob("Trail Power.*"):
        shutil.copy2(f, work)
    return work / "Trail Power.aird"


def edit_xml(path, change):
    tree = etree.parse(str(path), etree.XMLParser(huge_tree=True))
    change(tree.getroot())
    tree.write(str(path), xml_declaration=True, encoding="UTF-8")


def session(aird, uuids=()):
    return {"aird_path": str(aird), "session_id": "t", "resolved_uuids": list(uuids)}


def contents(aird):
    return {f.name: f.read_bytes() for f in Path(aird).parent.iterdir()}


count = 0


def check(label, ok, detail=""):
    global count
    count += 1
    assert ok, f"{label}: {detail}"
    print(f"  ok   {label}")


def refused(label, action, *words):
    """`action` must raise ValueError, or return an error, naming `words`."""
    try:
        result = action()
        text = result.get("message", "") if isinstance(result, dict) and result.get("status") == "error" else None
    except ValueError as exc:
        text = str(exc)
    check(label, text is not None and all(w in text for w in words), repr(text))
