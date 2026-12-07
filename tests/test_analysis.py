import pytest

from chronoscope import analysis
from chronoscope.model import ModelError, from_dict


def sysd(*tasks, **system):
    system.setdefault("release_jitter", 0)
    return from_dict({"system": {"name": "t", **system}, "tasks": list(tasks)})


def test_textbook_rta():
    # Classic example: T=(7,12,20), C=(3,3,5) -> R=(3,6,20)
    s = sysd({"name": "a", "period": 7, "wcet": 3},
             {"name": "b", "period": 12, "wcet": 3},
             {"name": "c", "period": 20, "wcet": 5})
    a = analysis.analyze(s)
    assert [r.task.name for r in a.results] == ["a", "b", "c"]  # deadline-monotonic
    assert [r.response for r in a.results] == [3, 6, 20]
    assert a.schedulable


def test_release_jitter():
    # Same set with J = 1 ms (one QNX clock tick): R = (4, 7, 21) -> c misses D=20.
    s = sysd({"name": "a", "period": 7, "wcet": 3},
             {"name": "b", "period": 12, "wcet": 3},
             {"name": "c", "period": 20, "wcet": 5}, release_jitter=1)
    a = analysis.analyze(s)
    assert a.jitter == 1
    assert [r.response for r in a.results] == [4, 7, None]
    assert not a.schedulable
    # an explicit override (e.g. measured clock period) wins
    assert analysis.analyze(s, jitter=0).schedulable


def test_default_jitter_is_one_tick():
    s = from_dict({"tasks": [{"name": "a", "period": 10, "wcet": 2}]})
    assert s.release_jitter is None and s.jitter == 1.0
    assert analysis.analyze(s).results[0].response == 3


def test_unschedulable_detected():
    s = sysd({"name": "a", "period": 4, "wcet": 2},
             {"name": "b", "period": 6, "wcet": 3})   # U = 1.0, b misses
    a = analysis.analyze(s)
    assert a.result("a").response == 2
    assert a.result("b").response is None
    assert not a.schedulable


def test_explicit_priorities_override_deadline_order():
    s = sysd({"name": "slow", "period": 50, "wcet": 10, "priority": 40},
             {"name": "fast", "period": 10, "wcet": 2, "priority": 20})
    a = analysis.analyze(s)
    assert a.results[0].task.name == "slow"
    assert a.result("fast").response is None   # starved by the 10 ms job


def test_equal_priorities_rejected():
    s = sysd({"name": "a", "period": 10, "wcet": 1, "priority": 20},
             {"name": "b", "period": 20, "wcet": 1, "priority": 20})
    with pytest.raises(ValueError, match="share priority"):
        analysis.analyze(s)


def test_sensitivity_is_the_exact_breaking_point():
    s = sysd({"name": "a", "period": 7, "wcet": 3},
             {"name": "b", "period": 12, "wcet": 3},
             {"name": "c", "period": 20, "wcet": 5})
    k = analysis.sensitivity(s, "c")
    assert k == pytest.approx(1.0, abs=1e-3)       # c is exactly at its deadline
    k = analysis.sensitivity(s, "b")
    assert analysis.analyze(s.scaled({"b": k * 0.999})).schedulable
    assert not analysis.analyze(s.scaled({"b": k * 1.01})).schedulable


def test_scaling_unknown_task_is_an_error():
    s = sysd({"name": "a", "period": 7, "wcet": 3})
    with pytest.raises(ModelError):
        s.scaled({"nope": 2})


@pytest.mark.parametrize("bad, msg", [
    ({"name": "x", "period": 10, "wcet": 11}, "exceeds deadline"),
    ({"name": "x", "period": 10, "wcet": 1, "deadline": 12}, "deadline > period"),
    ({"name": "1x", "period": 10, "wcet": 1}, "C identifier"),
    ({"name": "x", "period": -1, "wcet": 1}, "> 0"),
    ({"name": "x", "period": 10, "wcet": 1, "priority": 300}, "priority"),
])
def test_validation(bad, msg):
    with pytest.raises(ModelError, match=msg):
        sysd(bad)


# --- message-passing servers -------------------------------------------------

def bbw(inherit=True):
    """hi calls bus 0.2; mid does not; lo calls bus 2.0."""
    return from_dict({
        "system": {"name": "t", "release_jitter": 0},
        "servers": [{"name": "bus", "priority": 10, "inherit": inherit}],
        "tasks": [
            {"name": "hi", "period": 5, "wcet": 0.5, "priority": 60,
             "calls": [{"server": "bus", "wcet": 0.2}]},
            {"name": "mid", "period": 10, "wcet": 1, "priority": 50},
            {"name": "lo", "period": 100, "wcet": 5, "priority": 40,
             "calls": [{"server": "bus", "wcet": 2.0}]},
        ]})


def test_call_cost_counts_towards_client():
    s = bbw()
    assert s.task("hi").cost == 0.7 and s.task("lo").cost == 7.0
    assert abs(s.utilization - (0.7 / 5 + 1 / 10 + 7 / 100)) < 1e-12


def test_priority_inheritance_blocking_and_push_through():
    a = analysis.analyze(bbw())
    hi, mid, lo = a.results
    assert hi.blocking == 2.0            # lo holds the bus
    assert mid.blocking == 2.0           # push-through: bus boosted to 60 above mid
    assert lo.blocking == 0.0
    assert hi.response == 2.7            # 0.7 + 2.0
    assert mid.response == 3.7           # 1 + 2 + 0.7
    assert not hi.inversion and a.schedulable


def test_fixed_priority_server_inverts():
    a = analysis.analyze(bbw(inherit=False))
    hi, mid, lo = a.results
    assert hi.inversion == ("mid", "lo")
    assert mid.blocking == 0.0           # bus at prio 10 cannot block mid
    assert hi.blocking == 2.0
    # hi: 0.7 + B 2 + mid 1 + lo 7 = 10.7 > 5 -> miss
    assert hi.response is None and not a.schedulable


def test_unknown_server_rejected():
    with pytest.raises(ModelError, match="server"):
        from_dict({"tasks": [{"name": "a", "period": 10, "wcet": 1,
                              "calls": [{"server": "nope", "wcet": 1}]}]})


def test_chain_latency():
    s = from_dict({"system": {"name": "t", "release_jitter": 0},
                   "tasks": [{"name": "a", "period": 10, "wcet": 2},
                             {"name": "b", "period": 20, "wcet": 3}],
                   "chains": [{"name": "c", "tasks": ["a", "b"], "deadline": 15}]})
    a = analysis.analyze(s)
    # R_a = 2, R_b = 5 -> L = (T_a 10 + R_a 2) + R_b 5 = 17 > 15
    assert a.chains[0].latency == 17
    assert not a.chains[0].ok and not a.schedulable
    assert all(r.schedulable for r in a.results)


def test_tasks_below_an_overloaded_task_have_no_bound():
    s = sysd({"name": "a", "period": 4, "wcet": 3, "priority": 30},
             {"name": "b", "period": 5, "wcet": 2, "priority": 20},
             {"name": "c", "period": 100, "wcet": 1, "priority": 10})
    a = analysis.analyze(s)
    ra, rb, rc = a.results
    assert ra.schedulable and not rb.schedulable and not rb.unbounded
    assert rc.response is None and rc.unbounded    # b's backlog: no valid bound for c


# --- partitioned multicore ----------------------------------------------------

def dual(inherit=True):
    """CPU0: hi (calls bus on CPU1), lo0.  CPU1: x, server bus."""
    return from_dict({
        "system": {"name": "t", "release_jitter": 0},
        "servers": [{"name": "bus", "priority": 10, "inherit": inherit, "cpu": 1}],
        "tasks": [
            {"name": "hi", "period": 10, "wcet": 1, "priority": 60, "cpu": 0,
             "calls": [{"server": "bus", "wcet": 1}]},
            {"name": "x", "period": 5, "wcet": 1, "priority": 50, "cpu": 1},
            {"name": "lo0", "period": 20, "wcet": 4, "priority": 40, "cpu": 0},
        ]})


def test_multicore_remote_call():
    s = dual()
    assert s.cpus == [0, 1] and s.multicore
    a = analysis.analyze(s)
    hi, x, lo0 = (a.result(n) for n in ("hi", "x", "lo0"))
    # hi: own 1 + remote call 1 (runs on CPU1 at prio 60, nothing above it)
    assert hi.remote == 1 and hi.response == 2
    # x on CPU1 is preempted by the bus serving hi at prio 60 (jitter R_hi - 1 = 1)
    assert x.response == 2
    # lo0 on CPU0 sees hi's local 1 ms with suspension jitter 1: w = 4 + 1 = 5
    assert lo0.response == 5
    assert a.schedulable


def test_multicore_fixed_priority_remote_server_inverts():
    a = analysis.analyze(dual(inherit=False))
    hi = a.result("hi")
    assert hi.inversion == ("x",)          # x (CPU1, prio 50) runs before the bus (10)
    assert hi.remote == 2 and hi.response == 3


def test_cpu_validation():
    with pytest.raises(ModelError, match="cpu"):
        from_dict({"tasks": [{"name": "a", "period": 10, "wcet": 1, "cpu": -1}]})
