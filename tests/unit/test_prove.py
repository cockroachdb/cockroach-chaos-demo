"""The proof run's own plumbing, where a mistake lets something pass that was never looked at."""
import subprocess
import urllib.error

import pytest

import prove

RESTART = ("2026-12-07 06:23:32,101 WARNING controlplane.supervisor: us-west-2c-n3 is being restarted: it runs "
           "without the cluster's zone configurations")


@pytest.fixture
def panel_log(monkeypatch):
    """The panel's log as the proof reads it, with every node reporting zone configurations three seconds old."""
    lines = []
    monkeypatch.setattr(prove, "KNOWN", set())
    monkeypatch.setattr(prove, "CARRIED", [])
    monkeypatch.setattr(prove, "restarts_for_zone_configurations", lambda: list(lines))
    monkeypatch.setattr(prove, "wait_for", lambda *args, **kwargs: {"us-west-2c-n3": 3.0})
    return lines


def test_a_log_that_cannot_be_read_is_a_failure_and_not_a_log_without_restarts(monkeypatch):
    monkeypatch.setattr(prove.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(
        args, 125, "", 'Error: no container with name or ID "crdb-chaos-control-plane" found'))
    with pytest.raises(prove.Failure, match="no container with name"):
        prove.restarts_for_zone_configurations()


def test_a_restart_in_the_panels_log_fails_the_check_that_follows_it_and_only_that_one(panel_log):
    panel_log.append(RESTART)
    with pytest.raises(prove.Failure, match="us-west-2c-n3 is being restarted"):
        prove.zone_configurations({})
    ev = {}
    prove.zone_configurations(ev)
    assert ev["nodes the panel restarted for it"] == "none"


def test_what_the_log_held_when_the_proof_began_is_not_this_runs(panel_log):
    panel_log.append(RESTART)
    prove.restarts_since_last_asked()  # as the proof does before its first step
    ev = {}
    prove.zone_configurations(ev)
    assert ev["nodes the panel restarted for it"] == "none"


def test_a_restart_is_still_known_after_the_panel_itself_was_replaced(panel_log, monkeypatch):
    """Several steps start the panel again with other settings. A new container starts a new log, and a restart that
    only the old one held would never be seen."""
    panel_log.append(RESTART)
    monkeypatch.setattr(prove, "sh", lambda *args, **kwargs: panel_log.clear() or "")
    prove.compose({"REBUILD": "off"})
    with pytest.raises(prove.Failure, match="us-west-2c-n3 is being restarted"):
        prove.zone_configurations({})


@pytest.mark.parametrize("broken", ["the panel did not come back with the setting", "the request that stops Payments"])
def test_the_idle_stop_setting_is_taken_back_whatever_went_wrong_in_its_step(monkeypatch, broken):
    """One minute is a setting for this step only: left behind, Payments stop under the steps that follow."""
    composed = []

    def compose(env):
        composed.append(env["PAYMENTS_IDLE_STOP"])
        if broken == "the panel did not come back with the setting" and len(composed) == 1:
            raise prove.Failure("timed out waiting for the control plane to come back")

    def api(method, path, *args, **kwargs):
        if path == "/api/workload/stop" and broken == "the request that stops Payments":
            raise urllib.error.URLError("connection refused")
        return (500, {}) if path == "/api/workload/start" else (200, {"payments_idle_stop": 1})
    monkeypatch.setattr(prove, "compose", compose)
    monkeypatch.setattr(prove, "api", api)
    monkeypatch.setattr(prove, "healthy", lambda *args: {"cluster": {"total_nodes": 6}})
    with pytest.raises((prove.Failure, urllib.error.URLError)):
        prove.payments_idle_stop({})
    assert composed == ["1", "off"]


def test_the_proof_waits_longer_for_a_step_than_the_step_waits_for_a_placement():
    """Or a slow placement would be reported as a step that did not finish, without the step's own words."""
    from controlplane.scenarios import library
    assert prove.STEP_S >= library.PLACEMENT_S + 120
