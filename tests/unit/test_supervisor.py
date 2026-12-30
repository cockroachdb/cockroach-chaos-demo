import threading
from pathlib import Path

import pytest

from controlplane.catalog import load_catalog
from controlplane.chaos import Chaos
from controlplane.docker_ops import ContainerInfo, DockerError
from controlplane.events import Events
from controlplane.store import Store
from controlplane.supervisor import Supervisor
from controlplane.topology import load_preset

ROOT = Path(__file__).resolve().parents[2]
TOPO = load_preset(ROOT / "presets", "classic", load_catalog(ROOT / "catalog" / "regions.yaml"),
                   default_version="v26.3.2", subnet="10.77.0.0/16", max_nodes=15)


class FakeDocker:
    def __init__(self, exits):
        self.exits, self.started = dict(exits), []  # name -> exit code (None = running)
        self.gone, self.start_errors = set(), []    # containers that no longer exist; what the next starts raise

    def list_nodes(self):
        return [ContainerInfo(n.name, n.name, self.exits.get(n.name) is None,
                              "running" if self.exits.get(n.name) is None else "exited", {}, {},
                              exit_code=self.exits.get(n.name)) for n in TOPO.nodes if n.name not in self.gone]

    def start(self, name):
        if self.start_errors:
            raise self.start_errors.pop(0)
        self.started.append(name)
        self.exits[name] = None


class FakeChaos:
    """Chaos as the supervisor meets it. A restart answers the way the real one does: None when it is refused,
    an error before anything is announced when the cluster could not be looked at, and an error after the
    announcement when the node was asked to stop and the rest did not go through."""
    def __init__(self):
        self.applied, self.restarted, self.revived = [], [], []
        self.quiet, self.last_action_at = True, 0.0
        self.refuses, self.cannot_look, self.fails_once_announced, self.reapply_error = False, None, None, None
        self.revive_error = None
        self.on_stop = lambda: None

    def reapply(self, names):
        if self.reapply_error:
            raise self.reapply_error
        self.applied.append(list(names))
        return []

    def undisturbed(self, containers=None):
        return self.quiet

    def restart(self, name, announce=lambda: None):
        self.restarted.append(name)
        if self.cannot_look:
            raise self.cannot_look
        if self.refuses:
            return None
        announce()
        self.on_stop()
        if self.fails_once_announced:
            raise self.fails_once_announced
        return []

    def revive(self, name, since):
        if self.revive_error:
            raise self.revive_error
        if self.last_action_at != since:
            return None
        self.revived.append(name)
        return False, []  # it was running: only its latency shaping was owed


def make(exits, busy=None, clock=None):
    docker, chaos, events = FakeDocker(exits), FakeChaos(), Events()
    prov = type("P", (), {"topology": TOPO})()
    sup = Supervisor(docker, prov, chaos, events, busy=busy or (lambda: None), clock=clock or (lambda: 0.0))
    return sup, docker, chaos, events


def test_nodes_that_died_on_a_fatal_error_are_restarted_and_reshaped():
    sup, docker, chaos, events = make({"us-west-2a-n1": 7, "us-east-1a-n1": 137, "us-east-1b-n2": 0})
    assert sup.tick() == ["us-west-2a-n1"]
    assert docker.started == ["us-west-2a-n1"]          # not the crashed (137) or stopped (0) ones
    assert chaos.applied == [["us-west-2a-n1"]]          # latency shaping comes back with it
    assert "us-west-2a-n1" in events.recent()[-1]["text"]


def test_a_node_whose_start_failed_is_started_again_and_reshaped():
    """Seen on a laptop that slept: a node restarted into a cluster that was only partly there waited 21 minutes
    for a system range, CockroachDB then gave its start up with an error (exit code 1), and the node stayed down
    for three days. Nothing the presenter does ends a node that way: a crash is 137 and a stop is 0."""
    sup, docker, chaos, events = make({"us-west-2a-n1": 1, "us-east-1a-n1": 137, "us-east-1b-n2": 0})
    assert sup.tick() == ["us-west-2a-n1"]
    assert docker.started == ["us-west-2a-n1"]
    assert chaos.applied == [["us-west-2a-n1"]]
    assert events.recent()[-1]["text"] == "us-west-2a-n1 started again after its start failed (its log says why)"


def test_the_stage_is_told_which_of_the_two_it_was():
    sup, _, _, events = make({"us-west-2a-n1": 7, "us-east-1a-n1": 1})
    assert sorted(sup.tick()) == ["us-east-1a-n1", "us-west-2a-n1"]
    assert sorted(e["text"] for e in events.recent()) == [
        "us-east-1a-n1 started again after its start failed (its log says why)",
        "us-west-2a-n1 restarted after it stopped on a fatal error (e.g. a host clock jump)"]


def test_nothing_is_restarted_while_the_cluster_is_being_rebuilt():
    sup, docker, _, _ = make({"us-west-2a-n1": 7, "us-east-1a-n1": 1}, busy=lambda: "rebuild")
    assert sup.tick() == [] and docker.started == []


@pytest.mark.parametrize("code", [7, 1])
def test_a_node_that_keeps_dying_is_backed_off_then_left_alone(code):
    now = [0.0]
    sup, docker, _, events = make({"us-west-2a-n1": code}, clock=lambda: now[0])
    restarts = 0
    for step in range(40):
        now[0] = step * 15.0          # it dies again every 15 s
        docker.exits["us-west-2a-n1"] = code
        restarts += len(sup.tick())
    assert 2 <= restarts <= 5           # at most once a minute, and it gives up after a few tries
    assert any("keeps stopping" in e["text"] for e in events.recent())


# -- a node that runs without the cluster's zone configurations --

HAS_THEM = {"settings_behind_s": 3.2, "uptime_s": 900.0}
WITHOUT = {"settings_behind_s": 1796617805.0, "uptime_s": 900.0}  # never received: the time since 1970
FIVE_MINUTES = 60  # looks, five seconds apart


class Readings:
    """What the metrics poller says: a new poll at every look, unless it is told to stand still."""
    def __init__(self, nodes):
        self.poll, self.nodes, self.moving = 0, dict(nodes), True

    def __call__(self):
        self.poll += self.moving
        return {"poll": self.poll, "nodes": dict(self.nodes)}


def watching(nodes, clock=None):
    docker, chaos, events, readings = FakeDocker({}), FakeChaos(), Events(), Readings(nodes)
    around = {"busy": None, "scenario": None, "live": {n.name for n in TOPO.nodes}}
    sup = Supervisor(docker, type("P", (), {"topology": TOPO})(), chaos, events, busy=lambda: around["busy"],
                     clock=clock or (lambda: 0.0), health=readings, scenario=lambda: around["scenario"],
                     live=lambda: around["live"])
    return sup, docker, chaos, events, readings, around


def looks(sup, n):
    return [name for _ in range(n) for name in sup.tick()]


def test_a_node_left_without_zone_configurations_gets_a_new_process_after_five_quiet_minutes():
    """It is live and serves SQL, so nothing else on the stage shows it. Only a new process cures it."""
    sup, _, chaos, events, _, _ = watching({"us-west-2a-n1": WITHOUT, "us-east-1a-n1": HAS_THEM})
    assert looks(sup, FIVE_MINUTES - 1) == [] and chaos.restarted == []
    assert sup.tick() == ["us-west-2a-n1"] and chaos.restarted == ["us-west-2a-n1"]
    said = events.recent()[-1]
    assert said["level"] == "warn" and "us-west-2a-n1 is being restarted" in said["text"] and "zone configurations" in said["text"]
    assert len(events.recent()) == 1


def test_the_stage_is_told_before_the_node_goes():
    """Whoever is watching sees why a node drops out for a few seconds, also when its start then fails."""
    sup, _, chaos, events, _, _ = watching({"us-west-2a-n1": WITHOUT})
    told = []
    chaos.on_stop = lambda: told.append([e["text"] for e in events.recent()])
    looks(sup, FIVE_MINUTES)
    assert len(told) == 1 and len(told[0]) == 1 and "us-west-2a-n1 is being restarted" in told[0][0]


def test_the_panels_log_says_when_a_node_was_first_seen_without_them_and_when_it_was_restarted(caplog):
    """The stage keeps a dozen events, and says nothing while the node waits. The log keeps both lines, for whoever
    asks later why a node restarted, or why one that needs it has not been."""
    sup, _, _, _, _, _ = watching({"us-west-2a-n1": WITHOUT})
    sup.tick()
    assert [r.getMessage() for r in caplog.records] == [
        "us-west-2a-n1 has been up 900 s and has no zone configurations from the cluster; it gets a new process once "
        "the cluster has been whole and left alone for five minutes"]
    looks(sup, FIVE_MINUTES - 1)
    assert [r.getMessage() for r in caplog.records][1:] == [
        "us-west-2a-n1 is being restarted: it runs without the cluster's zone configurations"]


def test_a_node_without_them_is_noted_in_the_log_while_the_cluster_is_not_left_alone(caplog):
    """A node somebody isolated and forgot, on an instance many people share, holds every restart off for as long
    as it stays that way. The log is then the only place that says a node needs one."""
    sup, _, chaos, _, readings, _ = watching({"us-west-2a-n1": WITHOUT})
    chaos.quiet = False
    assert looks(sup, 3 * FIVE_MINUTES) == []
    assert len(caplog.records) == 1 and "us-west-2a-n1 has been up 900 s" in caplog.records[0].getMessage()
    readings.nodes["us-west-2a-n1"] = HAS_THEM
    sup.tick()
    readings.nodes["us-west-2a-n1"] = WITHOUT  # a new process that did not get them either
    looks(sup, 3)
    assert len(caplog.records) == 2


def test_a_node_that_has_them_again_starts_its_wait_from_nothing():
    sup, _, _, _, readings, _ = watching({"us-west-2a-n1": WITHOUT})
    looks(sup, FIVE_MINUTES - 1)
    readings.nodes["us-west-2a-n1"] = HAS_THEM
    sup.tick()
    readings.nodes["us-west-2a-n1"] = WITHOUT
    assert looks(sup, FIVE_MINUTES - 1) == []
    assert sup.tick() == ["us-west-2a-n1"]


def test_a_node_that_only_just_started_is_given_five_minutes_first():
    """Every node is without them until its first read is through, which takes seconds on a healthy cluster."""
    sup, _, _, _, readings, _ = watching({"us-west-2a-n1": dict(WITHOUT, uptime_s=299.0)})
    assert looks(sup, 3 * FIVE_MINUTES) == []
    readings.nodes["us-west-2a-n1"] = dict(WITHOUT, uptime_s=300.0)
    assert looks(sup, FIVE_MINUTES - 1) == []
    assert sup.tick() == ["us-west-2a-n1"]


@pytest.mark.parametrize("behind_s", [880.0, 960.0])
def test_a_node_that_got_them_once_is_left_alone_however_far_behind_it_is(behind_s):
    """One that was cut off reports the length of the cut until it has caught up, and catches up by itself. Its
    uptime is sampled every ten seconds while the other number is exact, so a node that got them in its first
    seconds and nothing since can read a little further behind than it has been up: a minute's slack covers that."""
    sup, _, _, _, _, _ = watching({"us-west-2a-n1": {"settings_behind_s": behind_s, "uptime_s": 900.0}})
    assert looks(sup, 3 * FIVE_MINUTES) == []


def test_a_node_further_behind_than_it_has_been_up_never_got_them():
    sup, _, _, _, _, _ = watching({"us-west-2a-n1": {"settings_behind_s": 960.1, "uptime_s": 900.0}})
    assert looks(sup, FIVE_MINUTES) == ["us-west-2a-n1"]


def chaos_applied(chaos, around, on):
    chaos.quiet = not on


def operation_running(chaos, around, on):
    around["busy"] = "decommission" if on else None


def scenario_step_running(chaos, around, on):
    around["scenario"] = {"id": "region-outage", "step": 2, "busy": True} if on else None


def a_node_not_live(chaos, around, on):
    around["live"] = {n.name for n in TOPO.nodes} - ({"us-east-2a-n1"} if on else set())


def the_node_itself_not_live(chaos, around, on):
    around["live"] = {n.name for n in TOPO.nodes} - ({"us-west-2a-n1"} if on else set())


def nobody_answers_for_the_cluster(chaos, around, on):
    around["live"] = set() if on else {n.name for n in TOPO.nodes}


@pytest.mark.parametrize("disturb", [chaos_applied, operation_running, scenario_step_running, a_node_not_live,
                                     the_node_itself_not_live, nobody_answers_for_the_cluster])
def test_the_wait_starts_again_when_something_is_done_to_the_cluster(disturb):
    """A restart on top of chaos, of a cluster operation or of a scenario step would be one more failure nobody
    asked for; and a node that was cut off needs time to catch up once the cluster is whole. A cluster that does
    not count every node as live is not whole either, whatever the containers say: after a laptop slept through
    hours, nodes run and cannot find each other, none has zone configurations, and a restart is not what they need."""
    sup, _, chaos, _, _, around = watching({"us-west-2a-n1": WITHOUT})
    looks(sup, FIVE_MINUTES - 1)
    disturb(chaos, around, True)
    assert looks(sup, 3 * FIVE_MINUTES) == []  # however long it lasts
    disturb(chaos, around, False)
    assert looks(sup, FIVE_MINUTES - 1) == []
    assert sup.tick() == ["us-west-2a-n1"]


def test_a_scenario_holds_it_off_while_it_moves_and_not_once_it_is_left_open():
    """Somebody walking through a scenario presses Next every minute or two. A scenario left open at a step for
    days, on an instance many people share, must not keep a broken node broken."""
    sup, _, _, _, _, around = watching({"us-west-2a-n1": WITHOUT})
    for step in range(4):
        around["scenario"] = {"id": "region-outage", "step": step, "busy": False}
        assert looks(sup, FIVE_MINUTES - 1) == []
    assert sup.tick() == ["us-west-2a-n1"]  # five minutes after the last step, with the scenario still open


def test_nothing_is_counted_without_a_new_poll():
    """A poller that hangs would otherwise have one old reading counted sixty times."""
    sup, _, _, _, readings, _ = watching({"us-west-2a-n1": WITHOUT})
    looks(sup, FIVE_MINUTES - 1)
    readings.moving = False
    assert looks(sup, 3 * FIVE_MINUTES) == []
    readings.moving = True
    assert sup.tick() == ["us-west-2a-n1"]


def test_a_node_that_missed_a_poll_keeps_its_wait_and_is_not_restarted_on_an_old_reading():
    sup, _, _, _, readings, _ = watching({"us-west-2a-n1": WITHOUT})
    looks(sup, FIVE_MINUTES - 1)
    del readings.nodes["us-west-2a-n1"]  # its status page timed out
    assert looks(sup, 10) == []
    readings.nodes["us-west-2a-n1"] = WITHOUT
    assert sup.tick() == ["us-west-2a-n1"]


def test_several_such_nodes_are_restarted_one_at_a_time_five_minutes_apart():
    sup, _, _, _, readings, _ = watching({"us-west-2a-n1": WITHOUT, "us-west-2b-n2": WITHOUT})
    assert looks(sup, FIVE_MINUTES) == ["us-west-2a-n1"]
    readings.nodes["us-west-2a-n1"] = dict(HAS_THEM, uptime_s=20.0)
    assert looks(sup, FIVE_MINUTES - 1) == []
    assert sup.tick() == ["us-west-2b-n2"]


def test_a_node_two_restarts_did_not_cure_is_left_alone_for_an_hour_with_one_warning():
    now = [0.0]
    sup, _, chaos, events, _, _ = watching({"us-west-2a-n1": WITHOUT, "us-west-2b-n2": HAS_THEM}, clock=lambda: now[0])

    def five_minutes():
        out = []
        for _ in range(FIVE_MINUTES):
            now[0] += 5.0
            out += sup.tick()
        return out

    assert five_minutes() == ["us-west-2a-n1"] and five_minutes() == ["us-west-2a-n1"]
    assert five_minutes() + five_minutes() + five_minutes() == [] and len(chaos.restarted) == 2
    warnings = [e for e in events.recent() if "still without" in e["text"]]
    assert len(warnings) == 1 and warnings[0]["level"] == "warn" and "us-west-2a-n1" in warnings[0]["text"]
    now[0] += 3600.0
    assert five_minutes() == ["us-west-2a-n1"]  # an hour on it is tried again


def test_a_node_past_its_two_restarts_does_not_hold_up_another():
    now = [0.0]
    sup, _, _, _, readings, _ = watching({"us-east-1a-n1": WITHOUT}, clock=lambda: now[0])
    assert looks(sup, 2 * FIVE_MINUTES) == ["us-east-1a-n1", "us-east-1a-n1"]
    readings.nodes["us-west-2a-n1"] = WITHOUT
    assert looks(sup, FIVE_MINUTES) == ["us-west-2a-n1"]


def test_a_restart_that_chaos_refused_is_neither_announced_nor_counted():
    """Chaos landed between the look and the restart. The node is asked about again once that is over."""
    sup, _, chaos, events, _, _ = watching({"us-west-2a-n1": WITHOUT})
    chaos.refuses = True
    assert looks(sup, FIVE_MINUTES) == [] and chaos.restarted == ["us-west-2a-n1"] and events.recent() == []
    chaos.refuses = False
    assert looks(sup, 2 * FIVE_MINUTES) == ["us-west-2a-n1", "us-west-2a-n1"]  # both of its two an hour are left


def test_a_restart_that_could_not_look_at_the_cluster_is_neither_announced_nor_counted(caplog):
    """The listing of the nodes timed out before anything was asked of this one. Nothing happened to it, so the
    stage is told nothing and none of its two tries an hour is used up."""
    sup, docker, chaos, events, _, _ = watching({"us-west-2a-n1": WITHOUT})
    chaos.cannot_look = DockerError("docker ps timed out after 30s")
    assert looks(sup, 3 * FIVE_MINUTES) == [] and len(chaos.restarted) == 3
    assert events.recent() == [] and docker.started == []
    assert sum("docker ps timed out" in r.getMessage() for r in caplog.records) == 3
    chaos.cannot_look = None
    assert looks(sup, 2 * FIVE_MINUTES) == ["us-west-2a-n1", "us-west-2a-n1"]


def test_while_a_restart_is_being_seen_through_no_other_node_is_restarted():
    sup, _, chaos, _, _, _ = watching({"us-west-2a-n1": WITHOUT, "us-west-2b-n2": WITHOUT})
    chaos.fails_once_announced = chaos.revive_error = DockerError("docker ps timed out after 30s")
    looks(sup, 3 * FIVE_MINUTES)
    assert chaos.restarted == ["us-west-2a-n1"]


def test_a_restart_that_failed_once_the_node_was_running_owes_only_its_shaping(caplog):
    """The node started, and the listing its latency shaping needs then timed out. Nothing was down, so the stage
    is told nothing more; the shaping is asked for again until it goes through, and each failure is logged once."""
    sup, docker, chaos, events, _, _ = watching({"us-west-2a-n1": WITHOUT})
    chaos.fails_once_announced = chaos.revive_error = DockerError("docker ps timed out after 30s")
    looks(sup, FIVE_MINUTES + 3)
    assert chaos.revived == []
    chaos.fails_once_announced = chaos.revive_error = None
    assert looks(sup, 3) == [] and chaos.revived == ["us-west-2a-n1"] and docker.started == []
    assert [e["level"] for e in events.recent()] == ["warn"]
    assert sum("docker ps timed out" in r.getMessage() for r in caplog.records) == 1


def test_a_restart_whose_container_is_gone_is_forgotten_and_the_runtime_is_not_asked_about_it():
    """A rebuild or a removed node took the container away while the restart still owed the node its shaping."""
    sup, docker, chaos, _, _, _ = watching({"us-west-2a-n1": WITHOUT})
    chaos.fails_once_announced = chaos.revive_error = DockerError("docker ps timed out after 30s")
    looks(sup, FIVE_MINUTES + 1)
    docker.gone.add("us-west-2a-n1")
    looks(sup, 2)
    docker.gone.clear()
    chaos.revive_error = None
    looks(sup, 3)
    assert chaos.revived == []


def test_chaos_that_came_and_went_between_two_looks_starts_the_wait_again():
    """A node crashed and recovered within five seconds: at the next look every container runs again, and the
    cluster has still not been left alone."""
    sup, _, chaos, _, _, _ = watching({"us-west-2a-n1": WITHOUT})
    looks(sup, FIVE_MINUTES - 1)
    chaos.last_action_at = 17.0
    assert looks(sup, FIVE_MINUTES - 1) == []
    assert sup.tick() == ["us-west-2a-n1"]


def test_a_node_brought_back_after_a_fatal_error_starts_every_wait_again():
    sup, docker, _, _, _, _ = watching({"us-west-2a-n1": WITHOUT})
    looks(sup, FIVE_MINUTES - 1)
    docker.exits["us-east-1b-n2"] = 7
    assert sup.tick() == ["us-east-1b-n2"]
    assert looks(sup, FIVE_MINUTES - 1) == []
    assert sup.tick() == ["us-west-2a-n1"]


def test_every_wait_starts_again_also_when_shaping_the_node_brought_back_failed():
    sup, docker, chaos, _, _, _ = watching({"us-west-2a-n1": WITHOUT})
    looks(sup, FIVE_MINUTES - 1)
    docker.exits["us-east-1b-n2"] = 7
    chaos.reapply_error = DockerError("docker ps timed out after 30s")
    with pytest.raises(DockerError):
        sup.tick()
    chaos.reapply_error = None
    assert looks(sup, FIVE_MINUTES - 1) == []
    assert sup.tick() == ["us-west-2a-n1"]


def test_a_supervisor_that_is_given_no_readings_restarts_none_for_this():
    docker, chaos = FakeDocker({}), FakeChaos()
    sup = Supervisor(docker, type("P", (), {"topology": TOPO})(), chaos, Events(), clock=lambda: 0.0,
                     live=lambda: {n.name for n in TOPO.nodes})
    assert looks(sup, 3 * FIVE_MINUTES) == [] and chaos.restarted == []


def test_a_node_is_never_restarted_on_a_reading_it_no_longer_gives():
    now = [0.0]
    sup, _, _, _, readings, _ = watching({"us-west-2a-n1": WITHOUT}, clock=lambda: now[0])
    assert looks(sup, 3 * FIVE_MINUTES) == ["us-west-2a-n1"] * 2  # its wait is over and its two tries are used up
    del readings.nodes["us-west-2a-n1"]
    now[0] = 3601.0  # the hour is over, and the node has stopped answering
    assert looks(sup, FIVE_MINUTES) == []
    readings.nodes["us-west-2a-n1"] = WITHOUT
    assert sup.tick() == ["us-west-2a-n1"]


def test_a_supervisor_that_is_not_told_which_nodes_are_live_restarts_none_for_this():
    docker, chaos, readings = FakeDocker({}), FakeChaos(), Readings({"us-west-2a-n1": WITHOUT})
    sup = Supervisor(docker, type("P", (), {"topology": TOPO})(), chaos, Events(), clock=lambda: 0.0, health=readings)
    assert looks(sup, 3 * FIVE_MINUTES) == [] and chaos.restarted == []



# -- seeing a restart through, with the real Chaos over a container runtime that misbehaves --

X = "us-west-2a-n1"
A_MINUTE = 12  # looks


class Runtime:
    """The container runtime: every node runs on the cluster's network until it is told otherwise."""
    def __init__(self):
        self.up = {n.name: True for n in TOPO.nodes}
        self.calls, self.stop_errors, self.start_errors, self.gone = [], [], [], set()

    def list_nodes(self):
        return [ContainerInfo(name, name, up, "running" if up else "exited", {}, {"crdb-chaos": "10.77.0.1"},
                              exit_code=None if up else 0) for name, up in self.up.items() if name not in self.gone]

    def stop(self, name, grace=20):
        self.calls.append(("stop", name))
        if self.stop_errors:
            raise self.stop_errors.pop(0)
        self.up[name] = False

    def start(self, name):
        self.calls.append(("start", name))
        if self.start_errors:
            raise self.start_errors.pop(0)
        self.up[name] = True

    def kill(self, name, signal):
        self.calls.append(("kill", name))
        self.up[name] = False


class Shaping:
    def __init__(self):
        self.applied = []

    def apply(self, node, topo, *, scale, brownout, isolated):
        self.applied.append(node.name)


def guarded(tmp_path, nodes):
    runtime, shaping, events = Runtime(), Shaping(), Events()
    prov = type("P", (), {"topology": TOPO})()
    chaos = Chaos(runtime, prov, shaping, Store(tmp_path), network="crdb-chaos")
    sup = Supervisor(runtime, prov, chaos, events, clock=lambda: 0.0, health=Readings(nodes),
                     live=lambda: {n.name for n in TOPO.nodes})
    return sup, runtime, chaos, events, shaping


SLOW_START = "docker start timed out after 60s"


def test_a_restart_gives_the_node_a_new_process_and_its_shaping(tmp_path):
    sup, runtime, _, events, shaping = guarded(tmp_path, {X: WITHOUT})
    assert looks(sup, FIVE_MINUTES) == [X]
    assert looks(sup, 3) == []  # it runs and has its shaping: nothing more is asked of the runtime
    assert runtime.calls == [("stop", X), ("start", X)] and shaping.applied == [X]
    assert [e["level"] for e in events.recent()] == ["warn"]


def test_a_node_the_runtime_stopped_late_is_started_again(tmp_path, caplog):
    """The stop timed out here while the runtime went on with it. The start that followed found the node still
    running and did nothing, and then the stop went through: the node is down, cleanly, which nothing else acts on.
    The same goes for a new process that does not stay up. So a restart is looked after for a minute."""
    sup, runtime, _, events, shaping = guarded(tmp_path, {X: WITHOUT})
    runtime.stop_errors = [DockerError("docker stop timed out after 50s")]
    assert looks(sup, FIVE_MINUTES) == [X] and runtime.up[X]
    assert looks(sup, A_MINUTE - 1) == []
    runtime.up[X] = False
    assert sup.tick() == [X] and runtime.up[X]
    assert runtime.calls == [("stop", X), ("start", X), ("start", X)] and shaping.applied == [X, X]
    assert "us-west-2a-n1 was not running after its restart and was started again" in [r.getMessage() for r in caplog.records]
    assert [e["level"] for e in events.recent()] == ["warn"]  # down for one look: the stage is told nothing more


def test_a_node_that_does_not_stay_up_is_started_five_times_and_then_left(tmp_path, caplog):
    """Its new process ends within seconds, every time. Starting it every five seconds for ever would help nobody:
    after five starts the stage is told, and the node is left for its logs to explain."""
    sup, runtime, _, events, _ = guarded(tmp_path, {X: WITHOUT})
    looks(sup, FIVE_MINUTES)
    for _ in range(12):
        runtime.up[X] = False  # it ended again
        sup.tick()
    assert runtime.calls.count(("start", X)) == 1 + 5 and not runtime.up[X]
    said = events.recent()
    assert [e["level"] for e in said] == ["warn", "bad"]
    assert "us-west-2a-n1 does not stay up after its restart" in said[1]["text"] and "Recover" in said[1]["text"]
    assert sum("us-west-2a-n1 does not stay up" in r.getMessage() for r in caplog.records) == 1


def test_a_node_somebody_stopped_meanwhile_is_theirs_and_nothing_is_said_about_it(tmp_path):
    sup, runtime, chaos, events, _ = guarded(tmp_path, {X: WITHOUT})
    looks(sup, FIVE_MINUTES)
    for _ in range(5):
        runtime.up[X] = False  # its process ended five times, which is as often as it is started
        sup.tick()
    chaos.act("stop", "node", X)
    assert looks(sup, 3) == [] and not runtime.up[X]
    assert [e["level"] for e in events.recent()] == ["warn"]  # the restart, and no word of a node that does not stay up


def test_a_minute_after_its_restart_a_node_is_nobodys_business_again(tmp_path):
    """One that stops later was stopped by something else: a crash, or somebody outside the panel."""
    sup, runtime, _, _, _ = guarded(tmp_path, {X: WITHOUT})
    looks(sup, FIVE_MINUTES + A_MINUTE)
    runtime.up[X] = False
    assert looks(sup, 5) == [] and runtime.calls == [("stop", X), ("start", X)]


def test_a_node_that_did_not_start_again_is_started_at_the_looks_that_follow(tmp_path, caplog):
    """The control plane stopped it, so nobody else will start it: its exit was not a fatal one, and a cluster with
    a node down is never restarted for zone configurations, so nothing else would ever come by."""
    sup, runtime, _, events, shaping = guarded(tmp_path, {X: WITHOUT})
    runtime.start_errors = [DockerError(SLOW_START)] * 4  # the restart's own, and at three more looks
    assert looks(sup, FIVE_MINUTES + 3) == [] and not runtime.up[X]
    assert sup.tick() == [X] and runtime.up[X]
    assert shaping.applied == [X]  # its latency shaping comes back with it
    said = events.recent()
    assert [e["level"] for e in said] == ["warn", "bad", "good"]
    assert "us-west-2a-n1 did not start again" in said[1]["text"] and "us-west-2a-n1 is running again" in said[2]["text"]
    assert sum(SLOW_START in r.getMessage() for r in caplog.records) == 1  # one failure, logged once
    assert looks(sup, A_MINUTE + 3) == [] and runtime.calls.count(("start", X)) == 5
    assert shaping.applied == [X]  # once, not at every look


def test_a_node_that_ran_again_and_then_would_not_start_is_spoken_of_again(tmp_path, caplog):
    sup, runtime, _, events, _ = guarded(tmp_path, {X: WITHOUT})
    runtime.start_errors = [DockerError(SLOW_START)] * 2  # the restart's own, and at the next look
    assert looks(sup, FIVE_MINUTES + 2) == [X] and runtime.up[X]
    runtime.up[X] = False  # its process ended, and the runtime is slow again
    runtime.start_errors = [DockerError(SLOW_START)]
    assert sup.tick() == [] and not runtime.up[X]
    assert [e["level"] for e in events.recent()] == ["warn", "bad", "good", "bad"]
    assert sum(SLOW_START in r.getMessage() for r in caplog.records) == 2  # each time it began to fail, once


def test_a_restart_that_left_the_node_stopped_is_one_of_its_two_tries(tmp_path):
    sup, runtime, _, _, _ = guarded(tmp_path, {X: WITHOUT})
    runtime.start_errors = [DockerError(SLOW_START)]
    assert looks(sup, FIVE_MINUTES + 1) == [X]  # the look after the restart starts it
    assert looks(sup, 4 * FIVE_MINUTES) == [X] and runtime.calls.count(("stop", X)) == 2


def test_a_node_it_could_not_start_is_left_to_whoever_acts_on_the_cluster_next(tmp_path, caplog):
    """After somebody's action the nodes that are down are down by their choice, as far as the supervisor can tell.
    The stage had been told that it keeps trying, so it is told that it no longer does."""
    sup, runtime, chaos, events, _ = guarded(tmp_path, {X: WITHOUT})
    runtime.start_errors = [DockerError(SLOW_START)] * 3
    looks(sup, FIVE_MINUTES + 2)
    chaos.act("brownout", "node", "us-east-1a-n1")
    chaos.act("recover", "node", "us-east-1a-n1")
    starts = runtime.calls.count(("start", X))
    assert looks(sup, 3 * FIVE_MINUTES) == [] and runtime.calls.count(("start", X)) == starts and not runtime.up[X]
    said = events.recent()
    assert [e["level"] for e in said] == ["warn", "bad", "warn"]
    assert "us-west-2a-n1 is left stopped" in said[2]["text"] and "Recover" in said[2]["text"]
    assert any("us-west-2a-n1 is left stopped" in r.getMessage() for r in caplog.records)


def test_a_node_owed_its_start_is_not_started_while_somebody_takes_its_region_down(tmp_path):
    """An action skips a node that is not running and says it took the region down. A start that slipped in
    while the action was at work on the next node would leave that region with a node up."""
    sup, runtime, chaos, events, _ = guarded(tmp_path, {X: WITHOUT})
    runtime.start_errors = [DockerError(SLOW_START)] * 2
    looks(sup, FIVE_MINUTES + 1)
    at_work, go_on, plain_kill = threading.Event(), threading.Event(), runtime.kill

    def kill(name, signal):
        at_work.set()
        go_on.wait(5)
        plain_kill(name, signal)
    runtime.kill = kill
    outage = threading.Thread(target=lambda: chaos.act("outage", "region", "us-west-2", confirm=True))
    outage.start()
    assert at_work.wait(5)
    starts = runtime.calls.count(("start", X))
    look = threading.Thread(target=sup.tick)
    look.start()
    look.join(0.3)  # the look waits for the action to end
    assert runtime.calls.count(("start", X)) == starts
    go_on.set()
    outage.join(5)
    look.join(5)
    assert not outage.is_alive() and not look.is_alive()
    assert runtime.calls.count(("start", X)) == starts and not runtime.up[X] and not runtime.up["us-west-2b-n2"]
    assert [e["level"] for e in events.recent()] == ["warn", "bad", "warn"]  # that look says the node is left stopped


def test_a_node_it_could_not_start_is_forgotten_when_its_container_is_gone(tmp_path):
    sup, runtime, _, events, _ = guarded(tmp_path, {X: WITHOUT})
    runtime.start_errors = [DockerError(SLOW_START)] * 50
    looks(sup, FIVE_MINUTES + 2)
    runtime.gone.add(X)  # a rebuild or a removed node took the container away
    looks(sup, 3)
    runtime.gone.clear()
    looks(sup, 3)
    assert len(runtime.start_errors) == 47  # the restart's own and two more while it was there and owed, none since
    assert [e["level"] for e in events.recent()] == ["warn", "bad"]
