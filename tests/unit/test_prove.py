"""The proof run's own plumbing, where a mistake lets something pass that was never looked at."""
import subprocess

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

