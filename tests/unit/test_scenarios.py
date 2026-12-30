from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from controlplane.catalog import load_catalog
from controlplane.events import Events
from controlplane.operations import Operations
from controlplane.scenarios import Context, Runner, Scenario, ScenarioError, Step
from controlplane.scenarios.library import ALL
from controlplane.topology import load_preset, parse_preset

ROOT = Path(__file__).resolve().parents[2]
CAT = load_catalog(ROOT / "catalog" / "regions.yaml")
KW = dict(default_version="v26.3.2", subnet="10.77.0.0/16", max_nodes=15)
AWS = load_preset(ROOT / "presets", "aws", CAT, **KW)
SMALL = load_preset(ROOT / "presets", "small", CAT, **KW)
NINE = {"display_name": "Nine", "regions": [
    {"name": "us-east-1", "provider": "aws", "nodes": 3, "primary": True},
    {"name": "us-west-2", "provider": "aws", "nodes": 3, "secondary": True},
    {"name": "eu-west-1", "provider": "aws", "nodes": 3}]}
AWS9 = parse_preset("aws9", NINE, CAT, **KW)
STRETCH = load_preset(ROOT / "presets", "stretch", CAT, **KW)
RESIDENCY = load_preset(ROOT / "presets", "residency", CAT, **KW)


def ctx_for(topo, **kw):
    prov = SimpleNamespace(topology=topo)
    return Context(provisioner=prov, chaos=kw.get("chaos"), elastic=kw.get("elastic"), workload=kw.get("workload"),
                   operations=Operations(), events=Events(), connect=kw.get("connect", lambda *a, **k: None),
                   lb_host="haproxy", catalog=CAT, sleep=lambda s: None)


def test_requirements_are_reported_per_scenario():
    runner = Runner(ALL, ctx_for(SMALL), run_in_background=lambda f: f())
    by_id = {s["id"]: s for s in runner.catalog(SMALL, "realistic")}
    assert len(by_id) == 15
    assert by_id["time-travel"]["unmet"] == []
    assert "needs 5+ nodes" in by_id["split-brain"]["unmet"]
    assert "needs inter-region latency on" in {s["id"]: s for s in runner.catalog(AWS, "off")}["follower-reads"]["unmet"]


def test_runner_walks_steps_fills_captions_and_resets():
    calls = []
    s = Scenario(id="demo", title="Demo", tier=1, summary="", min_regions=1,
                 prepare=lambda ctx, st: st.update(primary="us-east-1"),
                 reset=lambda ctx, st: calls.append("reset"),
                 steps=(Step("Kill {primary}", "{primary} is down", lambda ctx, st: {"ok": 1}),
                        Step("Boom", "fails", lambda ctx, st: 1 / 0)))
    runner = Runner([s], ctx_for(SMALL), run_in_background=lambda f: f())
    runner.start("demo", SMALL, "realistic")
    assert runner.status()["steps"][0]["caption"] == "us-east-1 is down"
    runner.next()
    st = runner.status()
    assert st["steps"][0]["status"] == "done" and st["steps"][0]["result"] == {"ok": 1}
    runner.next()
    assert runner.status()["steps"][1]["status"] == "failed" and "division" in runner.status()["steps"][1]["error"]
    with pytest.raises(ScenarioError, match="last step"):
        runner.next()
    runner.stop()
    assert calls == ["reset"] and runner.status() is None


def test_unmet_requirements_refuse_to_start():
    runner = Runner(ALL, ctx_for(SMALL), run_in_background=lambda f: f())
    with pytest.raises(ScenarioError, match="5\\+ nodes"):
        runner.start("split-brain", SMALL, "realistic")
    with pytest.raises(ScenarioError, match="unknown"):
        runner.start("nope", SMALL, "realistic")


class RecordingDB:
    """Accepts any SQL, returns plausible rows so scenario code paths run end to end."""
    def __init__(self, live=()):
        self.sql = []
        self.live_names = list(live)
        # liveness rows (address, is_live, seconds since the node started) and store health sums
        # (unavailable ranges, ranges missing a copy, copies waiting for a snapshot): a whole, settled cluster
        self.nodes = lambda: [(f"{n}:26257", True, 60.0) for n in self.live_names]
        self.store_health = lambda: (0, 0, 0)
        # node ids (1-based, in live_names order) holding one voter in each region: REGION survival placement
        self.spread_voters = lambda: list({n.rsplit("-", 1)[0][:-1]: i + 1 for i, n in enumerate(self.live_names)}.values())

    def connect(self, host, **kw):
        db = self

        class Cur:
            description = None

            def execute(self, sql, params=None):
                db.sql.append(sql)
                self.last = sql
                self.description = [1] if sql.lstrip().upper().startswith("SELECT") else None

            def fetchone(self):
                if "queue.raftsnapshot.pending" in self.last:
                    return db.store_health()
                if "SHOW RANGE FROM TABLE residency.customers FOR ROW" in self.last:  # every copy in the row's home region
                    home = self.last.split("FOR ROW ('")[1].split("'")[0]
                    return (100 + len(home), [f"region={home},zone={home}{z}" for z in "abc"])
                if "CHANGEFEED" in self.last:
                    return (123,)
                if "coordinator_id" in self.last:
                    return (1,)
                if "string_agg" in self.last:
                    return (1, "us-east-1")
                if "cluster_logical_timestamp" in self.last:
                    return ("1760054400000000000.0000000000",)
                if "agent_budget" in self.last:  # (spent, limit): nothing spent yet
                    return (0, 10_000)
                return (0,)

            def fetchall(self):
                if "gossip_nodes" in self.last and "is_live" in self.last:
                    return db.nodes()
                if "gossip_nodes" in self.last:
                    return [(i + 1, f"{n}:26257") for i, n in enumerate(db.live_names)] or [(1, "us-east-1a-n1:26257")]
                if "voting_replicas" in self.last and "range_id" in self.last:  # REGION placement: one voter per region
                    return [(100, db.spread_voters())]
                if "voting_replicas" in self.last:
                    return [([1],)]
                if "FROM orders AS OF" in self.last:
                    return [(1, "customer 1", 47)]
                return [(0,)]

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class Conn:
            def cursor(self):
                return Cur()

            def close(self):
                pass

        return Conn()


class FakeChaos:
    def __init__(self):
        self.acts = []

    def act(self, action, kind, value, confirm=False):
        self.acts.append((action, kind, value))
        return {"ok": True, "targets": [value], "warnings": []}

    def recover_all(self):
        self.acts.append(("recover", "all", ""))

    def down_nodes(self):
        return set()

    def flags(self):
        return {}


class FakeWorkload:
    running, rate, cross_region_pct = True, 250, 10

    def set_cross_region(self, pct):
        self.cross_region_pct = pct

    def start(self):
        pass

    def mark_failure(self):
        pass

    def check_invariant(self):
        pass

    def status(self):
        return {"recovery_s": 3.0, "money_lost": 0, "history": [{"commits": 5, "retries": 0}], "errors_total": {}, "failed_total": 0}


class FakeElastic:
    def __init__(self, prov):
        self.prov = prov

    def set_survival(self, goal):  # as the real one: the topology it commits has the new goal
        self.prov.topology = replace(self.prov.topology, survival_goal=goal)

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.mark.parametrize("scenario", ALL, ids=[s.id for s in ALL])
def test_every_scenario_runs_end_to_end_against_fakes(scenario):
    db, chaos = RecordingDB(), FakeChaos()
    prov = SimpleNamespace(topology=AWS9)
    delivered = iter(range(10, 10**9, 10))  # rows keep arriving, as they do under load
    cdc = SimpleNamespace(reset=lambda: None, mark=lambda: None,
                          status=lambda: {"events": next(delivered), "events_s": 5, "resolved_lag_s": 1.0, "max_gap_s": 4.0,
                                          "idle_s": 0.2, "max_pause_s": 9.0},
                          resolved_at=10**12)
    ctx = Context(provisioner=prov, chaos=chaos, elastic=FakeElastic(prov), workload=FakeWorkload(), operations=Operations(),
                  events=Events(), connect=db.connect, lb_host="haproxy", catalog=CAT, cdc=cdc, sleep=lambda s: None)
    topo = STRETCH if scenario.needs_tie_breaker else RESIDENCY if scenario.id == "data-domicile" else AWS9
    prov.topology = topo
    db.live_names = [n.name for n in topo.nodes]
    runner = Runner(ALL, ctx, run_in_background=lambda f: f())
    runner.start(scenario.id, topo, "realistic")
    for _ in scenario.steps:
        runner.next()
    failed = [s for s in runner.status()["steps"] if s["status"] != "done"]
    assert not failed, failed
    assert "{" not in runner.status()["steps"][0]["caption"]
    runner.stop()


def test_a_step_still_running_after_stop_cannot_touch_the_next_scenario():
    pending = []
    slow = Scenario(id="slow", title="Slow", tier=1, summary="", steps=(Step("go", "c", lambda ctx, st: {"late": 1}),))
    other = Scenario(id="other", title="Other", tier=1, summary="", steps=(Step("a", "b", None), Step("c", "d", None)))
    runner = Runner([slow, other], ctx_for(SMALL), run_in_background=lambda f: pending.append(f))
    runner.start("slow", SMALL, "realistic")
    runner.next()                      # queued, not finished
    runner.stop()
    runner.start("other", SMALL, "realistic")
    for f in pending:
        f()                            # the old step finishes now
    st = runner.status()
    assert st["id"] == "other" and all(s["result"] is None for s in st["steps"])


def test_starting_a_scenario_resets_the_previous_one_first():
    calls = []
    a = Scenario(id="a", title="A", tier=1, summary="", steps=(Step("x", "y", None),), reset=lambda ctx, st: calls.append("reset-a"))
    b = Scenario(id="b", title="B", tier=1, summary="", steps=(Step("x", "y", None),), prepare=lambda ctx, st: calls.append("prep-b"))
    runner = Runner([a, b], ctx_for(SMALL), run_in_background=lambda f: f())
    runner.start("a", SMALL, "realistic")
    runner.start("b", SMALL, "realistic")
    assert calls == ["reset-a", "prep-b"]


class FlakyDB(RecordingDB):
    def __init__(self, errors):
        super().__init__()
        self.errors = list(errors)

    def connect(self, host, **kw):
        conn = super().connect(host, **kw)
        db = self
        real_cursor = conn.cursor

        def cursor():
            cur = real_cursor()
            execute = cur.execute

            def flaky(sql, params=None):
                if db.errors:
                    err = db.errors.pop(0)
                    if err:
                        raise err
                return execute(sql, params)
            cur.execute = flaky
            return cur
        conn.cursor = cursor
        return conn


class Coded(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.sqlstate = code


def test_context_retries_transient_errors_for_idempotent_work_only():
    db = FlakyDB([Coded("40001"), Coded("08006")])
    ctx = Context(provisioner=SimpleNamespace(topology=AWS), chaos=FakeChaos(), elastic=None, workload=None,
                  operations=Operations(), events=Events(), connect=db.connect, lb_host="haproxy", sleep=lambda s: None)
    ctx.run("CREATE TABLE IF NOT EXISTS t (id UUID PRIMARY KEY)")
    assert db.sql == ["CREATE TABLE IF NOT EXISTS t (id UUID PRIMARY KEY)"]
    db.errors = [Coded("40003")]
    with pytest.raises(Coded):
        ctx.query("CREATE CHANGEFEED FOR TABLE accounts", one=True, idempotent=False)


def test_zone_vs_region_needs_three_nodes_in_every_region_that_homes_payments():
    # under ZONE survival each region's payments keep all three voters at home, so every region needs three nodes;
    # a third node in the primary alone leaves the other regions' partitions unplaceable
    six = load_preset(ROOT / "presets", "aws", CAT, **KW)
    by_id = {s["id"]: s for s in Runner(ALL, ctx_for(six), run_in_background=lambda f: f()).catalog(six, "realistic")}
    assert any("3 nodes in every region" in u for u in by_id["zone-vs-region"]["unmet"])
    assert by_id["survive-region"]["unmet"] == []
    primary_plus_one = parse_preset("p1", {"regions": [{"name": "us-east-1", "provider": "aws", "nodes": 3, "primary": True},
                                                       {"name": "us-west-2", "provider": "aws", "nodes": 2},
                                                       {"name": "eu-west-1", "provider": "aws", "nodes": 2}]}, CAT, **KW)
    assert any("us-west-2 has 2" in u for u in {s["id"]: s for s in Runner(ALL, ctx_for(primary_plus_one), run_in_background=lambda f: f())
                                                .catalog(primary_plus_one, "realistic")}["zone-vs-region"]["unmet"])
    assert {s["id"]: s for s in Runner(ALL, ctx_for(RESIDENCY), run_in_background=lambda f: f())
            .catalog(RESIDENCY, "realistic")}["zone-vs-region"]["unmet"] == []


def test_single_region_gets_the_zone_outage_scenario_and_not_the_region_ones():
    one = load_preset(ROOT / "presets", "aws", CAT, model="single-region", **KW)
    by_id = {s["id"]: s for s in Runner(ALL, ctx_for(one), run_in_background=lambda f: f()).catalog(one, "realistic")}
    assert by_id["survive-zone"]["unmet"] == []
    assert by_id["survive-region"]["unmet"] and by_id["regional-by-row"]["unmet"]
    assert by_id["time-travel"]["unmet"] == [] and by_id["elastic-scale"]["unmet"] == []


def test_write_skew_withdrawal_backs_off_between_retries_and_always_reports_an_outcome():
    import threading
    from controlplane.scenarios.library import _withdraw

    class Retry(Exception):
        sqlstate = "40001"

    class Cur:
        def __init__(self, fails):
            self.fails, self.last = fails, ""

        def execute(self, sql, params=None):
            self.last = sql
            if sql.startswith("SELECT") and self.fails:
                self.fails -= 1
                raise Retry("ReadWithinUncertaintyIntervalError: restart transaction")

        def fetchone(self):
            return (0,)  # the other withdrawal already took the money

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    sleeps = []
    for fails, expected in ((6, "declined"), (99, "gave up")):
        cur = Cur(fails)
        conn = SimpleNamespace(cursor=lambda cur=cur: cur, close=lambda: None)
        ctx = SimpleNamespace(connect=lambda **kw: conn, sleep=sleeps.append)
        out = {}
        _withdraw(ctx, "SERIALIZABLE", "savings", threading.Barrier(1), out)
        assert out["savings"].startswith(expected), out
    assert sleeps and all(s > 0 for s in sleeps)  # never retries back to back


def _voter_ctx(ranges, nodes=((1, "us-east-1"), (2, "us-east-1"), (3, "us-west-2"), (4, "us-west-2")), refuse=0,
               goal="region"):
    """A cluster whose ranges have these voters, on this survival goal. refuse: how many statements it refuses first,
    the way CockroachDB refuses one that needs an answer from a node that is down or still coming back."""
    import itertools
    topo = SimpleNamespace(nodes=[SimpleNamespace(name=f"n{i}", region=r) for i, r in nodes], survival_goal=goal)
    ticks = itertools.count(step=100.0)
    asked = []

    def query(sql, host=None, **kw):
        asked.append(sql)
        if len(asked) <= refuse:
            raise RuntimeError("An error has occurred while fetching span stats.")
        if "gossip_nodes" in sql:
            return [(i, f"n{i}:26257") for i, _ in nodes]
        if "range_id" in sql:
            return [(100 + k, list(v)) for k, v in enumerate(ranges)]
        return [(list(v),) for v in ranges]

    return SimpleNamespace(topo=topo, query=query, clock=lambda: next(ticks), sleep=lambda s: None, asked=asked,
                           events=SimpleNamespace(publish=lambda text, level="info": None))


NINE_NODES = ((1, "us-east-1"), (2, "us-east-1"), (3, "us-east-1"), (4, "eu-west-1"), (5, "eu-west-1"), (6, "eu-west-1"),
              (7, "ap-southeast-1"), (8, "ap-southeast-1"), (9, "ap-southeast-1"))


def test_region_survival_placement_means_every_range_survives_losing_any_region():
    from controlplane.scenarios import library as L
    assert L._wait_spread(_voter_ctx([(1, 2, 4, 5, 7), (4, 5, 1, 7, 8)], NINE_NODES)) >= 0
    with pytest.raises(ScenarioError, match="spreading"):  # ZONE placement: every voter in one region
        L._wait_spread(_voter_ctx([(1, 2, 3)], NINE_NODES))
    with pytest.raises(ScenarioError, match="spreading"):  # 3 of 5 in one region: losing it loses the majority
        L._wait_spread(_voter_ctx([(1, 2, 3, 4, 7)], NINE_NODES))


def test_the_placement_waits_read_the_ranges_without_their_details():
    """SHOW RANGES ... WITH DETAILS needs statistics from every node, and CockroachDB refuses the whole statement while
    one of them is down or still coming back: "An error has occurred while fetching span stats". These waits run
    right after a region has been recovered, and all they read is voting_replicas, which the plain statement has."""
    from controlplane.scenarios import library as L
    spread, voters = _voter_ctx([(1, 2, 4, 5, 7)], NINE_NODES), _voter_ctx([(1, 2), (3, 4)], goal="zone")
    L._wait_spread(spread)
    L._wait_voters(voters, "us-east-1")
    asked = [sql for sql in spread.asked + voters.asked if "SHOW RANGES" in sql]
    assert len(asked) == 3 and not any("WITH DETAILS" in sql for sql in asked)


def test_a_look_that_is_refused_does_not_end_a_placement_wait():
    """A node that is still starting can refuse a statement. The wait is for the cluster to get somewhere, so it
    looks again; if it never gets an answer, the reason is in what the step reports."""
    from controlplane.scenarios import library as L
    assert L._wait_spread(_voter_ctx([(1, 2, 4, 5, 7)], NINE_NODES, refuse=1)) >= 0
    assert L._wait_voters(_voter_ctx([(1, 2), (3, 4)], refuse=1, goal="zone"), "us-east-1") >= 0
    with pytest.raises(ScenarioError, match="spreading.*fetching span stats"):
        L._wait_spread(_voter_ctx([(1, 2, 4, 5, 7)], NINE_NODES, refuse=10**6))
    with pytest.raises(ScenarioError, match="still moving.*fetching span stats"):
        L._wait_voters(_voter_ctx([(1, 2), (3, 4)], refuse=10**6, goal="zone"), "us-east-1")


def _moving_ctx(before, after, at, goal, nodes=NINE_NODES):
    """A cluster on this survival goal whose ranges have the voters `before` until `at` seconds have passed and `after`
    from then on. Its clock moves when a wait sleeps, and it keeps what the wait says on the stage, with the second
    it was said in."""
    now, said = [0.0], []
    topo = SimpleNamespace(nodes=[SimpleNamespace(name=f"n{i}", region=r) for i, r in nodes], survival_goal=goal)

    def query(sql, host=None, **kw):
        if "gossip_nodes" in sql:
            return [(i, f"n{i}:26257") for i, _ in nodes]
        ranges = before if now[0] < at else after
        if "range_id" in sql:
            return [(100 + k, list(v)) for k, v in enumerate(ranges)]
        return [(list(v),) for v in ranges]

    return SimpleNamespace(topo=topo, query=query, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
                           events=SimpleNamespace(publish=lambda text, level="info": said.append((now[0], text))), said=said)


SPREAD, AT_HOME = [(1, 2, 4, 5, 7), (4, 5, 1, 7, 8)], [(1, 2, 3), (4, 5, 6)]  # REGION and ZONE survival placement


def test_a_placement_wait_lasts_as_long_as_a_cluster_with_another_applications_ranges_needs():
    """A survival switch changes every database on the cluster, and a store moves one range at a time. With a few
    hundred ranges of another application beside Payments the voters were home after 220 to 340 s, and the step gave
    up at 300 and said to try again."""
    from controlplane.scenarios import library as L
    assert 400 <= L._wait_voters(_moving_ctx(SPREAD, AT_HOME, 400, "zone"), "us-east-1") < 410
    assert 400 <= L._wait_spread(_moving_ctx(AT_HOME, SPREAD, 400, "region")) < 410


def test_a_placement_that_never_comes_ends_the_wait_after_a_quarter_of_an_hour_and_says_how_far_it_got():
    from controlplane.scenarios import library as L
    never = _moving_ctx(SPREAD[:1] + AT_HOME[:1], AT_HOME, 10**6, "zone")
    with pytest.raises(ScenarioError, match=r"still moving into their home regions \(1 of 2 ranges of accounts to go\); "
                                            "try again in a minute"):
        L._wait_voters(never, "us-east-1")
    assert 900 <= never.clock() < 910
    never = _moving_ctx(AT_HOME, SPREAD, 10**6, "region")
    with pytest.raises(ScenarioError, match=r"still spreading across regions \(4 of 4 ranges of accounts and transfers to "
                                            r"go; accounts range 100 can't lose us-east-1 yet\); try again in a minute"):
        L._wait_spread(never)
    assert 900 <= never.clock() < 910


def test_a_long_placement_wait_says_on_the_stage_once_a_minute_how_many_ranges_are_still_to_move():
    """A step that says Running for minutes looks like a step that hangs."""
    from controlplane.scenarios import library as L
    ctx = _moving_ctx(SPREAD[:1] + AT_HOME[:1], AT_HOME, 130, "zone")
    L._wait_voters(ctx, "us-east-1")
    assert ctx.said == [(60, "Voting replicas are still moving into their home regions: 1 of 2 ranges of accounts to go"),
                        (120, "Voting replicas are still moving into their home regions: 1 of 2 ranges of accounts to go")]
    ctx = _moving_ctx(AT_HOME, SPREAD, 70, "region")
    L._wait_spread(ctx)
    assert ctx.said == [(60, "Replicas are still spreading across regions: 4 of 4 ranges of accounts and transfers to go")]


def test_a_placement_within_a_minute_says_nothing_on_the_stage():
    from controlplane.scenarios import library as L
    quick = _moving_ctx(SPREAD, AT_HOME, 45, "zone"), _moving_ctx(AT_HOME, SPREAD, 45, "region")
    L._wait_voters(quick[0], "us-east-1")
    L._wait_spread(quick[1])
    assert quick[0].said == quick[1].said == []


def test_a_placement_wait_ends_when_the_survival_goal_it_waits_for_is_no_longer_the_clusters():
    """A scenario that is stopped leaves its step waiting, and the next scenario begins by switching back to REGION
    survival: these voters will never get home, and the stage must not hear for a quarter of an hour that they will."""
    from controlplane.scenarios import library as L
    ctx = _moving_ctx(SPREAD, AT_HOME, 10**6, "zone")
    slept = ctx.sleep

    def sleep(seconds):
        slept(seconds)
        if ctx.clock() >= 90:
            ctx.topo.survival_goal = "region"
    ctx.sleep = sleep
    with pytest.raises(ScenarioError, match="the survival goal is no longer ZONE"):
        L._wait_voters(ctx, "us-east-1")
    assert ctx.clock() == 90 and [at for at, _ in ctx.said] == [60]


def test_the_region_step_waits_for_the_voters_not_the_lagging_counter():
    """Right after the ALTER the under-replicated counter still reads 0 (it refreshes every 10 s): the step must not
    take that for "rebalanced" while every voter is still in one region."""
    from controlplane.scenarios import library as L
    ctx = _voter_ctx([(1, 2, 3)], NINE_NODES)
    voters = ctx.query
    ctx.query = lambda sql, host=None, one=False, **kw: (0,) if "underreplicated" in sql else voters(sql, host)
    ctx.topo.survival_goal = "region"  # the switch itself is done; placement is what's left
    ctx.workload = SimpleNamespace(cross_region_pct=0, set_cross_region=lambda pct: None)
    with pytest.raises(ScenarioError, match="spreading"):
        L._region_step(ctx, {"cross_region_pct": 10})


def test_zone_vs_region_pauses_cross_region_transfers_for_the_zone_half_only():
    """Under ZONE survival a transfer to a customer in the lost region waits for it, and each Payments worker sends one
    transfer at a time: left on, those transfers hold up every region's payments, not only the lost region's."""
    workload, prov = FakeWorkload(), SimpleNamespace(topology=RESIDENCY)
    ctx = Context(provisioner=prov, chaos=FakeChaos(), elastic=FakeElastic(prov), workload=workload, operations=Operations(),
                  events=Events(), connect=RecordingDB(live=[n.name for n in RESIDENCY.nodes]).connect, lb_host="haproxy",
                  catalog=CAT, sleep=lambda s: None)
    runner = Runner(ALL, ctx, run_in_background=lambda f: f())
    runner.start("zone-vs-region", RESIDENCY, "realistic")
    runner.next()  # switch to ZONE survival
    assert workload.cross_region_pct == 0
    assert runner.status()["steps"][0]["result"]["Cross-region transfers"].startswith("paused")
    for _ in range(3):  # take down the primary, recover it, switch to REGION survival
        runner.next()
    assert workload.cross_region_pct == 10
    assert runner.status()["steps"][3]["result"]["Cross-region transfers"] == "back on: 10%"
    assert all(s["status"] == "done" for s in runner.status()["steps"][:4])
    runner.stop()

    runner.start("zone-vs-region", RESIDENCY, "realistic")
    runner.next()
    runner.stop()  # ended during the ZONE half: the share comes back anyway
    assert workload.cross_region_pct == 10


def test_zone_survival_placement_means_one_region_per_range_not_one_region_for_all():
    from controlplane.scenarios import library as L
    # REGIONAL BY ROW under ZONE survival: each partition keeps its voters in its own home region.
    assert L._wait_voters(_voter_ctx([(1, 2), (3, 4)], goal="zone"), "us-east-1") >= 0
    with pytest.raises(ScenarioError, match="still moving"):
        L._wait_voters(_voter_ctx([(1, 3), (2, 4)], goal="zone"), "us-east-1")


def test_the_zone_stall_reports_the_primarys_payments_stalled_while_other_regions_pay():
    from controlplane.scenarios import library as L
    acted = []
    status = {"history": [{"ts": t, "commits": 4} for t in range(10)],
              "by_home": {"us-west-2": {"p50_ms": 70.0, "p95_ms": 90.0, "tps": 40}, "eu-west-1": {"p50_ms": 95.0, "p95_ms": 120.0, "tps": 30}}}
    ctx = SimpleNamespace(chaos=SimpleNamespace(act=lambda *a, **k: acted.append(a)),
                          workload=SimpleNamespace(mark_failure=lambda: None, status=lambda: status), sleep=lambda s: None)
    out = L._stall(ctx, {"primary": "us-east-1"})
    assert acted == [("outage", "region", "us-east-1")]
    assert out["Payments homed in us-east-1"] == "stalled until the region returns"
    assert out["Other regions"] == "keep paying: 70/s"


def test_the_stretch_scenario_needs_a_tie_breaker():
    runner = Runner(ALL, ctx_for(AWS), run_in_background=lambda f: f())
    assert "needs a tie-breaker region: build the stretch preset" in {s["id"]: s for s in runner.catalog(AWS, "realistic")}["stretch-cloud"]["unmet"]
    assert {s["id"]: s for s in runner.catalog(STRETCH, "realistic")}["stretch-cloud"]["unmet"] == []


def test_the_stretch_scenario_loses_a_whole_cloud_then_only_the_tie_breaker():
    chaos, prov = FakeChaos(), SimpleNamespace(topology=STRETCH)
    db = RecordingDB(live=[n.name for n in STRETCH.nodes])
    ctx = Context(provisioner=prov, chaos=chaos, elastic=FakeElastic(prov), workload=FakeWorkload(), operations=Operations(),
                  events=Events(), connect=db.connect, lb_host="haproxy", catalog=CAT, sleep=lambda s: None)
    runner = Runner(ALL, ctx, run_in_background=lambda f: f())
    runner.start("stretch-cloud", STRETCH, "realistic")
    steps = [s for s in ALL if s.id == "stretch-cloud"][0].steps
    for _ in steps:
        runner.next()
    status = runner.status()
    assert all(s["status"] == "done" for s in status["steps"]), status["steps"]
    outages = [a for a in chaos.acts if a[0] in ("outage", "recover") and a[1] == "region"]
    assert outages == [("outage", "region", "us-east-1"), ("recover", "region", "us-east-1"),
                       ("outage", "region", "us-east4"), ("recover", "region", "us-east4")]
    captions = " ".join(s["caption"] for s in status["steps"])
    assert "AWS" in captions and "us-east4" in captions and "{" not in captions
    runner.stop()


def _stretch_ctx(db, chaos, clock=None):
    prov = SimpleNamespace(topology=STRETCH)
    t = [0.0]
    return Context(provisioner=prov, chaos=chaos, elastic=FakeElastic(prov), workload=FakeWorkload(), operations=Operations(),
                   events=Events(), connect=db.connect, lb_host="haproxy", catalog=CAT,
                   sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])


def test_bringing_a_cloud_back_waits_until_it_is_live_and_caught_up():
    """The tie-breaker step comes next, and losing it is only harmless once AWS votes again with current copies.
    Restarting the containers takes a second; the nodes rejoin a few seconds later, and CockroachDB's store status
    (written every 10 s) shows the missing copies back only after that."""
    names = [n.name for n in STRETCH.nodes]
    aws = {n.name for n in STRETCH.nodes if n.region == "us-east-1"}
    rejoining = iter([
        [(f"{n}:26257", n not in aws, 60.0) for n in names],  # AWS not live yet
        [(f"{n}:26257", n not in aws, 60.0) for n in names],
        [(f"{n}:26257", True, 3.0 if n in aws else 60.0) for n in names],  # live, but its store status isn't in yet
    ])
    db = RecordingDB(live=names)
    db.nodes = lambda: next(rejoining, [(f"{n}:26257", True, 60.0) for n in names])
    health = iter([(0, 106, 0), (0, 0, 4)])  # copies missing, then copies waiting for a snapshot
    db.store_health = lambda: next(health, (0, 0, 0))
    chaos = FakeChaos()
    runner = Runner(ALL, _stretch_ctx(db, chaos), run_in_background=lambda f: f())
    runner.start("stretch-cloud", STRETCH, "realistic")
    for _ in range(4):  # start payments, take down us-east-1, measure, bring us-east-1 back
        runner.next()
    back = runner.status()["steps"][3]
    assert back["status"] == "done", back
    assert back["result"]["Recovered"] == "us-east-1" and back["result"]["Caught up in"].endswith(" s"), back["result"]
    assert next(rejoining, None) is None and next(health, None) is None  # it kept checking until the cluster was whole


def test_the_tie_breaker_stays_up_until_the_rest_of_the_cluster_is_whole():
    """If AWS is still rejoining, losing the tie-breaker would leave Azure alone with 2 of 5 copies: no majority."""
    names = [n.name for n in STRETCH.nodes]
    aws = {n.name for n in STRETCH.nodes if n.region == "us-east-1"}
    db = RecordingDB(live=names)
    db.nodes = lambda: [(f"{n}:26257", n not in aws, 60.0) for n in names]  # AWS never rejoins
    chaos = FakeChaos()
    runner = Runner(ALL, _stretch_ctx(db, chaos), run_in_background=lambda f: f())
    runner.start("stretch-cloud", STRETCH, "realistic")
    for _ in range(5):  # ... bring us-east-1 back, take down us-east4
        runner.next()
    steps = runner.status()["steps"]
    assert steps[3]["status"] == "failed" and "us-east-1a-n1" in steps[3]["error"], steps[3]
    assert steps[4]["status"] == "failed" and "majority" in steps[4]["error"], steps[4]
    assert ("outage", "region", "us-east4") not in chaos.acts


def test_retries_are_counted_from_the_failure_not_over_the_last_minute():
    """After a cloud comes back, the next failure's result must not inherit the retries of the one before."""
    from controlplane.scenarios.library import _wait_recovery
    history = [{"ts": t, "commits": 250, "retries": 5 if t < 1000 else 0, "errors": 0} for t in range(950, 1010)]
    workload = SimpleNamespace(check_invariant=lambda: None,
                               status=lambda: {"recovery_s": 0.0, "money_lost": 0, "failure_at": 1000.4,
                                               "history": history})
    result = _wait_recovery(ctx_for(STRETCH, workload=workload))
    assert result["Recovery time"] == "0 s" and result["Transfers retried"] == 0, result


def test_what_to_look_at_is_filled_in_like_the_caption():
    # the stage shows each step's observe line under the caption: no raw {placeholders} on the big screen
    prov = SimpleNamespace(topology=AWS9)
    ctx = Context(provisioner=prov, chaos=FakeChaos(), elastic=FakeElastic(prov), workload=FakeWorkload(), operations=Operations(),
                  events=Events(), connect=RecordingDB().connect, lb_host="haproxy", catalog=CAT, sleep=lambda s: None)
    runner = Runner(ALL, ctx, run_in_background=lambda f: f())
    runner.start("survive-region", AWS9, "realistic")
    assert runner.status()["steps"][1]["observe"] == "Every node in us-east-1 is gone. Leaseholders move to surviving regions."
    runner.stop()


def test_domiciling_checks_each_customer_once_payments_have_recovered(monkeypatch):
    """Losing a region stalls the whole cluster for a few seconds while the leaders it held are re-elected. A customer
    in a healthy region must not be reported as waiting for their region because the check raced that."""
    from controlplane.scenarios import library as L
    status = {"recovery_s": None, "money_lost": 0, "history": [], "failure_at": 1.0}
    asked = []

    def workload_status():
        asked.append(1)
        if len(asked) >= 3:
            status["recovery_s"] = 6.0   # payments are back after a few polls
        return status

    written = []   # (region, had payments recovered when this customer was written?)
    monkeypatch.setattr(L, "_write", lambda ctx, region, name, seconds=6:
                        written.append((region, status["recovery_s"] is not None)) or "committed")
    ctx = SimpleNamespace(chaos=SimpleNamespace(act=lambda *a, **k: None), sleep=lambda s: None, clock=lambda: 0.0,
                          workload=SimpleNamespace(mark_failure=lambda: None, status=workload_status, check_invariant=lambda: None))
    regions = ["us-east-1", "us-west-2", "eu-west-1"]
    out = L._domicile_region_down(ctx, {"abroad": "eu-west-1", "regions": regions, "people": {r: [("P", "c")] for r in regions}})
    assert [r for r, _ in written] == regions
    assert all(recovered for _, recovered in written), written
    assert out["Payments"] == "recovered in 6 s, $0 lost"


def test_the_changefeed_scenario_times_the_pause_by_the_rows_not_by_checkpoints():
    """On a 9-node, three-region cluster checkpoints arrived about every 30 s: the step waited its full two minutes
    for one and reported a 0.0 s pause. It now waits for the rows to stop and start again."""
    from controlplane.scenarios import library as L
    clock = [100.0]
    feed = iter([{"events": 500, "idle_s": 0.1, "max_pause_s": 0.3},     # the crash hasn't bitten yet
                 {"events": 500, "idle_s": 4.0, "max_pause_s": 4.0},     # the stream stands still
                 {"events": 500, "idle_s": 11.0, "max_pause_s": 11.0},
                 {"events": 900, "idle_s": 0.2, "max_pause_s": 14.5}])   # another node picked it up
    last = {}
    cdc = SimpleNamespace(status=lambda: last.update(next(feed, last)) or dict(last), mark=lambda: None)
    ctx = SimpleNamespace(cdc=cdc, clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                          query=lambda sql, one=False: (4,))
    out = L._cdc_resume(ctx, {"job": 7, "crashed_at": 100.0, "events_at_crash": 500})
    assert out["Longest pause in the stream"] == "14.5 s" and out["Resumed on node"] == 4 and out["Events received"] == 900
    assert clock[0] < 100.0 + 30     # it did not sit out a deadline


def test_regional_by_row_promises_local_reads_not_local_write_speed():
    """Measured on a REGION-survival cluster: a row read at home takes 1-3 ms, but a write at home takes 60-90 ms,
    because a second region confirms it. The summary on the stage must not promise 1-2 ms writes."""
    summary = next(s for s in ALL if s.id == "regional-by-row").summary
    assert "writes in ~1-2 ms" not in summary
    assert "reads in ~1-2 ms" in summary and "home region" in summary


def test_data_domiciling_gives_every_region_its_own_customers():
    """The default AWS regions put two on one continent (N. Virginia and Oregon). They must not share the same people:
    results are shown per customer, so one region's Maya would replace the other's."""
    from controlplane.scenarios import library as L
    state = {}
    L._domicile_prepare(ctx_for(AWS9), state)
    assert state["regions"] == ["us-east-1", "us-west-2", "eu-west-1"]
    everyone = [person for region in state["regions"] for person in state["people"][region]]
    assert len(set(everyone)) == len(everyone) == 9, everyone
    assert state["people"]["us-east-1"][0] == ("Maya", "New York")       # the first region on a continent keeps its names
    assert state["people"]["eu-west-1"][0] == ("Aoife", "Dublin")
    assert {city for _, city in state["people"]["us-west-2"]} == {"Oregon"}   # the second one is named after its place
    assert state["abroad"] == "eu-west-1" and state["abroad_customer"] == "Aoife"


def test_data_domiciling_needs_three_regions_two_of_them_with_three_nodes():
    pass
    runner = Runner(ALL, ctx_for(AWS), run_in_background=lambda f: f())
    reason = "needs 3+ regions, two of them with 3 nodes each: build the residency preset"
    assert {s["id"]: s for s in runner.catalog(AWS, "realistic")}["data-domicile"]["unmet"] == [reason]
    # two regions can't work: one of them always holds the majority of the cluster's own data
    two = parse_preset("two", {"regions": [{"name": "us-east-1", "provider": "aws", "nodes": 3, "primary": True},
                                           {"name": "eu-west-1", "provider": "aws", "nodes": 3}]}, CAT, **KW)
    assert reason in {s["id"]: s for s in runner.catalog(two, "realistic")}["data-domicile"]["unmet"]
    assert {s["id"]: s for s in runner.catalog(RESIDENCY, "realistic")}["data-domicile"]["unmet"] == []


def test_data_domiciling_keeps_each_customer_at_home_then_pauses_only_the_lost_region():
    db, chaos, prov = RecordingDB(), FakeChaos(), SimpleNamespace(topology=RESIDENCY)
    ctx = Context(provisioner=prov, chaos=chaos, elastic=FakeElastic(prov), workload=FakeWorkload(), operations=Operations(),
                  events=Events(), connect=db.connect, lb_host="haproxy", catalog=CAT, sleep=lambda s: None)
    runner = Runner(ALL, ctx, run_in_background=lambda f: f())
    runner.start("data-domicile", RESIDENCY, "realistic")
    for _ in [s for s in ALL if s.id == "data-domicile"][0].steps:
        runner.next()
    status = runner.status()
    assert all(s["status"] == "done" for s in status["steps"]), status["steps"]
    sql = db.sql
    # its own database across the three regions, ZONE survival, no secondary region (unsupported with domiciling)
    assert 'CREATE DATABASE residency PRIMARY REGION "us-east-1" REGIONS "eu-west-1", "ap-southeast-1" SURVIVE ZONE FAILURE' in sql
    assert not any("SECONDARY REGION" in q for q in sql if "residency" in q)
    # the table's region type must come from the residency database, not the session's default (chaos)
    create = next(i for i, q in enumerate(sql) if q.startswith("CREATE TABLE residency.customers"))
    assert "USE residency" in sql[:create]
    on = sql.index("SET enable_super_regions = 'on'")
    for name, region in (("americas", "us-east-1"), ("europe", "eu-west-1"), ("asia_pacific", "ap-southeast-1")):
        assert sql.index(f'ALTER DATABASE residency ADD SUPER REGION "{name}" VALUES "{region}"') > on
    # the farthest region from the primary loses a node, then the whole region
    crashed = [a for a in chaos.acts if a[0] == "crash"]
    assert len(crashed) == 1 and crashed[0][2].startswith("ap-southeast-1")
    assert ("recover", "node", crashed[0][2]) in chaos.acts
    assert chaos.acts.index(("outage", "region", "ap-southeast-1")) < chaos.acts.index(("recover", "region", "ap-southeast-1"))
    assert status["steps"][1]["result"]["Copies outside their home region"] == "0"
    runner.stop()
    assert "DROP DATABASE IF EXISTS residency CASCADE" in db.sql


def test_default_placement_is_three_copies_at_home_plus_one_read_only_copy_per_other_region():
    from controlplane.scenarios.library import _default_placed, _where
    regions = ["us-east-1", "eu-west-1", "ap-southeast-1"]
    assert _default_placed("us-east-1", ["us-east-1"] * 3 + ["eu-west-1", "ap-southeast-1"], regions)
    # which other region holds each read-only copy can take minutes to even out; the count is what the step shows
    assert _default_placed("us-east-1", ["us-east-1"] * 3 + ["ap-southeast-1"] * 2, regions)
    assert not _default_placed("us-east-1", ["us-east-1"] * 2 + ["eu-west-1", "ap-southeast-1"], regions)
    assert not _default_placed("us-east-1", ["us-east-1"] * 3 + ["eu-west-1"], regions)
    assert _where("eu-west-1", ["eu-west-1"] * 3 + ["ap-southeast-1"] * 2) == "3 in eu-west-1, 2 outside"
    assert _where("eu-west-1", ["eu-west-1"] * 3) == "3 in eu-west-1, none outside"


# -- elastic scale: what the steps say about Payments is what Payments did --

class HomedPayments:
    """Payments as the Elastic scale steps see it: which regions it homes customers in, and whether it runs."""
    def __init__(self, regions, running=True):
        self.regions, self.running = list(regions), running

    def status(self):
        return {"running": self.running, "homing": {"on": True, "regions": list(self.regions)}}


def elastic_ctx(payments, change):
    """A context whose elastic change does `change(payments)` when a region is added or removed."""
    elastic = SimpleNamespace(add_region=lambda *a, **k: change(payments), remove_region=lambda *a, **k: change(payments))
    ctx = ctx_for(AWS9, elastic=elastic, workload=payments)
    ctx.wait_operation = lambda *a, **k: None
    return ctx


def test_adding_a_region_reports_that_payments_serve_it_only_when_they_do():
    from controlplane.scenarios import library as L
    state = {"new_region": "ap-northeast-1", "provider": "aws"}
    took_it = elastic_ctx(HomedPayments(["us-east-1"]), lambda p: p.regions.append("ap-northeast-1"))
    assert L._add_region(took_it, state) == {"New region": "ap-northeast-1", "Nodes": 3, "Payments": "now serve customers there"}
    left_alone = elastic_ctx(HomedPayments(["us-east-1"], running=False), lambda p: None)  # stopped: nothing moves
    assert L._add_region(left_alone, state) == {"New region": "ap-northeast-1", "Nodes": 3}


def test_removing_a_region_reports_that_payments_kept_running_only_when_they_did():
    from controlplane.scenarios import library as L
    state = {"new_region": "ap-northeast-1"}
    moved = elastic_ctx(HomedPayments(["us-east-1", "ap-northeast-1"]), lambda p: p.regions.remove("ap-northeast-1"))
    assert L._remove_region(moved, state) == {"Removed": "ap-northeast-1", "Payments": "kept running: its customers moved first"}
    nothing_there = elastic_ctx(HomedPayments(["us-east-1"]), lambda p: None)
    assert L._remove_region(nothing_there, state) == {"Removed": "ap-northeast-1"}
    stopped = HomedPayments(["us-east-1", "ap-northeast-1"], running=False)
    assert L._remove_region(elastic_ctx(stopped, lambda p: p.regions.remove("ap-northeast-1")), state) == {"Removed": "ap-northeast-1"}


def test_the_elastic_steps_work_with_a_workload_that_reports_no_homing():
    from controlplane.scenarios import library as L
    ctx = ctx_for(AWS9, elastic=FakeElastic(SimpleNamespace(topology=AWS9)), workload=FakeWorkload())
    ctx.wait_operation = lambda *a, **k: None
    assert L._add_region(ctx, {"new_region": "ap-northeast-1", "provider": "aws"}) == {"New region": "ap-northeast-1", "Nodes": 3}
    assert L._remove_region(ctx, {"new_region": "ap-northeast-1"}) == {"Removed": "ap-northeast-1"}


def test_the_elastic_steps_wait_as_long_as_a_drain_under_load_takes():
    """With Payments running, a region's replicas took 866 s to leave in a trial and longer while a video was being
    recorded. The default 15 minutes failed the step although the removal went on to finish."""
    from controlplane.scenarios import library as L
    waits = []
    ctx = elastic_ctx(HomedPayments(["us-east-1"]), lambda p: None)
    ctx.elastic.decommission = lambda *a, **k: None
    ctx.wait_operation = lambda timeout=900: waits.append(timeout)
    L._remove_region(ctx, {"new_region": "ap-northeast-1"})
    L._decommission(ctx, {"added_node": "us-east-1a-n4"})
    assert len(waits) == 2 and all(seconds >= 1800 for seconds in waits)


# -- agents race for one budget: fifty read-decide-write transactions against one row --

class BudgetDB:
    """One budget row, with the two behaviours that matter. READ COMMITTED: an UPDATE adds to whatever is there now,
    however old the reader's view was. SERIALIZABLE: an UPDATE by a transaction whose read is stale gets a retry error
    (40001), as CockroachDB returns. refuse: which connections fail, counted from 1 in the order they are opened."""
    def __init__(self, limit=10_000, refuse=()):
        import threading
        self.lock, self.spent, self.limit, self.version, self.refuse = threading.Lock(), 0, limit, 0, set(refuse)
        self.opened = 0

    def connect(self, host=None, **kw):
        db = self
        with db.lock:
            db.opened += 1
            if db.opened in db.refuse:
                raise OSError("connection refused")

        class Retry(Exception):
            sqlstate = "40001"

        class Cur:
            isolation, seen, row = "", None, None

            def execute(self, sql, params=None):
                with db.lock:
                    if sql.startswith("BEGIN"):
                        self.isolation, self.seen = sql.rsplit("LEVEL ", 1)[1], None
                    elif sql.startswith("SELECT"):
                        self.row, self.seen = (db.spent, db.limit), db.version
                    elif sql.startswith("UPDATE"):
                        if self.isolation == "SERIALIZABLE" and self.seen != db.version:
                            raise Retry("restart transaction: TransactionRetryWithProtoRefreshError: WriteTooOldError")
                        db.spent += int(sql.split("spent + ")[1].split()[0])
                        db.version += 1
                    elif sql.startswith("UPSERT"):
                        db.spent, db.version = 0, db.version + 1

            def fetchone(self):
                return self.row

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return SimpleNamespace(cursor=Cur, close=lambda: None)


def budget_ctx(db, sleeps=None):
    ctx = ctx_for(AWS9, connect=db.connect)
    ctx.sleep = (sleeps.append if sleeps is not None else (lambda s: None))
    return ctx


def test_read_committed_lets_fifty_agents_overspend_one_budget():
    from controlplane.scenarios import library as L
    db = BudgetDB()
    out = L._budget_race("READ COMMITTED")(budget_ctx(db), {})
    assert db.spent == 12_500  # every agent saw money left, so every agent spent: nothing stopped them
    assert out == {"Agents approved": "50 of 50", "Declined": 0, "Conflicts retried": 0,
                   "Spent": "$12,500 of $10,000", "Budget": "OVERSPENT by $2,500 ✗"}


def test_serializable_makes_colliding_agents_retry_and_the_budget_holds():
    from controlplane.scenarios import library as L
    db, sleeps = BudgetDB(), []
    out = L._budget_race("SERIALIZABLE")(budget_ctx(db, sleeps), {})
    assert db.spent == 10_000
    assert out["Agents approved"] == "40 of 50" and out["Declined"] == 10
    assert out["Spent"] == "$10,000 of $10,000" and out["Budget"] == "held ✓"
    assert out["Conflicts retried"] > 0 and len(sleeps) == out["Conflicts retried"]  # each retry waits first
    assert all(s > 0 for s in sleeps)


def test_the_race_starts_from_a_fresh_budget_each_time():
    from controlplane.scenarios import library as L
    db = BudgetDB()
    ctx = budget_ctx(db)
    L._budget_race("READ COMMITTED")(ctx, {})
    assert L._budget_race("SERIALIZABLE")(ctx, {})["Spent"] == "$10,000 of $10,000"


def test_an_agent_that_cannot_connect_does_not_hold_up_the_race():
    """All fifty wait until each has read the budget. One that never arrives must not leave the others waiting."""
    import time
    from controlplane.scenarios import library as L
    db = BudgetDB(refuse={2})  # the first connection resets the budget; the second is one of the agents
    started = time.monotonic()
    out = L._budget_race("READ COMMITTED")(budget_ctx(db), {})
    assert time.monotonic() - started < 10
    approved = int(out["Agents approved"].split()[0])
    assert out["No outcome"] == 1 and approved + out["Declined"] == 49


def test_an_agent_that_keeps_colliding_gives_up_with_a_reason_instead_of_hanging():
    import threading
    from controlplane.scenarios import library as L

    class Retry(Exception):
        sqlstate = "40001"

    class Cur:
        def execute(self, sql, params=None):
            if sql.startswith("UPDATE"):
                raise Retry("restart transaction")

        def fetchone(self):
            return (0, 10_000)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    sleeps, out, retries = [], {}, {}
    ctx = SimpleNamespace(connect=lambda host=None, **kw: SimpleNamespace(cursor=Cur, close=lambda: None), sleep=sleeps.append)
    L._spend(ctx, "SERIALIZABLE", 7, threading.Barrier(1), out, retries)
    assert out[7].startswith("gave up") and retries[7] == len(sleeps) > 10


def test_the_budget_scenario_is_offered_next_to_write_skew():
    ids = [s.id for s in ALL]
    assert ids.index("agent-budget") == ids.index("write-skew") + 1
    budget = next(s for s in ALL if s.id == "agent-budget")
    assert [step.label for step in budget.steps] == ["Race under READ COMMITTED", "Race under SERIALIZABLE"]
    assert "$10,000" in budget.summary and "Fifty agents" in budget.summary


def test_the_agents_connect_next_to_the_budget_in_the_primary_region():
    from controlplane.scenarios import library as L
    hosts = []
    db = BudgetDB()
    ctx = ctx_for(AWS9, connect=lambda host=None, **kw: (hosts.append(host), db.connect(host, **kw))[1],
                  chaos=SimpleNamespace(down_nodes=lambda: set(), flags=lambda: {}))
    ctx.sleep = lambda s: None
    state = {}
    L._budget_prepare(ctx, state)
    primary = [n.ip for n in AWS9.nodes if n.region == AWS9.primary.name]
    assert state["budget_gateway"] in primary
    del hosts[:]
    L._budget_race("READ COMMITTED")(ctx, state)
    assert hosts.count(state["budget_gateway"]) == 50  # every agent; the reset and the final read use the load balancer
    down = ctx_for(AWS9, connect=db.connect, chaos=SimpleNamespace(down_nodes=lambda: {n.name for n in AWS9.nodes}, flags=lambda: {}))
    L._budget_prepare(down, state)
    assert state["budget_gateway"] is None  # no live node in the primary region: the load balancer decides
