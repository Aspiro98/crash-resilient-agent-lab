"""Optional browser-less UI checks: loads the real page (jsdom) against a live server and drives it.

Setup once:  cd tests/ui_smoke && npm install      (needs Node.js; skipped automatically otherwise)
"""
import os
import shutil
import subprocess
import threading
from http.server import ThreadingHTTPServer

import pytest

from runner.db import connect
from ui import server

SMOKE_DIR = os.path.join(os.path.dirname(__file__), "ui_smoke")


@pytest.fixture(scope="module")
def base_url():
    if not shutil.which("node") or not os.path.isdir(os.path.join(SMOKE_DIR, "node_modules", "jsdom")):
        pytest.skip("Node.js + jsdom not installed (cd tests/ui_smoke && npm install)")
    try:
        connect().close()
    except Exception:
        pytest.skip("PostgreSQL not available")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


@pytest.mark.parametrize("script", ["smoke_basic.js", "smoke_builder.js"])
def test_ui_flows(base_url, script):
    r = subprocess.run(["node", script, base_url], cwd=SMOKE_DIR, capture_output=True, text=True, timeout=240)
    assert r.returncode == 0, r.stdout + r.stderr
