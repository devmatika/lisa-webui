"""A complete ```html page in an assistant reply renders as a sandboxed preview."""
import json
import os
import re
import shutil
import subprocess

import pytest


def _ui():
    with open(os.path.join("static", "ui.js"), encoding="utf-8") as f:
        return f.read()


def _fn(src, name):
    m = re.search(r"function %s\(src\)\{.*?\n\}" % name, src, re.S)
    assert m, name
    return m.group(0)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_only_closed_full_pages_preview():
    cases = {
        "<!DOCTYPE html><html><body>x</body></html>": True,
        "  <html lang='en'><body>x</body></html>\n": True,
        "<!DOCTYPE html><html><body>still streaming": False,  # half-written block stays code
        "<div>snippet</div>": False,
        "<!doctype html><html>" + "x" * (256 * 1024) + "</html>": False,
    }
    js = _fn(_ui(), "_isFullHtmlPage") + "\nconsole.log(JSON.stringify(%s.map(_isFullHtmlPage)));" % json.dumps(list(cases))
    out = subprocess.run(["node"], input=js, capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == list(cases.values())


def test_preview_is_sandboxed_and_wired():
    ui = _ui()
    m = re.search(r"function loadHtmlCodeInline\(container\)\{.*?\n\}", ui, re.S)
    assert m
    body = m.group(0)
    assert "setAttribute('sandbox','allow-scripts')" in body
    assert "allow-same-origin" not in body  # page scripts must not reach the WebUI origin
    assert "!=='assistant'" in body  # user-pasted HTML stays code
    pp = re.search(r"function postProcessRenderedMessages\(container\) \{.*?\n\}", ui, re.S).group(0)
    assert "loadHtmlCodeInline(container)" in pp
