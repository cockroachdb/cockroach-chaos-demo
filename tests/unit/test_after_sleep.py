"""tools/after-sleep.sh, run for real in bash against a podman and a curl that only write down what they were asked.
The script decides when a laptop's nodes have to be restarted after a sleep, and in which order."""
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "after-sleep.sh"
NODES = ["us-east-1a-n1", "us-east-1b-n2", "us-west-2a-n1"]
PLANE, LB = "crdb-chaos-control-plane", "haproxy"
START = f"start {LB} {PLANE}"

pytestmark = pytest.mark.skipif(not shutil.which("bash"), reason="bash not installed")

# The stand-in podman. Files in $FAKE_STATE say how the laptop is; `calls` gets what changed something, `probes` what
# only looked. `ps` answers the way podman does for the two filters a script may use: by the label the control plane
# puts on its nodes, or by network, which a node that chaos has cut off is no longer on.
PODMAN = r"""#!/bin/sh
s="$FAKE_STATE"
rd() { if [ -f "$s/$1" ]; then cat "$s/$1"; else printf '%s' "$2"; fi; }
has() { [ -f "$s/$1" ] && grep -q -x -e "$2" "$s/$1"; }
case "$1 $2" in
  "machine list") echo "podman-test|true";;
  "machine ssh")
    case "$4" in
      "date +%s")
        if [ -f "$s/silent" ]; then exit 255; fi
        if [ -f "$s/silent-after-stop" ] && grep -q "^stop " "$s/calls" 2>/dev/null; then exit 255; fi
        if [ -f "$s/hung" ]; then sleep 60; fi
        echo $(( $(date +%s) - $(rd behind 0) )); sleep "$(rd slow 0)";;   # the answer is ready, and reaches the Mac this much later
      "sudo date -u -s @"*)
        if [ -f "$s/fail-set" ]; then echo "sudo: a password is required" >&2; exit 1; fi
        echo set-clock >> "$s/calls"; echo 0 > "$s/behind";;
    esac;;
  *)
    case "$1" in
      ps)
        case "$*" in
          *label=crdb-chaos.node=1*) echo round >> "$s/probes"; grep -x -f "$s/nodes" "$s/running" || true;;
          *network=*) grep -v -x -f "$s/off-network" "$s/running" || true;;
          *) cat "$s/running";;
        esac;;
      exec)
        echo "ask $2" >> "$s/probes"
        if has mute "$2"; then exit 1; fi
        if has hang "$2"; then sleep 60; fi
        all="$(rd announced 3)"   # one answer a line; the last one stands
        if [ "$(printf '%s\n' "$all" | wc -l)" -gt 1 ]; then printf '%s\n' "$all" | tail -n +2 > "$s/announced"; fi
        echo count; printf '%s\n' "$all" | head -1;;
      stop) for last in "$@"; do :; done
            if has fail-stop "$last"; then echo "Error: cannot stop $last" >&2; exit 125; fi
            if has slow-stop "$last"; then sleep 3; fi
            echo "stop $last" >> "$s/calls"
            grep -v -x "$last" "$s/running" > "$s/running.$$" || true; mv "$s/running.$$" "$s/running";;
      start) shift
             echo start-begun >> "$s/probes"
             if [ -f "$s/slow-start" ]; then sleep 2; fi
             if [ -f "$s/fail-start" ]; then echo start-refused >> "$s/probes"; echo "Error: address already in use" >&2; exit 125; fi
             echo "start $*" >> "$s/calls"; cp "$s/all" "$s/running"; cp "$s/healthy.json" "$s/cluster.json";;
    esac;;
esac
"""
# The stand-in curl: the control plane answers on its port while its container runs.
CURL = r"""#!/bin/sh
s="$FAKE_STATE"
for url in "$@"; do :; done
grep -q -x crdb-chaos-control-plane "$s/running" || exit 7
case "$url" in "http://localhost:$(cat "$s/port")/api/state") cat "$s/cluster.json";; *) exit 7;; esac
"""


def cluster(status="healthy", changed=None):
    """What the control plane reports: every node running and live, except as `changed` says, by node name."""
    nodes = [{"name": n, "runtime": "running", "liveness": "live", "partitioned": False, "isolated": False,
              **(changed or {}).get(n, {})} for n in NODES]
    live = sum(n["liveness"] == "live" for n in nodes)
    return {"cluster": {"status": status, "live_nodes": live, "total_nodes": len(nodes)}, "nodes": nodes}


@pytest.fixture
def laptop(tmp_path):
    """A stand-in laptop: the script in a repository of its own, three nodes running, healthy, clocks together."""
    repo, bins, state = tmp_path / "repo", tmp_path / "bin", tmp_path / "state"
    for d in (repo / "tools", bins, state):
        d.mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "tools" / "after-sleep.sh")
    (repo / "run.sh").write_text('#!/bin/sh\necho "Acme Payments: status asked"\n')
    (bins / "podman").write_text(PODMAN)
    (bins / "curl").write_text(CURL)
    for f in (repo / "run.sh", bins / "podman", bins / "curl"):
        f.chmod(0o755)

    class Laptop:
        env = {**os.environ, "PATH": f"{bins}{os.pathsep}{os.environ['PATH']}", "FAKE_STATE": str(state)}
        root = repo

        def put(self, name, value=""):
            (state / name).write_text(value)

        def reports(self, status="healthy", changed=None):
            self.put("cluster.json", json.dumps(cluster(status, changed)))

        def drop(self, name):
            (state / name).unlink(missing_ok=True)

        def lines(self, name):
            return (state / name).read_text().split("\n")[:-1] if (state / name).exists() else []

        def calls(self):
            return self.lines("calls")

        def asked(self):
            return [p[4:] for p in self.lines("probes") if p.startswith("ask ")]

        def checks(self):
            """How many times it has looked for the demo's nodes: once at the start of every check while watching."""
            return self.lines("probes").count("round")

        def run(self, *args, **env):
            return subprocess.run(["bash", str(repo / "tools" / "after-sleep.sh"), *args], env={**self.env, **env},
                                  capture_output=True, text=True, timeout=90)

        def watch(self, done, within=float(os.environ.get("WATCH_WITHIN", "25"))):
            """Start it watching, ten checks a second, until `done()` holds; then stop it and return what it said."""
            p = subprocess.Popen(["bash", str(repo / "tools" / "after-sleep.sh"), "--watch", "0.1"], env=self.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
            deadline = time.time() + within
            try:
                while time.time() < deadline and not done():
                    time.sleep(0.05)
                held = done()
            finally:
                os.killpg(p.pid, signal.SIGTERM)   # the script and whatever it is waiting for
            said = p.communicate(timeout=10)[0]
            assert held, f"not within {within:.0f} s. It said:\n{said}"
            return said

        def watch_checks(self, n):
            """Watching until `n` whole checks are done: the one after them has begun."""
            return self.watch(lambda: self.checks() > n)

    box = Laptop()
    everything = "\n".join([PLANE, LB, *NODES]) + "\n"
    for name, value in (("all", everything), ("running", everything), ("nodes", "\n".join(NODES) + "\n"),
                        ("off-network", ""), ("port", "8088"), ("healthy.json", json.dumps(cluster()))):
        box.put(name, value)
    box.reports()
    return box


def restarted(calls):
    """The nodes were stopped and started the way that is safe: the control plane first, so that it does not start
    again what is being stopped, the nodes and the load balancer after it, and then the load balancer and the control
    plane, which starts the nodes."""
    stops = [c for c in calls if c.startswith("stop ")]
    return (stops[:1] == [f"stop {PLANE}"] and sorted(stops[1:]) == sorted(f"stop {n}" for n in [LB, *NODES])
            and calls[-1:] == [START])


# -- asked by hand ---------------------------------------------------------------------------------------------------

def test_with_the_clocks_together_and_every_node_announced_it_leaves_the_cluster_alone(laptop):
    done = laptop.run()
    assert done.returncode == 0, done.stderr
    assert "Nothing to do" in done.stdout and laptop.calls() == []


def test_a_clock_that_fell_behind_is_set_while_the_nodes_are_stopped(laptop):
    laptop.put("behind", "9000")
    done = laptop.run()
    assert done.returncode == 0, done.stderr
    calls = laptop.calls()
    assert restarted(calls) and "set-clock" in calls
    assert calls.index("set-clock") > max(i for i, c in enumerate(calls) if c.startswith("stop "))
    assert any(f"{n} s behind" in done.stdout for n in (8999, 9000, 9001)), done.stdout


def test_a_short_address_list_restarts_the_nodes_and_leaves_the_clock(laptop):
    """After a jump of more than about two hours the nodes no longer know each other's addresses, although the clock
    is right again and every node looks healthy."""
    laptop.put("announced", "1")
    done = laptop.run()
    assert done.returncode == 0, done.stderr
    assert restarted(laptop.calls()) and "set-clock" not in laptop.calls()
    assert "only 1 of 3 nodes" in done.stdout


def test_a_node_that_is_down_is_put_right_when_asked_by_hand_and_left_alone_while_watching(laptop):
    laptop.reports("degraded", {NODES[2]: {"runtime": "stopped", "liveness": "dead"}})
    laptop.watch_checks(3)
    assert laptop.calls() == []                                        # the presenter may have taken it down
    done = laptop.run()
    assert done.returncode == 0 and restarted(laptop.calls())


def test_asked_to_it_restarts_the_nodes_whatever_it_finds(laptop):
    done = laptop.run(FORCE="1")
    assert done.returncode == 0 and restarted(laptop.calls()) and "set-clock" not in laptop.calls()


def test_an_argument_it_does_not_know_changes_nothing(laptop):
    """A misspelt --watch must not fall back to the run by hand, which restarts the nodes when one is down."""
    laptop.reports("degraded", {NODES[2]: {"runtime": "stopped", "liveness": "dead"}})
    done = laptop.run("--wacth")
    assert done.returncode == 2 and "Usage" in done.stderr and laptop.calls() == []


def test_the_panel_is_found_on_the_port_the_env_file_names_as_run_sh_finds_it(laptop):
    """With the port only in .env the control plane seemed down, and every run restarted the nodes."""
    (laptop.root / ".env").write_text("PANEL_PORT=9090\n")
    laptop.put("port", "9090")
    done = laptop.run()
    assert "Nothing to do" in done.stdout and laptop.calls() == [], done.stdout + done.stderr


# -- the clock ---------------------------------------------------------------------------------------------------------

def test_a_slow_answer_from_the_vm_is_not_taken_for_a_clock_that_fell_behind(laptop):
    """The VM's time is read over ssh and compared with the Mac's when the answer arrives. On a busy laptop the
    answer can take seconds, and a restart of every node in the middle of a demo would be the result."""
    laptop.put("slow", "3.2")
    done = laptop.run()
    assert done.returncode == 0, done.stderr
    assert laptop.calls() == [], done.stdout
    assert "too slowly" in done.stdout


def test_a_late_answer_does_not_make_a_small_difference_into_a_clock_that_fell_behind(laptop):
    """Two seconds apart is nothing, and an answer that took two seconds is not slow. Added up they looked like
    four seconds behind."""
    laptop.put("behind", "2")
    laptop.put("slow", "1.5")
    done = laptop.run()
    assert done.returncode == 0 and laptop.calls() == [], done.stdout + done.stderr


def test_a_vm_clock_that_is_ahead_is_never_set_back(laptop):
    """A sleep leaves the VM behind, never ahead: when it is ahead, the Mac's clock is the one to look at. And a
    clock is not set back under a database."""
    laptop.put("behind", "-600")
    done = laptop.run()
    assert done.returncode == 0 and laptop.calls() == [], done.stdout + done.stderr
    assert "ahead" in done.stdout


@pytest.mark.parametrize("how", ["silent", "hung"])
def test_a_vm_that_does_not_answer_is_named_and_nothing_is_touched(laptop, how):
    laptop.put(how)
    done = laptop.run()
    assert done.returncode == 1 and "does not answer" in done.stderr and laptop.calls() == []


# -- the address list --------------------------------------------------------------------------------------------------

def test_the_address_list_is_asked_of_a_live_node_and_of_the_next_when_one_does_not_answer(laptop):
    """After a jump the nodes that stopped and came back cannot answer. The ones that kept running can, and it is
    their list that has expired."""
    laptop.reports("degraded", {NODES[0]: {"liveness": "dead"}})       # came back after the jump, never live
    laptop.put("mute", "\n".join(NODES[:2]) + "\n")
    laptop.put("announced", "1")
    done = laptop.run()
    assert laptop.asked() == [NODES[1], NODES[2]]
    assert "only 1 of 3 nodes" in done.stdout and restarted(laptop.calls())


def test_what_could_not_be_checked_is_said_for_the_clock_and_for_the_list_alike(laptop):
    laptop.put("slow", "3.2")
    laptop.put("mute", "\n".join(NODES) + "\n")
    done = laptop.run()
    assert done.returncode == 0 and laptop.calls() == [], done.stdout + done.stderr
    assert "too slowly" in done.stdout and "could not be read" in done.stdout and "every node is on" not in done.stdout


def test_when_no_node_answers_it_says_the_list_could_not_be_read_and_restarts_nothing(laptop):
    laptop.put("mute", "\n".join(NODES) + "\n")
    done = laptop.run()
    assert done.returncode == 0 and laptop.calls() == [], done.stdout + done.stderr
    assert "could not be read" in done.stdout and "every node is on" not in done.stdout


def test_a_node_that_never_answers_does_not_hold_the_script(laptop):
    laptop.put("hang", NODES[0] + "\n")
    laptop.put("announced", "1")
    started = time.time()
    done = laptop.run()
    assert "only 1 of 3 nodes" in done.stdout and restarted(laptop.calls())
    assert time.time() - started < 20


# -- what is stopped, and that it comes back ---------------------------------------------------------------------------

def test_only_what_the_demo_started_is_stopped(laptop):
    """Another container on the demo's network, a Banko say, is not this script's to stop, and nothing would start it
    again. A node that chaos has cut off from that network is a node all the same."""
    everything = "\n".join([PLANE, LB, *NODES, "banko"]) + "\n"
    laptop.put("all", everything)
    laptop.put("running", everything)
    laptop.put("off-network", NODES[1] + "\n")
    done = laptop.run(FORCE="1")
    calls = laptop.calls()
    assert done.returncode == 0 and restarted(calls), calls
    assert "stop banko" not in calls and f"stop {NODES[1]}" in calls


def test_a_clock_that_cannot_be_set_does_not_leave_the_nodes_stopped(laptop):
    laptop.put("behind", "9000")
    laptop.put("fail-set")
    done = laptop.run()
    assert laptop.calls()[-1:] == [START], done.stdout + done.stderr
    assert done.returncode == 1 and "could not be set" in done.stderr


def test_a_clock_that_fell_behind_and_cannot_be_looked_at_again_is_not_reported_as_put_right(laptop):
    """The clock is compared a second time once the nodes are stopped. When the VM is silent by then, the nodes are
    started all the same, on a clock that is still behind."""
    laptop.put("behind", "9000")
    laptop.put("silent-after-stop")
    done = laptop.run()
    assert laptop.calls()[-1:] == [START] and "set-clock" not in laptop.calls(), done.stdout + done.stderr
    assert done.returncode == 1


def test_a_node_that_will_not_stop_does_not_keep_the_others_from_coming_back(laptop):
    laptop.put("fail-stop", NODES[1] + "\n")
    done = laptop.run(FORCE="1")
    assert laptop.calls()[-1:] == [START], done.stdout + done.stderr
    assert done.returncode == 0


def test_ctrl_c_while_the_nodes_are_being_stopped_still_starts_them_again(laptop):
    """Whatever ends the script between stopping and starting, the demo is not left stopped."""
    laptop.put("slow-stop", "\n".join(NODES) + "\n")
    p = subprocess.Popen(["bash", str(laptop.root / "tools" / "after-sleep.sh")], env={**laptop.env, "FORCE": "1"},
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
                         preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))   # as in a terminal
    deadline = time.time() + 20
    while time.time() < deadline and f"stop {PLANE}" not in laptop.calls():
        time.sleep(0.05)
    time.sleep(0.3)                       # the control plane is stopped; the nodes are being stopped now
    os.killpg(p.pid, signal.SIGINT)
    said = p.communicate(timeout=30)[0]
    assert laptop.calls()[-1:] == [START], f"{laptop.calls()}\n{said}"
    assert p.returncode == 130


def test_ctrl_c_while_the_demo_is_being_started_again_still_gets_it_started(laptop):
    laptop.put("slow-start")
    p = subprocess.Popen(["bash", str(laptop.root / "tools" / "after-sleep.sh")], env={**laptop.env, "FORCE": "1"},
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
                         preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    deadline = time.time() + 20
    while time.time() < deadline and "start-begun" not in laptop.lines("probes"):
        time.sleep(0.05)
    os.killpg(p.pid, signal.SIGINT)        # the start that was under way dies with it
    said = p.communicate(timeout=30)[0]
    assert laptop.calls()[-1:] == [START], f"{laptop.calls()}\n{said}"


def test_with_the_control_plane_stopped_it_is_started_and_no_node_is_stopped(laptop):
    """Another project on the laptop may have stopped the control plane and the load balancer to use their ports.
    The nodes are a healthy cluster all the while."""
    laptop.put("running", "\n".join(NODES) + "\n")
    done = laptop.run()
    assert laptop.calls() == [START], done.stdout + done.stderr
    assert done.returncode == 0


def test_when_the_control_plane_cannot_be_started_the_nodes_are_left_running(laptop):
    laptop.put("running", "\n".join(NODES) + "\n")
    laptop.put("fail-start")
    done = laptop.run()
    assert done.returncode != 0 and laptop.calls() == [], done.stdout + done.stderr
    assert "did not start" in done.stderr


def test_with_no_cluster_built_yet_there_is_nothing_to_restart(laptop):
    laptop.put("cluster.json", json.dumps({"cluster": None, "nodes": []}))
    done = laptop.run()
    assert done.returncode == 0 and laptop.calls() == [], done.stdout + done.stderr
    assert "No cluster" in done.stdout


def test_a_cluster_that_is_being_built_is_left_alone(laptop):
    """While a cluster is built its nodes run before they know each other. That is no clock jump, and stopping them
    breaks the build: the control plane would then build its default cluster, not the one that was asked for."""
    laptop.reports("provisioning", {n: {"liveness": "joining"} for n in NODES[1:]})
    laptop.put("announced", "1")
    done = laptop.run()
    assert done.returncode == 0 and laptop.calls() == [], done.stdout + done.stderr
    assert "being built" in done.stdout
    laptop.watch_checks(3)
    assert laptop.calls() == []


# -- watching ----------------------------------------------------------------------------------------------------------

def test_watching_puts_a_clock_right_by_itself(laptop):
    laptop.put("behind", "600")
    said = laptop.watch(lambda: restarted(laptop.calls()))
    assert "set-clock" in laptop.calls(), said


def test_watching_restarts_the_nodes_when_the_address_list_stays_short_and_no_node_is_held(laptop):
    """The VM can put its own clock right between two checks. Then only the list tells that it jumped."""
    laptop.put("announced", "1")
    said = laptop.watch(lambda: restarted(laptop.calls()))
    assert "only 1 of 3 nodes" in said


def test_watching_a_node_that_takes_a_moment_to_announce_itself_is_not_taken_for_a_clock_jump(laptop):
    """A node recovered after hours is missing from the list for the seconds it takes to announce itself. Only a
    list that is still short at the next check counts."""
    laptop.put("announced", "2\n3\n")
    laptop.watch_checks(4)
    assert laptop.calls() == []


@pytest.mark.parametrize("held", [{"runtime": "stopped", "liveness": "dead"}, {"partitioned": True, "liveness": "dead"},
                                  {"isolated": True, "liveness": "dead"}])
def test_watching_a_node_that_chaos_has_held_for_hours_is_not_taken_for_a_clock_jump(laptop, held):
    """A node's address drops off the list two hours after the node was stopped or cut off, the same as after a jump.
    While watching, that is the presenter's doing, and a restart of every node would undo it in front of an audience."""
    laptop.reports("degraded", {NODES[2]: held})
    laptop.put("announced", "2")
    said = laptop.watch_checks(4)
    assert laptop.calls() == [], said


@pytest.mark.parametrize("behind, slow, checks", [("2", "1.5", 2), ("0", "3.2", 1)])
def test_watching_a_late_answer_from_the_vm_is_not_taken_for_a_clock_that_fell_behind(laptop, behind, slow, checks):
    laptop.put("behind", behind)
    laptop.put("slow", slow)
    said = laptop.watch_checks(checks)
    assert laptop.calls() == [], said


def test_watching_with_the_control_plane_stopped_it_touches_nothing(laptop):
    laptop.put("running", "\n".join(NODES) + "\n")
    laptop.put("announced", "1")
    laptop.watch_checks(3)
    assert laptop.calls() == []


def test_watching_a_demo_it_stopped_and_could_not_start_is_started_as_soon_as_it_can_be(laptop):
    """Just after a wake-up a start can be refused. The nodes were stopped by this script, so it owes the start."""
    laptop.put("behind", "600")
    laptop.put("fail-start")

    def started_later():
        if "start-refused" in laptop.lines("probes"):
            laptop.drop("fail-start")       # whatever refused the start is gone now
        return START in laptop.calls()
    laptop.watch(started_later)
    assert "set-clock" in laptop.calls() and laptop.calls()[-1:] == [START]


@pytest.mark.parametrize("stuck", ["clock", "list"])
def test_watching_does_not_restart_again_and_again_when_a_restart_does_not_help(laptop, stuck):
    """A clock that cannot be set stays behind, and a list can stay short for a reason no restart cures. Stopping
    every node every few seconds from then on would be worse than what it was meant to repair."""
    if stuck == "clock":
        laptop.put("behind", "600")
        laptop.put("fail-set")
    else:
        laptop.put("announced", "1")
    said = laptop.watch(lambda: laptop.calls().count(START) >= 1 and laptop.checks() > 9)
    assert laptop.calls().count(START) == 1, laptop.calls()
    assert "not tried again" in said
