"""Give a node a new process when only that will help, so a hiccup doesn't leave the demo broken.

A node that stopped on a CockroachDB fatal error. On a laptop every node shares one VM clock. When the Mac sleeps,
the VM freezes; on wake its time service steps the clock forward by minutes and every node sees its peers as
"minutes away" and exits on purpose (clock synchronization error, exit code 7). The same exit code covers disk
stalls. Restarting is safe once the clock is consistent again. Chaos actions never produce exit code 7 (crash is
SIGKILL = 137, planned stop exits cleanly), so the supervisor never undoes something the presenter did.

A node whose start CockroachDB gave up with an error (exit code 1). Seen on a laptop that had slept: a node restarted
for its clock came up in a cluster that was only partly there, waited twenty minutes for a system range to record its
SQL session in, by which time the session had expired, and its start ended with an internal error. Nobody starts
such a node again by hand in front of an audience, and it stayed down for three days. Another start is all it needs
once the cluster is back, and no chaos action ends a node with that code either. Both kinds are restarted at most
once a minute, and a node that needs it more than four times in ten minutes is left for its logs to explain.

A node that runs without the cluster's zone configurations. A node reads them when it starts, which normally takes
seconds, and follows their changes from then on. Until it has them it is live and serves SQL, but for the ranges it
leads it collects no garbage, splits and merges nothing and moves no replica, and nothing on the stage shows it:
left that way for days, its disk fills with rows that expired long ago. Every node reports how old its zone
configurations are (`spanconfig.kvsubscriber.update_behind_nanos`: seconds when all is well, the time since 1970
until it has any), and a new process gets them in seconds. So a node that has been up five minutes and has got none
since it started is restarted, once the cluster has been whole and left alone for five minutes: every node up, live
and on the network, no chaos applied or asked for, no cluster operation, no scenario step. One node at a time, each
at most twice an hour, and the stage is told why before the node goes. A cluster that is not whole is left as it is:
nodes that cannot find each other have no zone configurations either (a laptop that slept through hours), and a
restart is not what they need. A restart is seen through: for a minute after it, and for as long as the node does
not run, the node is started at every look that finds it stopped, five times at most, until somebody acts on the
cluster. A stop that the runtime finished late, a start that failed and a process that did not stay up all leave a
node down cleanly, which nothing else here acts on.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from typing import Callable

log = logging.getLogger(__name__)

FATAL_EXIT = 7          # cockroach exits 7 after log.Fatal (clock sync error, disk stall, ...)
START_FAILED = 1        # and 1 when `cockroach start` gives up with an error
# How a node ends by itself, and what the stage is told: when it is started again, and when it keeps needing that.
ENDED_BY_ITSELF = {
    FATAL_EXIT: ("restarted after it stopped on a fatal error (e.g. a host clock jump)", "keeps stopping on a fatal error"),
    START_FAILED: ("started again after its start failed (its log says why)", "keeps stopping at its start"),
}
MIN_INTERVAL = 60.0     # at most one automatic restart per node per minute
WINDOW, MAX_IN_WINDOW = 600.0, 4  # a node that needs more than this is left down for a while
# Zone configurations: a node up this long that has got none since it started is not going to get them, and it is
# restarted when the cluster has been left alone for as long again.
SETTINGS_LATE = 300.0
LEFT_ALONE = 300.0
# A node's uptime is sampled every ten seconds and the age of its zone configurations is exact, so one that got them
# in its first seconds and nothing since can read a little further behind than it has been up. Never: 56 years.
SAMPLING_SLACK = 60.0
SETTINGS_WINDOW, SETTINGS_MAX = 3600.0, 2  # such restarts per node; one that needs more is left for its logs to explain
SEEN_THROUGH = 60.0  # how long a node is looked after once it runs again
STARTS_MAX = 5       # how often it is started in that time; a process that never stays up is left for its logs to explain

class Supervisor:
    def __init__(self, docker, provisioner, chaos, events, *, busy: Callable[[], str | None] = lambda: None,
                 clock: Callable[[], float] = time.time, interval: float = 5.0,
                 health: Callable[[], dict] = lambda: {"poll": 0, "nodes": {}},
                 scenario: Callable[[], dict | None] = lambda: None, live: Callable[[], set[str]] = lambda: set()):
        self._docker = docker
        self._provisioner = provisioner
        self._chaos = chaos
        self._events = events
        self._busy = busy
        self._clock = clock
        self._interval = interval
        self._health = health      # Metrics.health: each node's reading from the latest poll, and the poll's number
        self._scenario = scenario  # Runner.status: the guided scenario that is open, if any
        self._live = live          # the nodes the cluster itself counts as live, by name
        self._restarts: dict[str, list[float]] = {}
        self._gave_up: set[str] = set()
        self._late: dict[str, int] = {}  # looks in a row at which a node was without zone configurations
        self._noted: set[str] = set()    # the nodes the log has been told about
        self._poll: int | None = None    # the poll the last look went by
        self._done: tuple | None = None  # what had last been done to the cluster at the last look
        self._renewed: dict[str, list[float]] = {}
        self._warned: set[str] = set()
        self._owed: dict[str, dict] = {}  # the nodes a restart here is being seen through for
        self._stop = threading.Event()

    def tick(self) -> list[str]:
        topo = self._provisioner.topology
        if topo is None or self._busy():
            self._late.clear()
            return []  # a rebuild or topology change owns the nodes right now
        names = {n.name for n in topo.nodes}
        now = self._clock()
        restarted = []
        containers = self._docker.list_nodes()
        for c in containers:
            if c.name not in names or c.running or c.exit_code not in ENDED_BY_ITSELF:
                continue
            brought_back, keeps = ENDED_BY_ITSELF[c.exit_code]
            history = [t for t in self._restarts.get(c.name, []) if now - t < WINDOW]
            self._restarts[c.name] = history
            if history and now - history[-1] < MIN_INTERVAL:
                continue
            if len(history) >= MAX_IN_WINDOW:
                if c.name not in self._gave_up:
                    self._gave_up.add(c.name)
                    self._events.publish(f"{c.name} {keeps}; pausing automatic restarts "
                                         "for 10 minutes (check its logs)", "warn")
                continue
            self._gave_up.discard(c.name)
            try:
                self._docker.start(c.name)
            except Exception as e:
                log.warning("could not restart %s: %s", c.name, e)
                continue
            history.append(now)
            restarted.append(c.name)
            self._events.publish(f"{c.name} {brought_back}", "good")
        if restarted:
            self._late.clear()
            for warning in self._chaos.reapply(restarted):
                log.warning(warning)
            return restarted
        started = self._settle(containers)
        name = self._without_settings(topo, containers, now)
        if self._owed or not name:  # one restart at a time, and the next one only when the last is through
            return started
        return [name] if self._renew(name, now) else []

    def _without_settings(self, topo, containers, now: float) -> str | None:
        """The node to restart at this look, if any: see the module's second paragraph."""
        health = self._health()
        fresh, self._poll = health["poll"] != self._poll, health["poll"]
        without = []
        for n in topo.nodes if fresh else ():  # the same poll again says nothing new
            reading = health["nodes"].get(n.name)
            if reading is None:
                continue  # it did not answer this poll, which says nothing either way
            if reading["uptime_s"] >= SETTINGS_LATE and reading["settings_behind_s"] > reading["uptime_s"] + SAMPLING_SLACK:
                without.append(n.name)
                if n.name not in self._noted:  # the wait is silent on the stage, and can be a long one
                    self._noted.add(n.name)
                    log.warning("%s has been up %d s and has no zone configurations from the cluster; it gets a new "
                                "process once the cluster has been whole and left alone for five minutes",
                                n.name, reading["uptime_s"])
            else:
                self._late.pop(n.name, None)
                self._warned.discard(n.name)
                self._noted.discard(n.name)
        scenario = self._scenario()
        # Somebody walking through a scenario, or chaos that came and went between two looks. A scenario left open at
        # a step holds nothing up.
        done = (None if scenario is None else (scenario["id"], scenario["step"]), self._chaos.last_action_at)
        if done != self._done:
            self._done = done
            self._late.clear()
        whole = self._chaos.undisturbed({c.name: c for c in containers}) and {n.name for n in topo.nodes} <= self._live()
        if (scenario and scenario["busy"]) or not whole:
            self._late.clear()
            return None
        due = []
        for name in without:
            self._late[name] = self._late.get(name, 0) + 1
            if self._late[name] >= math.ceil(LEFT_ALONE / self._interval):
                due.append(name)
        for name in due:
            history = [t for t in self._renewed.get(name, []) if now - t < SETTINGS_WINDOW]
            self._renewed[name] = history
            if len(history) < SETTINGS_MAX:
                return name
            if name not in self._warned:
                self._warned.add(name)
                log.warning("%s is still without zone configurations after %d tries this hour: left alone until "
                            "the hour is over", name, SETTINGS_MAX)
                self._events.publish(f"{name} is still without the cluster's zone configurations after {SETTINGS_MAX} "
                                     "tries this hour; leaving it alone until the hour is over (check its logs)", "warn")
        return None

    def _renew(self, name: str, now: float) -> bool:
        self._late.clear()  # whatever comes of it, every node's wait starts again

        def announce():  # called once it is certain that the node is asked to stop, under the lock chaos takes
            self._owed[name] = {"since": self._chaos.last_action_at, "left": math.ceil(SEEN_THROUGH / self._interval),
                                "starts": 0, "shaped": False, "error": None, "said": False}
            self._renewed.setdefault(name, []).append(now)
            self._warned.discard(name)
            log.warning("%s is being restarted: it runs without the cluster's zone configurations", name)
            self._events.publish(f"{name} is being restarted: it has been running without the cluster's zone "
                                 "configurations, so it collects no garbage and rebalances nothing for the ranges "
                                 "it leads", "warn")
        try:
            warnings = self._chaos.restart(name, announce)
        except Exception as e:
            if name in self._owed:  # it may be down, or up without its latency shaping: the looks that follow see to it
                self._owed[name]["error"] = str(e)
                log.warning("the restart of %s did not go through: %s", name, e)
            else:
                log.warning("could not look at the cluster to restart %s, which is without zone configurations: %s", name, e)
            return False
        if warnings is None:
            return False  # chaos or a cluster operation got there first, and nothing was touched
        self._owed[name]["shaped"] = True
        for warning in warnings:
            log.warning(warning)
        return True

    def _settle(self, containers) -> list[str]:
        """See the restarts made here through: see the end of the module's second paragraph."""
        by_name = {c.name: c for c in containers}
        started = []

        def theirs(name, owed, c):  # its container is gone, or somebody has acted on the cluster since
            del self._owed[name]
            if c is not None and owed["said"]:  # the stage was told that it keeps trying
                log.warning("%s is left stopped: somebody has acted on the cluster since its restart", name)
                self._events.publish(f"{name} is left stopped: somebody has acted on the cluster since its restart. "
                                     "Recover starts it", "warn")

        for name, owed in list(self._owed.items()):
            c = by_name.get(name)
            if c is not None and c.running and owed["shaped"]:
                owed["left"] -= 1
                if owed["left"] <= 0:
                    del self._owed[name]
                continue
            if c is None or self._chaos.last_action_at != owed["since"]:
                theirs(name, owed, c)
                continue
            if owed["starts"] >= STARTS_MAX:
                del self._owed[name]
                log.warning("%s does not stay up after its restart: started %d times, left stopped", name, STARTS_MAX)
                self._events.publish(f"{name} does not stay up after its restart; leaving it stopped (check its "
                                     "logs). Recover starts it", "bad")
                continue
            try:
                done = self._chaos.revive(name, owed["since"])
            except Exception as e:
                if str(e) != owed["error"]:  # every five seconds, for as long as it lasts: say each failure once
                    owed["error"] = str(e)
                    log.warning("the restart of %s still did not go through: %s", name, e)
                if not c.running and not owed["said"]:
                    owed["said"] = True
                    self._events.publish(f"{name} did not start again after its restart; trying again every few "
                                         "seconds (the control plane's log says why)", "bad")
                continue
            if done is None:  # an action ended while this waited for it
                theirs(name, owed, c)
                continue
            was_stopped, warnings = done
            for warning in warnings:
                log.warning(warning)
            owed["shaped"], owed["error"] = True, None  # a failure after this one is a new one
            if was_stopped:
                owed["starts"] += 1
                started.append(name)
                log.warning("%s was not running after its restart and was started again", name)
                if owed["said"]:
                    owed["said"] = False
                    self._events.publish(f"{name} is running again", "good")
        return started

    def start(self) -> None:
        def loop():
            while not self._stop.wait(self._interval):
                try:
                    self.tick()
                except Exception:
                    log.exception("supervisor tick failed")
        threading.Thread(target=loop, daemon=True, name="supervisor").start()
