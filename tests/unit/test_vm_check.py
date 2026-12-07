"""The hosted instance's check script, run the way it is run on the VM: as a program, against a panel."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "gcp" / "check" / "vm_check.py"


class Panel:
    """A panel that answers what it is told to, and remembers what it was asked."""
    def __init__(self, answers):
        asked = self.asked = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                asked.append(f"{self.command} {self.path}")
                body = json.dumps(answers.get(self.path, {})).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_GET = do_POST = answer

            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def check(self, *parts):
        try:
            return subprocess.run([sys.executable, str(SCRIPT), *parts], capture_output=True, text=True, timeout=20,
                                  env={**os.environ, "PANEL_PORT": str(self.server.server_address[1])})
        finally:
            self.server.shutdown()


def test_a_part_that_does_not_exist_is_an_error_and_nothing_is_run():
    """A misspelt name used to run nothing, say that nothing failed and exit 0, which reads like a pass."""
    panel = Panel({})
    r = panel.check("cluster", "idle-stop")
    assert r.returncode == 2 and "idle-stop" in r.stderr
    assert "idle_stop" in r.stderr  # it says what there is
    assert panel.asked == [] and "SUMMARY" not in r.stdout


def test_idle_stop_gives_no_reason_for_refusing_when_it_does_not_refuse():
    """Its line about Payments already running is the reason for a refusal, and read wrongly behind a PASS."""
    panel = Panel({"/api/system": {"payments_idle_stop": 30},
                   "/api/state": {"workload": {"running": False, "tps": 0}, "events": []}})
    check = subprocess.Popen([sys.executable, str(SCRIPT), "idle_stop"], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "PANEL_PORT": str(panel.server.server_address[1])})
    try:
        said = next(line for line in check.stdout if "nobody else has Payments running" in line)
    finally:
        check.kill()  # it would go on to wait out the half hour
        check.wait()
        panel.server.shutdown()
    assert "PASS" in said and "already running" not in said


def test_idle_stop_leaves_payments_alone_that_somebody_else_started():
    """It starts Payments, waits out the half hour and stops them whatever happened. On an instance where somebody is
    presenting that would end theirs, and the check would fail anyway: their page is what keeps Payments running."""
    panel = Panel({"/api/system": {"payments_idle_stop": 30},
                   "/api/state": {"workload": {"running": True, "tps": 250}, "events": []}})
    r = panel.check("idle_stop")
    assert r.returncode == 1 and "FAIL" in r.stdout and "already running" in r.stdout
    assert [a for a in panel.asked if a.startswith("POST")] == []
