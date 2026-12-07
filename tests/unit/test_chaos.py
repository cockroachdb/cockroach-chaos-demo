from pathlib import Path
from types import SimpleNamespace

import pytest

from controlplane.catalog import load_catalog
from controlplane.chaos import Chaos, ChaosError
from controlplane.docker_ops import ContainerInfo, DockerError
from controlplane.guard import predict_unavailable
from controlplane.netem import Brownout
from controlplane.store import Store
from controlplane.topology import load_preset

ROOT = Path(__file__).resolve().parents[2]
CAT = load_catalog(ROOT / "catalog" / "regions.yaml")
KW = dict(default_version="v26.3.2", subnet="10.77.0.0/16", max_nodes=15)
AWS = load_preset(ROOT / "presets", "aws", CAT, **KW)
SMALL = load_preset(ROOT / "presets", "small", CAT, **KW)
EAST = [n.name for n in AWS.nodes if n.region == "us-east-1"]


class FakeDocker:
    def __init__(self, topo):
        self.state = {n.name: {"running": True, "attached": True} for n in topo.nodes}
        self.calls = []

    def list_nodes(self):
        return [ContainerInfo(name, name, s["running"], "running" if s["running"] else "exited", {},
                              {"crdb-chaos": "10.77.0.1"} if s["attached"] else {}) for name, s in self.state.items()]

    def kill(self, name, signal):
        self.calls.append(("kill", name))
        if not self.state[name]["running"]:
            raise DockerError("not running")
        self.state[name]["running"] = False

    def stop(self, name, grace=20):
        self.calls.append(("stop", name))
        self.state[name]["running"] = False

    def start(self, name):
        self.calls.append(("start", name))
        self.state[name]["running"] = True

    def network_disconnect(self, network, name):
        self.calls.append(("disconnect", name, network))
        self.state[name]["attached"] = False

    def network_connect(self, network, name, ip):
        self.calls.append(("connect", name, network, ip))
        self.state[name]["attached"] = True


class FakeNetem:
    def __init__(self, fail=False):
        self.applied, self.fail = [], fail

    def apply(self, node, topo, *, scale, brownout, isolated):
        if self.fail:
            raise DockerError("netem unavailable")
        self.applied.append((node.name, scale, brownout, isolated))


def make(tmp_path, topo=AWS, netem=None):
    docker = FakeDocker(topo)
    netem = netem or FakeNetem()
    chaos = Chaos(docker, SimpleNamespace(topology=topo), netem, Store(tmp_path), network="crdb-chaos")
    return chaos, docker, netem


def test_region_outage_kills_every_node_in_the_region(tmp_path):
    chaos, docker, _ = make(tmp_path)
    result = chaos.act("crash", "region", "us-east-1", confirm=True)
    assert [c[1] for c in docker.calls if c[0] == "kill"] == EAST
    assert result["ok"] is True and result["targets"] == EAST


def test_partition_and_heal_keep_the_static_ip_and_reapply_shaping(tmp_path):
    chaos, docker, netem = make(tmp_path)
    chaos.act("partition", "node", "us-east-1a-n1", confirm=True)
    assert ("disconnect", "us-east-1a-n1", "crdb-chaos") in docker.calls
    chaos.act("recover", "node", "us-east-1a-n1")
    assert ("connect", "us-east-1a-n1", "crdb-chaos", "10.77.1.11") in docker.calls
    assert netem.applied[-1][0] == "us-east-1a-n1"


def test_brownout_and_isolation_are_tracked_and_recover_clears_them(tmp_path):
    chaos, _, netem = make(tmp_path)
    chaos.act("brownout", "zone", "us-west-2a", delay_ms=500, loss_pct=1.0)
    assert chaos.flags_for("us-west-2a-n1")["brownout"] == {"delay_ms": 500, "jitter_ms": 166, "loss_pct": 1.0}
    assert netem.applied[-1][2] == Brownout(500, 166, 1.0)
    chaos.act("isolate", "region", "eu-west-1", confirm=True)
    assert chaos.flags_for("eu-west-1a-n1")["isolated"] is True
    chaos.recover_all()
    assert chaos.flags_for("us-west-2a-n1") == {"brownout": None, "isolated": False}
    assert chaos.flags_for("eu-west-1a-n1")["isolated"] is False


def test_recover_starts_stopped_nodes_and_reconnects_detached_ones(tmp_path):
    chaos, docker, _ = make(tmp_path)
    docker.state["us-east-1a-n1"]["running"] = False
    docker.state["us-east-1b-n2"]["attached"] = False
    chaos.act("recover", "region", "us-east-1")
    assert ("start", "us-east-1a-n1") in docker.calls
    assert ("connect", "us-east-1b-n2", "crdb-chaos", "10.77.1.12") in docker.calls


def test_unknown_targets_and_actions_are_rejected(tmp_path):
    chaos, _, _ = make(tmp_path)
    with pytest.raises(ChaosError, match="no node"):
        chaos.act("crash", "node", "mars-1a-n1")
    with pytest.raises(ChaosError, match="unknown action"):
        chaos.act("explode", "node", "us-east-1a-n1")
    with pytest.raises(ChaosError, match="no cluster"):
        Chaos(FakeDocker(AWS), SimpleNamespace(topology=None), FakeNetem(), Store(tmp_path), network="n").act("crash", "all", "")


def test_actions_that_exceed_the_survival_goal_need_confirmation(tmp_path):
    chaos, docker, _ = make(tmp_path)
    chaos.act("crash", "region", "us-east-1", confirm=True)
    result = chaos.act("crash", "region", "us-west-2")
    assert result["ok"] is False and "REGION survival" in result["warning"]
    assert not [c for c in docker.calls if c == ("kill", "us-west-2a-n1")]
    assert chaos.act("crash", "region", "us-west-2", confirm=True)["ok"] is True


def test_latency_setting_is_persisted_and_applied_to_every_running_node(tmp_path):
    chaos, docker, netem = make(tmp_path)
    docker.state["us-east-1a-n1"]["running"] = False
    chaos.set_latency("off")
    assert chaos.latency_setting() == "off"
    assert {a[0] for a in netem.applied} == {n.name for n in AWS.nodes} - {"us-east-1a-n1"}
    assert all(a[1] is None for a in netem.applied)
    assert Store(tmp_path).get("latency") == "off"


def test_shaping_failures_become_warnings_not_errors(tmp_path):
    chaos, _, _ = make(tmp_path, netem=FakeNetem(fail=True))
    result = chaos.act("brownout", "node", "us-east-1a-n1")
    assert result["ok"] is True and "netem unavailable" in result["warnings"][0]


@pytest.mark.parametrize("topo, down, warns", [
    (AWS, set(EAST), False),
    (AWS, set(EAST) | {"us-west-2a-n1"}, True),
    (AWS, {"us-east-1a-n1", "us-west-2a-n1"}, False),
    (AWS, set(EAST) | {"us-west-2a-n1", "us-west-2b-n2", "us-west-2c-n3"}, True),
    (SMALL, {"us-east-1a-n1"}, False),
    (SMALL, {"us-east-1a-n1", "us-west-2a-n1"}, True),
])
def test_survival_guard(topo, down, warns):
    assert (predict_unavailable(topo, down) is not None) is warns


def test_forget_drops_flags_for_removed_nodes(tmp_path):
    chaos, _, _ = make(tmp_path)
    chaos.act("brownout", "node", "us-east-1a-n1")
    chaos.forget(["us-east-1a-n1"])
    assert chaos.flags() == {}


def test_disruptive_actions_notify_listeners(tmp_path):
    chaos, _, _ = make(tmp_path)
    hits = []
    chaos.on_disrupt.append(lambda: hits.append(1))
    chaos.act("brownout", "node", "us-east-1a-n1")
    chaos.act("crash", "node", "us-east-1a-n1")
    assert hits == [1]


def test_latency_setting_must_be_off_realistic_or_a_sane_multiplier(tmp_path):
    from controlplane.chaos import ChaosError
    chaos, _, _ = make(tmp_path)
    for bad in ("fast", "0", "50"):
        with pytest.raises(ChaosError):
            chaos.set_latency(bad)
    chaos.set_latency("0.5")
    assert chaos.latency_setting() == "0.5"


def test_region_goal_guard_counts_partial_losses_across_regions():
    # two primary nodes plus one elsewhere can hold 3 of a range's 5 replicas
    assert predict_unavailable(AWS, {"us-east-1a-n1", "us-east-1b-n2", "eu-west-1a-n1"}) is not None
    assert predict_unavailable(AWS, {"us-east-1a-n1", "eu-west-1a-n1"}) is None


def test_disruptive_chaos_waits_for_running_operations(tmp_path):
    from controlplane.chaos import ChaosError
    chaos, docker, _ = make(tmp_path)
    chaos._busy = lambda: "decommission"
    with pytest.raises(ChaosError, match="decommission"):
        chaos.act("crash", "node", "us-east-1a-n1")
    chaos.act("recover", "node", "us-east-1a-n1")  # recovery is always allowed


def test_flags_are_readable_while_an_action_holds_the_lock(tmp_path):
    import threading
    chaos, _, _ = make(tmp_path)
    with chaos._lock:
        out = []
        t = threading.Thread(target=lambda: out.append(chaos.flags()))
        t.start()
        t.join(timeout=2)
        assert out == [{}]


def test_runtime_failures_become_chaos_errors(tmp_path):
    from controlplane.chaos import ChaosError
    chaos, docker, _ = make(tmp_path)
    def boom(*a, **k):
        raise DockerError("no such container")
    docker.kill = boom
    with pytest.raises(ChaosError, match="no such container"):
        chaos.act("crash", "node", "us-east-1a-n1")


def test_reapply_reshapes_only_the_named_nodes(tmp_path):
    chaos, _, netem = make(tmp_path)
    netem.applied.clear()
    chaos.reapply(["us-east-1a-n1"])
    assert [a[0] for a in netem.applied] == ["us-east-1a-n1"]


def test_zone_survival_guard_on_a_single_region():
    one = load_preset(ROOT / "presets", "aws", CAT, model="single-region", **KW)
    zone_a = {n.name for n in one.nodes if n.zone.endswith("a")}
    assert predict_unavailable(one, zone_a) is None                      # one zone down: fine
    assert predict_unavailable(one, {n.name for n in one.nodes[:2]}) is not None  # two of three: not fine


# -- for the supervisor: is the cluster left alone, and a restart that never collides with chaos --

@pytest.mark.parametrize("disturb", [
    lambda chaos, docker: docker.state["us-east-1a-n1"].update(running=False),
    lambda chaos, docker: docker.state["us-east-1a-n1"].update(attached=False),
    lambda chaos, docker: docker.state.pop("us-east-1a-n1"),
    lambda chaos, docker: chaos.act("brownout", "node", "us-east-1a-n1"),
    lambda chaos, docker: chaos.act("isolate", "node", "us-east-1a-n1", confirm=True),
], ids=["a node stopped", "a node cut off", "a container gone", "a brownout", "a node isolated"])
def test_a_cluster_is_undisturbed_only_when_every_node_runs_on_the_network_with_nothing_applied(tmp_path, disturb):
    chaos, docker, _ = make(tmp_path)
    assert chaos.undisturbed() is True
    disturb(chaos, docker)
    assert chaos.undisturbed() is False


def test_restart_gives_one_node_a_new_process_and_its_shaping_back(tmp_path):
    chaos, docker, netem = make(tmp_path)
    netem.applied.clear()
    assert chaos.restart("us-west-2a-n1") == []  # no warnings
    assert docker.calls == [("stop", "us-west-2a-n1"), ("start", "us-west-2a-n1")]
    assert [a[0] for a in netem.applied] == ["us-west-2a-n1"]


def test_restart_says_so_once_it_is_certain_and_before_the_node_is_touched(tmp_path):
    """The supervisor tells the stage through this, so the reason is there before the node drops out."""
    chaos, docker, _ = make(tmp_path)
    chaos.restart("us-west-2a-n1", lambda: docker.calls.append("announced"))
    assert docker.calls == ["announced", ("stop", "us-west-2a-n1"), ("start", "us-west-2a-n1")]


def test_restart_is_refused_while_chaos_or_an_operation_has_the_cluster(tmp_path):
    """The supervisor asks for a restart on its own. It must never add to what somebody asked for, or bring back a
    node they took down: the answer is None, nothing is touched and nothing is announced."""
    chaos, docker, _ = make(tmp_path)
    announce = lambda: docker.calls.append("announced")  # noqa: E731
    chaos.act("stop", "node", "us-east-1a-n1")
    docker.calls.clear()
    assert chaos.restart("us-west-2a-n1", announce) is None and docker.calls == []
    chaos.act("recover", "all", "")
    docker.calls.clear()
    chaos._busy = lambda: "decommission"
    assert chaos.restart("us-west-2a-n1", announce) is None and docker.calls == []
    chaos._busy = lambda: None
    assert chaos.restart("no-such-node", announce) is None and docker.calls == []


def test_a_restart_that_cannot_look_at_the_cluster_touches_and_announces_nothing(tmp_path):
    chaos, docker, _ = make(tmp_path)

    def list_nodes():
        raise DockerError("docker ps timed out after 30s")
    docker.list_nodes = list_nodes
    with pytest.raises(DockerError, match="docker ps timed out"):
        chaos.restart("us-west-2a-n1", lambda: docker.calls.append("announced"))
    assert docker.calls == []


def test_no_chaos_action_lands_in_the_middle_of_a_restart(tmp_path):
    import threading
    chaos, docker, _ = make(tmp_path)
    got_in, plain_stop = [], docker.stop

    def stop(name, grace=20):
        plain_stop(name, grace)
        t = threading.Thread(target=lambda: got_in.append(chaos._lock.acquire(timeout=0.2)))
        t.start()
        t.join()
    docker.stop = stop
    chaos.restart("us-west-2a-n1")
    assert got_in == [False]


def test_a_restart_whose_stop_failed_still_starts_and_shapes_the_node(tmp_path):
    """A stop that timed out may have stopped the node all the same, and nobody asked for this node to be down. A
    node that then runs has been restarted: the failure is a warning, and its latency shaping is put back."""
    chaos, docker, netem = make(tmp_path)
    netem.applied.clear()

    def stop(name, grace=20):
        docker.state[name]["running"] = False
        raise DockerError("docker stop timed out after 50s")
    docker.stop = stop
    assert chaos.restart("us-west-2a-n1") == ["stopping us-west-2a-n1 failed: docker stop timed out after 50s"]
    assert docker.calls == [("start", "us-west-2a-n1")] and docker.state["us-west-2a-n1"]["running"] is True
    assert [a[0] for a in netem.applied] == ["us-west-2a-n1"]


def test_a_restart_whose_start_failed_says_so_after_it_announced(tmp_path):
    """The node is down and nobody asked for that. The caller is told by an error, and knows from the announcement
    having been made that the node was touched."""
    chaos, docker, _ = make(tmp_path)

    def start(name):
        raise DockerError("docker start timed out after 30s")
    docker.start = start
    with pytest.raises(DockerError, match="docker start timed out"):
        chaos.restart("us-west-2a-n1", lambda: docker.calls.append("announced"))
    assert docker.calls == ["announced", ("stop", "us-west-2a-n1")]


# -- for the supervisor: starting a node that a restart of its own left stopped --

def test_revive_starts_a_stopped_node_and_gives_it_its_shaping(tmp_path):
    chaos, docker, netem = make(tmp_path)
    docker.state["us-west-2a-n1"]["running"] = False
    netem.applied.clear()
    assert chaos.revive("us-west-2a-n1", chaos.last_action_at) == (True, [])
    assert docker.calls == [("start", "us-west-2a-n1")] and [a[0] for a in netem.applied] == ["us-west-2a-n1"]


def test_revive_only_shapes_a_node_that_runs(tmp_path):
    chaos, docker, netem = make(tmp_path)
    netem.applied.clear()
    assert chaos.revive("us-west-2a-n1", chaos.last_action_at) == (False, [])
    assert docker.calls == [] and [a[0] for a in netem.applied] == ["us-west-2a-n1"]


def test_revive_leaves_the_node_to_whoever_has_acted_since(tmp_path):
    """The supervisor starts only what its own restart left stopped. After somebody's action a node that is down
    is down by their choice, as far as it can tell: the answer is None and nothing is touched."""
    chaos, docker, _ = make(tmp_path)
    since = chaos.last_action_at
    chaos.act("stop", "node", "us-west-2a-n1")
    docker.calls.clear()
    assert chaos.revive("us-west-2a-n1", since) is None and docker.calls == []
    assert chaos.revive("no-such-node", chaos.last_action_at) is None
    docker.state.pop("us-west-2b-n2")  # its container is gone
    assert chaos.revive("us-west-2b-n2", chaos.last_action_at) is None and docker.calls == []


def test_revive_waits_for_an_action_that_is_under_way(tmp_path):
    import threading
    chaos, docker, _ = make(tmp_path)
    docker.state["us-west-2a-n1"]["running"] = False
    got_in, plain_start = [], docker.start

    def start(name):
        t = threading.Thread(target=lambda: got_in.append(chaos._lock.acquire(timeout=0.2)))
        t.start()
        t.join()
        plain_start(name)
    docker.start = start
    chaos.revive("us-west-2a-n1", chaos.last_action_at)
    assert got_in == [False]


def test_a_revive_whose_start_failed_says_so(tmp_path):
    chaos, docker, _ = make(tmp_path)
    docker.state["us-west-2a-n1"]["running"] = False

    def start(name):
        raise DockerError("docker start timed out after 60s")
    docker.start = start
    with pytest.raises(DockerError, match="docker start timed out"):
        chaos.revive("us-west-2a-n1", chaos.last_action_at)

