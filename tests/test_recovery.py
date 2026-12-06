"""恢复规划引擎与 /api/recovery/plan 的自测。"""

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.engine import analyze, build_plans_from_ops
from app.main import app
from app.recovery import plan_recovery, prepare_rank_snapshots

DEMO = Path(__file__).resolve().parent.parent / "samples" / "recovery-demo"
client = TestClient(app)


def _load_demo(name: str) -> dict:
    return json.loads((DEMO / name).read_text("utf-8"))


def _plan_ops(payload: dict):
    return build_plans_from_ops(payload["groups"], payload["plans"])


def _post_recovery(payload: dict):
    return client.post("/api/recovery/plan", json=payload)


# --------------------------------------------------------------------------- #
# 场景一：跨组级联回退
# --------------------------------------------------------------------------- #

def test_cross_group_fallback_selects_latest_common_point():
    payload = _load_demo("cross-group-fallback.json")
    result = plan_recovery(payload["groups"], _plan_ops(payload), payload["snapshots"])
    assert result["status"] == "recoverable"
    sel = result["selected_snapshots"]
    assert sel["r0"]["executed_calls"] == 2
    assert sel["r1"]["executed_calls"] == 4
    assert sel["r2"]["executed_calls"] == 2
    # 同组成员快照前轮数一致
    assert sel["r0"]["completed_rounds"].get("G0") == sel["r1"]["completed_rounds"].get("G0") == 1
    assert sel["r1"]["completed_rounds"].get("G1") == sel["r2"]["completed_rounds"].get("G1") == 1
    # 回退轨迹：先 G0 拉 r1，再 G1 拉 r2
    steps = {(t["rank"], t["group"], t["from_snapshot"], t["to_snapshot"])
             for t in result["fallback_trace"]}
    assert steps == {("r1", "G0", 8, 4), ("r2", "G1", 4, 2)}


def test_continuation_is_submittable_to_analyze_and_carries_line_numbers():
    payload = _load_demo("cross-group-fallback.json")
    resp = _post_recovery(payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "recoverable"
    continuation = body["continuation"]
    # 续跑请求可直接回提原分析 API，且能完整跑完
    analyzed = client.post("/api/analyze", json=continuation)
    assert analyzed.status_code == 200, analyzed.text
    report = analyzed.json()
    assert report["status"] == "completed"
    assert report["calls_read"] == body["summary"]["total_continuation_calls"] == 8
    # 每条续跑调用都带原行号，且与原计划物理位置一致
    r1_calls = continuation["plans"]["r1"]
    assert [c["line"] for c in r1_calls] == [5, 6, 7, 8]
    r2_calls = continuation["plans"]["r2"]
    assert [c["line"] for c in r2_calls] == [3, 4]
    assert body["summary"]["total_dropped_waits"] == 0


# --------------------------------------------------------------------------- #
# 场景二：无解
# --------------------------------------------------------------------------- #

def test_no_recovery_point_reports_affected_ranks_and_groups():
    payload = _load_demo("no-recovery-point.json")
    resp = _post_recovery(payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "no_recovery_point"
    assert [a["rank"] for a in body["affected_ranks"]] == ["r1"]
    assert [g["group"] for g in body["affected_groups"]] == ["G0"]
    assert all(a["reason"] for a in body["affected_ranks"])
    assert all(g["reason"] for g in body["affected_groups"])
    assert "selected_snapshots" not in body  # 无解时不返回快照/续跑


def test_engine_level_no_recovery_point():
    payload = _load_demo("no-recovery-point.json")
    result = plan_recovery(payload["groups"], _plan_ops(payload), payload["snapshots"])
    assert result["status"] == "no_recovery_point"
    assert result["affected_ranks"][0]["rank"] == "r1"


# --------------------------------------------------------------------------- #
# 场景三：非法快照 + 空等 WAIT 剔除
# --------------------------------------------------------------------------- #

def test_inflight_snapshot_invalid_and_redundant_wait_dropped():
    payload = _load_demo("dropped-wait.json")
    result = plan_recovery(payload["groups"], _plan_ops(payload), payload["snapshots"])
    assert result["status"] == "recoverable"
    # 位置 4 的快照有在途请求，被标记为非法且不参与选择
    invalid = result["invalid_snapshots"]["r0"]
    assert [x["snapshot"] for x in invalid] == [4]
    assert "在途" in invalid[0]["reason"]
    assert result["selected_snapshots"]["r0"]["executed_calls"] == 2
    # r1 从位置 4 回退到位置 2
    assert result["selected_snapshots"]["r1"]["executed_calls"] == 2
    # r0 后缀第 4 行 WAIT h0 引用快照前已等完的句柄 -> 剔除并标注原行号
    dropped = result["dropped_waits"]["r0"]
    assert dropped == [{
        "line": 4, "handle": "h0", "group": "G0", "round": 1,
        "reason": "句柄在快照前已等待完成，恢复后无需再次 WAIT",
    }]
    kept = result["continuation"]["plans"]["r0"]
    assert [c["line"] for c in kept] == [3, 5]
    assert [c["type"] for c in kept] == ["IBARRIER", "WAIT"]
    # 裁剪后续跑请求仍可被原分析接口接受并跑通
    report = client.post("/api/analyze", json=result["continuation"]).json()
    assert report["status"] == "completed"


def test_snapshot_position_4_is_precisely_inflight():
    groups = {"G0": ["r0", "r1"]}
    ops = build_plans_from_ops(groups, {
        "r0": [
            {"type": "IBARRIER", "group": "G0", "handle": "h0"},
            {"type": "WAIT", "handle": "h0"},
            {"type": "IBARRIER", "group": "G0", "handle": "h1"},
            {"type": "WAIT", "handle": "h0"},
            {"type": "WAIT", "handle": "h1"},
        ]})["r0"]
    info = prepare_rank_snapshots("r0", ops, ["G0"], [0, 2, 4, 5])
    assert [e.executed_calls for e in info.valid] == [0, 2, 5]
    assert [x["snapshot"] for x in info.invalid] == [4]


# --------------------------------------------------------------------------- #
# 最优性：选中点是分量级最大可行点（暴力枚举对照）
# --------------------------------------------------------------------------- #

def _bruteforce_max(groups, entries_by_rank, comp_ranks):
    from itertools import product
    best = None
    for combo in product(*(entries_by_rank[r] for r in comp_ranks)):
        chosen = dict(zip(comp_ranks, combo))
        ok = True
        for g, members in groups.items():
            if not all(r in chosen for r in members):
                continue
            vals = [chosen[r].group_rounds.get(g, 0) for r in members]
            if len(set(vals)) != 1:
                ok = False
                break
        if not ok:
            continue
        total = sum(e.executed_calls for e in combo)
        if best is None or total > best[0]:
            best = (total, {r: e.executed_calls for r, e in chosen.items()})
    return best


def test_selected_point_is_componentwise_maximum():
    # 交错两组的结构：r1 同时属于 G0/G1，选择互相牵制
    groups = {"G0": ["r0", "r1"], "G1": ["r1", "r2"]}
    plans = {
        "r0": [
            {"type": "IBARRIER", "group": "G0", "handle": "a"}, {"type": "WAIT", "handle": "a"},
            {"type": "IBARRIER", "group": "G0", "handle": "b"}, {"type": "WAIT", "handle": "b"},
        ],
        "r1": [
            {"type": "IBARRIER", "group": "G0", "handle": "a"}, {"type": "WAIT", "handle": "a"},
            {"type": "IBARRIER", "group": "G1", "handle": "b"}, {"type": "WAIT", "handle": "b"},
            {"type": "IBARRIER", "group": "G0", "handle": "c"}, {"type": "WAIT", "handle": "c"},
            {"type": "IBARRIER", "group": "G1", "handle": "d"}, {"type": "WAIT", "handle": "d"},
        ],
        "r2": [
            {"type": "IBARRIER", "group": "G1", "handle": "a"}, {"type": "WAIT", "handle": "a"},
            {"type": "IBARRIER", "group": "G1", "handle": "b"}, {"type": "WAIT", "handle": "b"},
        ],
    }
    snapshots = {"r0": [0, 2, 4], "r1": [0, 2, 4, 8], "r2": [0, 4]}
    ops = build_plans_from_ops(groups, plans)
    result = plan_recovery(groups, ops, snapshots)
    assert result["status"] == "recoverable"
    picked = {r: s["executed_calls"] for r, s in result["selected_snapshots"].items()}

    # 收集每个 rank 的可用条目，暴力枚举所有组合取最优
    from app.recovery import prepare_rank_snapshots
    entries = {}
    for r in plans:
        info = prepare_rank_snapshots(r, ops[r],
                                      [g for g, ms in groups.items() if r in ms],
                                      snapshots[r])
        entries[r] = info.valid
    best_total, best_pick = _bruteforce_max(groups, entries, ["r0", "r1", "r2"])
    assert sum(picked.values()) == best_total
    assert picked == best_pick


# --------------------------------------------------------------------------- #
# 规模：单 rank 上千快照
# --------------------------------------------------------------------------- #

def test_thousand_snapshots_per_rank_is_fast_and_correct():
    n_rounds = 1200
    groups = {"G0": ["r0", "r1"]}

    def make_plan(prefix_group):
        calls = []
        for i in range(n_rounds):
            calls.append({"type": "IBARRIER", "group": "G0", "handle": f"h{i}"})
            calls.append({"type": "WAIT", "handle": f"h{i}"})
        return calls

    plans = {"r0": make_plan(0), "r1": make_plan(0)}
    # 每个合法位置（偶数）都给快照：各 1201 个
    snaps = [2 * i for i in range(n_rounds + 1)]
    payload = {"groups": groups, "plans": plans,
               "snapshots": {"r0": snaps[:300], "r1": snaps}}
    ops = build_plans_from_ops(groups, plans)
    start = time.perf_counter()
    result = plan_recovery(groups, ops, payload["snapshots"])
    elapsed = time.perf_counter() - start
    assert result["status"] == "recoverable"
    assert result["selected_snapshots"]["r0"]["executed_calls"] == 2 * 299
    assert result["selected_snapshots"]["r1"]["executed_calls"] == 2 * 299
    assert elapsed < 2.0


# --------------------------------------------------------------------------- #
# 边界与错误路径
# --------------------------------------------------------------------------- #

def test_empty_plan_rank_uses_implicit_zero_snapshot():
    groups = {"G0": ["r0", "r1"]}
    plans = {
        "r0": [{"type": "IBARRIER", "group": "G0", "handle": "h0"},
               {"type": "WAIT", "handle": "h0"}],
        "r1": [],
    }
    result = plan_recovery(groups, build_plans_from_ops(groups, plans),
                           {"r0": [0, 2]})
    assert result["status"] == "recoverable"
    assert result["selected_snapshots"]["r1"]["executed_calls"] == 0
    assert result["selected_snapshots"]["r0"]["executed_calls"] == 0


def test_out_of_range_and_negative_snapshots_are_invalid_not_422():
    groups = {"G0": ["r0", "r1"]}
    plans = {
        "r0": [{"type": "IBARRIER", "group": "G0", "handle": "h0"},
               {"type": "WAIT", "handle": "h0"}],
        "r1": [{"type": "IBARRIER", "group": "G0", "handle": "h0"},
               {"type": "WAIT", "handle": "h0"}],
    }
    payload = {"groups": groups, "plans": plans,
               "snapshots": {"r0": [-1, 99], "r1": [2]}}
    body = _post_recovery(payload).json()
    # r0 位置 0 未提供，负/越界都不可用 -> 无恢复点，原因列出而非 422
    assert body["status"] == "no_recovery_point"
    assert [a["rank"] for a in body["affected_ranks"]] == ["r0"]


def test_unknown_rank_in_snapshots_is_422():
    payload = {
        "groups": {"G0": ["r0", "r1"]},
        "plans": {
            "r0": [{"type": "IBARRIER", "group": "G0", "handle": "h"}],
            "r1": [{"type": "IBARRIER", "group": "G0", "handle": "h"}],
        },
        "snapshots": {"rX": [0]},
    }
    resp = _post_recovery(payload)
    assert resp.status_code == 422
    assert "rX" in resp.json()["detail"]["error"]


def test_bad_original_plan_still_returns_422_with_line():
    payload = {
        "groups": {"G0": ["r0", "r1"]},
        "plans": {"r0": [{"type": "WAIT", "handle": "ghost"}], "r1": []},
        "snapshots": {"r0": [0]},
    }
    resp = _post_recovery(payload)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["rank"] == "r0" and detail["line"] == 1


def test_latest_snapshots_consistent_need_no_fallback():
    groups = {"G0": ["r0", "r1"]}
    plans = {
        "r0": [{"type": "IBARRIER", "group": "G0", "handle": "h0"},
               {"type": "WAIT", "handle": "h0"}],
        "r1": [{"type": "IBARRIER", "group": "G0", "handle": "h0"},
               {"type": "WAIT", "handle": "h0"}],
    }
    result = plan_recovery(groups, build_plans_from_ops(groups, plans),
                           {"r0": [0, 2], "r1": [0, 2]})
    assert result["status"] == "recoverable"
    assert result["fallback_trace"] == []
    assert result["selected_snapshots"]["r0"]["executed_calls"] == 2
    assert result["summary"]["fallback_steps"] == 0


def test_snapshot_zero_is_always_valid_restart_point():
    groups = {"G0": ["r0"]}
    plans = {"r0": [{"type": "IBARRIER", "group": "G0", "handle": "h0"}]}
    # 单成员组：发起即完成；位置 1 也合法，但仅提供 0 时应从头恢复
    result = plan_recovery(groups, build_plans_from_ops(groups, plans), {"r0": [0]})
    assert result["selected_snapshots"]["r0"]["executed_calls"] == 0
    assert result["continuation"]["plans"]["r0"][0]["line"] == 1


# --------------------------------------------------------------------------- #
# 随机化：与暴力枚举逐例对照（最优性 + 组轮次一致 + 快照合法性）
# --------------------------------------------------------------------------- #

def _random_case(seed: int):
    import random
    rng = random.Random(seed)
    ranks = ["r0", "r1", "r2", "r3"]
    # 随机生成 1~3 个组，每组 2~3 个成员
    groups = {}
    for gi in range(rng.randint(1, 3)):
        gid = f"G{gi}"
        members = rng.sample(ranks, rng.randint(2, 3))
        groups[gid] = members
    plans = {}
    for r in ranks:
        my_groups = [g for g, ms in groups.items() if r in ms]
        calls = []
        live = []
        serial = 0
        for _ in range(rng.randint(0, 10)):
            if live and rng.random() < 0.4:
                handle = live.pop(rng.randrange(len(live)))
                calls.append({"type": "WAIT", "handle": handle})
            elif my_groups:
                handle = f"h{serial}"
                serial += 1
                calls.append({"type": "IBARRIER",
                              "group": rng.choice(my_groups), "handle": handle})
                live.append(handle)
        for handle in live:
            calls.append({"type": "WAIT", "handle": handle})
        plans[r] = calls
    snapshots = {}
    ops = build_plans_from_ops(groups, plans)
    from app.recovery import prepare_rank_snapshots
    entries = {}
    for r in ranks:
        info = prepare_rank_snapshots(r, ops[r],
                                      [g for g, ms in groups.items() if r in ms],
                                      list(range(len(plans[r]) + 1)))
        entries[r] = info.valid
        # 随机抽取可用位置的子集，至少留一个（空计划 rank 由引擎隐式补 0）
        if info.valid:
            chosen = rng.sample(info.valid, rng.randint(1, len(info.valid)))
            snapshots[r] = sorted(e.executed_calls for e in chosen)
    return groups, plans, snapshots, entries


def test_randomized_matches_bruteforce():
    from itertools import product
    from app.recovery import prepare_rank_snapshots
    for seed in range(60):
        groups, plans, snapshots, _ = _random_case(seed)
        ops = build_plans_from_ops(groups, plans)
        result = plan_recovery(groups, ops, snapshots)
        # 用同样的过滤逻辑重建暴力枚举空间
        space = {}
        for r in plans:
            info = prepare_rank_snapshots(
                r, ops[r], [g for g, ms in groups.items() if r in ms],
                snapshots.get(r, []))
            space[r] = info.valid
        comp_ranks = list(plans)
        best = None
        for combo in product(*(space[r] for r in comp_ranks)):
            chosen = dict(zip(comp_ranks, combo))
            ok = True
            for g, members in groups.items():
                vals = [chosen[r].group_rounds.get(g, 0) for r in members]
                if len(set(vals)) != 1:
                    ok = False
                    break
            if ok:
                total = sum(e.executed_calls for e in combo)
                if best is None or total > best:
                    best = total
        if best is None:
            assert result["status"] == "no_recovery_point", seed
            assert result["affected_ranks"], seed
        else:
            assert result["status"] == "recoverable", seed
            picked = sum(s["executed_calls"]
                         for s in result["selected_snapshots"].values())
            assert picked == best, (seed, picked, best)
            # 同组轮次一致的不变量
            for g, members in groups.items():
                vals = {result["selected_snapshots"][r]["completed_rounds"].get(g, 0)
                        for r in members}
                assert len(vals) == 1, (seed, g)
