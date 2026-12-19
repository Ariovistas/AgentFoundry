"""Reproduce docs/screenshots/*.png from a seeded, synthetic workspace.

No Playwright download needed: this drives Chromium through PyQt6-WebEngine.

    python -m venv .shotvenv && .shotvenv/bin/pip install PyQt6 PyQt6-WebEngine
    QTWEBENGINE_CHROMIUM_FLAGS="--no-sandbox --disable-gpu" \\
      xvfb-run -a .shotvenv/bin/python scripts/screenshots.py --af-python .venv/bin/python

It seeds a temporary data folder, starts `agentfoundry serve` on 127.0.0.1:8771, signs in with a
throwaway password and captures each page. Any JavaScript error fails the run.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from PyQt6.QtCore import QSize, QTimer, QUrl
from PyQt6.QtWebEngineCore import QWebEnginePage
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "screenshots"
PORT = 8771
PASSWORD = "screenshot-only-password"  # throwaway, used against a temporary folder
PAGES = [("overview", "#/overview"), ("run-detail", "#/run/{run}"), ("run-triage-skipped", "#/run/{quiet}"), ("approvals", "#/approvals"),
         ("workflows", "#/workflows", "const t=document.getElementById('tplSel');t.value='issue_triage';"
                                 "t.dispatchEvent(new Event('change'));"
                                 "setTimeout(()=>document.querySelector('[data-action=validate]').click(),300);"), ("evaluation", "#/eval"), ("memory", "#/memory"), ("tools", "#/tools"),
         ("admin", "#/admin")]
ERRORS: list[str] = []


class Page(QWebEnginePage):
    def javaScriptConsoleMessage(self, level, message, line, source):
        if level == QWebEnginePage.JavaScriptConsoleMessageLevel.ErrorMessageLevel:
            ERRORS.append(f"{source}:{line} {message}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--af-python", default=sys.executable, help="python that has agentfoundry installed")
    args = ap.parse_args()
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/v1/health", timeout=1)
        print(f"port {PORT} is already serving something; stop it first")
        return 2
    except OSError:
        pass
    home = tempfile.mkdtemp(prefix="af-shots-")
    seed = subprocess.run([args.af_python, str(ROOT / "scripts" / "seed_demo.py"), home], check=True,
                          capture_output=True, text=True)
    run_id, quiet_id = seed.stdout.strip().splitlines()[-2:]
    env = dict(os.environ, AF_ADMIN_PASSWORD=PASSWORD)
    server = subprocess.Popen([args.af_python, "-m", "agentfoundry", "--home", home, "serve", "--port", str(PORT)],
                              env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/v1/health", timeout=1)
                break
            except OSError:
                time.sleep(0.25)
        OUT.mkdir(parents=True, exist_ok=True)
        app = QApplication(sys.argv)
        view = QWebEngineView()
        page = Page(view)
        view.setPage(page)
        view.resize(QSize(1360, 900))
        view.show()
        queue = list(PAGES)

        def shoot(name: str) -> None:
            view.grab().save(str(OUT / f"{name}.png"))
            print(f"  {name}.png")
            QTimer.singleShot(50, step)

        def step() -> None:
            if not queue:
                app.quit()
                return
            name, frag, *js = queue.pop(0)
            page.runJavaScript(f"location.hash = '{frag.format(run=run_id, quiet=quiet_id)}'")
            if js:
                QTimer.singleShot(1200, lambda: page.runJavaScript(js[0]))
            QTimer.singleShot(2400 if js else 1600, lambda: shoot(name))

        def login(ok: bool) -> None:
            page.loadFinished.disconnect(login)
            js = (f"document.getElementById('lname').value='local';document.getElementById('lpass').value='{PASSWORD}';"
                  "document.getElementById('loginForm').requestSubmit();")
            QTimer.singleShot(600, lambda: page.runJavaScript(js))
            QTimer.singleShot(2000, step)

        page.loadFinished.connect(login)
        view.load(QUrl(f"http://127.0.0.1:{PORT}/"))
        app.exec()
    finally:
        server.terminate()
        server.wait(10)
    if ERRORS:
        print("JavaScript errors:\n  " + "\n  ".join(ERRORS))
        return 1
    print(f"wrote {len(PAGES)} screenshots to {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
