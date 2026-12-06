"""MPI 作业中断后的共同恢复点规划引擎。

输入沿用演练服务的通信组 ``groups`` 与各 rank 调用计划 ``plans``（已解析为
:class:`~app.engine.Op`），再附每个 rank 已落盘的快照位置——以“已执行的调用数”
表示（计划数组前缀长度，0 表示从头恢复）。

规划规则（与需求一一对应）：

* 快照前发起的请求必须都已等完：前缀中出现的每个 ``IBARRIER`` 句柄，其
  ``WAIT`` 也必须位于前缀内，否则该快照位置不可用（存在在途请求）。
* 同组成员在各自快照前完成的轮数必须一致：某 rank 快照前对组 G 发起的
  ``IBARRIER`` 次数即它在 G 上完成的轮数（合法快照保证每轮都已等完），
  同组所有成员的该计数必须相等。
* 选择能一起恢复的最晚快照：在共享通信组连成的连通分量内，从各 rank 的最新
  可用快照出发，反复把超过“组共同轮数上限”的成员回退到满足所有相邻组上限的
  最新快照，直到全部分量达成一致；该不动点即分量级最大可行点，已执行调用总数
  最大、续跑工作量最小。
* 续跑计划由快照后的调用后缀构成；后缀中的 ``WAIT`` 若引用快照前已经等完的
  句柄，则该等待在恢复后是空等，直接从续跑计划中剔除。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .engine import EngineError, Op


@dataclass(frozen=True)
class SnapshotEntry:
    """一个可用快照位置及其前缀轮次向量。"""

    executed_calls: int
    group_rounds: Dict[str, int]  # 该 rank 所属组 -> 快照前完成的轮数


@dataclass
class _RankSnapshots:
    valid: List[SnapshotEntry]                      # 按 executed_calls 升序
    invalid: List[Dict[str, object]]                # 不可用位置及原因


# --------------------------------------------------------------------------- #
# 快照位置预处理
# --------------------------------------------------------------------------- #

def _prefix_states(ops: List[Op], rank_groups: List[str]) -> Tuple[Dict[int, Dict[str, int]],
                                                                    Dict[int, bool]]:
    """单次扫描计划，得到每个前缀长度 k 的组轮次向量与快照合法性。

    复杂度 O(n)；合法性条件：前缀内所有 IBARRIER 句柄都已在前缀内被 WAIT。
    """
    rounds: Dict[str, int] = {g: 0 for g in rank_groups}
    rounds_at: Dict[int, Dict[str, int]] = {0: dict(rounds)}
    valid_at: Dict[int, bool] = {0: True}
    initiated: set = set()
    waited: set = set()
    for i, op in enumerate(ops, start=1):
        if op.kind == "IBARRIER":
            assert op.group is not None
            rounds[op.group] += 1
            initiated.add(op.handle)
        else:
            waited.add(op.handle)
        rounds_at[i] = dict(rounds)
        valid_at[i] = initiated.issubset(waited)
    return rounds_at, valid_at


def _inflight_reason(ops: List[Op], k: int) -> str:
    """说明位置 k 处仍在途（未等完）的句柄。"""
    initiated: Dict[str, Op] = {}
    waited: set = set()
    for op in ops[:k]:
        if op.kind == "IBARRIER":
            initiated[op.handle] = op
        else:
            waited.add(op.handle)
    pending = [h for h in initiated if h not in waited]
    if pending:
        op = initiated[pending[0]]
        return (f"快照位置 {k} 不可用：句柄 {pending[0]!r} 的请求在快照前发起"
                f"（组 {op.group}）但对应 WAIT 尚未执行，存在在途请求")
    return f"快照位置 {k} 不可用"


def prepare_rank_snapshots(rank: str, ops: List[Op], rank_groups: List[str],
                           raw_positions: List[int]) -> _RankSnapshots:
    """把请求中给出的快照位置清洗为可用/不可用两类。"""
    rounds_at, valid_at = _prefix_states(ops, rank_groups)
    n = len(ops)
    valid: List[SnapshotEntry] = []
    invalid: List[Dict[str, object]] = []
    seen: set = set()
    for k in sorted(raw_positions):
        if k in seen:
            continue
        seen.add(k)
        if k < 0:
            invalid.append({"snapshot": k,
                            "reason": "快照位置不能为负数（已执行调用数 >= 0）"})
        elif k > n:
            invalid.append({"snapshot": k,
                            "reason": f"快照位置越界：rank {rank} 的计划只有 {n} 条调用"})
        elif not valid_at[k]:
            invalid.append({"snapshot": k, "reason": _inflight_reason(ops, k)})
        else:
            valid.append(SnapshotEntry(k, rounds_at[k]))
    return _RankSnapshots(valid=valid, invalid=invalid)


# --------------------------------------------------------------------------- #
# 连通分量（共享通信组的 rank 互相约束）
# --------------------------------------------------------------------------- #

def _components(groups: Dict[str, List[str]], all_ranks: List[str]) -> List[List[str]]:
    adj: Dict[str, set] = {r: set() for r in all_ranks}
    for members in groups.values():
        for a in members:
            for b in members:
                if a != b:
                    adj[a].add(b)
    comps: List[List[str]] = []
    visited: set = set()
    for start in all_ranks:
        if start in visited:
            continue
        stack = [start]
        comp: List[str] = []
        while stack:
            r = stack.pop()
            if r in visited:
                continue
            visited.add(r)
            comp.append(r)
            stack.extend(sorted(adj[r] - visited))
        comps.append(sorted(comp))
    return comps


def _latest_feasible(entries: List[SnapshotEntry],
                     thresholds: Dict[str, int]) -> Optional[SnapshotEntry]:
    """返回组轮次向量逐项不超过 thresholds 的最新快照（二分查找）。

    entries 按 executed_calls 升序，前缀长度单调增加 => 每组轮数单调不减，
    因此“满足上限”的条目构成前缀，可用二分。
    """
    idx = _latest_feasible_index(entries, thresholds)
    return entries[idx] if idx >= 0 else None


def _latest_feasible_index(entries: List[SnapshotEntry],
                           thresholds: Dict[str, int]) -> int:
    """同 :func:`_latest_feasible`，返回下标；无可行条目时返回 -1。"""
    lo, hi = 0, len(entries)  # 可行区间为 [0, lo)
    while lo < hi:
        mid = (lo + hi) // 2
        vec = entries[mid].group_rounds
        if all(vec.get(g, 0) <= cap for g, cap in thresholds.items()):
            lo = mid + 1
        else:
            hi = mid
    return lo - 1


# --------------------------------------------------------------------------- #
# 主规划流程
# --------------------------------------------------------------------------- #

def plan_recovery(groups: Dict[str, List[str]],
                  plans: Dict[str, List[Op]],
                  raw_snapshots: Dict[str, List[int]]) -> dict:
    """计算共同恢复点与续跑请求；无解时返回受影响 rank/组及原因。"""
    # 汇总所有相关 rank：组成员 + 有计划的 rank。
    all_ranks: List[str] = []
    groups_of_rank: Dict[str, List[str]] = {}
    for gid, members in groups.items():
        for r in members:
            groups_of_rank.setdefault(r, []).append(gid)
            if r not in all_ranks:
                all_ranks.append(r)
    for r in plans:
        if r not in all_ranks:
            all_ranks.append(r)

    unknown = sorted(set(raw_snapshots) - set(all_ranks))
    if unknown:
        raise EngineError(
            f"快照引用了不属于任何通信组或调用计划的 rank: {unknown}",
            rank=unknown[0], source="json snapshots",
        )

    # 空计划 rank 没有任何调用，隐式停在 0，无需落盘快照。
    prepared: Dict[str, _RankSnapshots] = {}
    for r in all_ranks:
        ops = plans.get(r, [])
        positions = list(raw_snapshots.get(r, []))
        if not ops and not positions:
            prepared[r] = _RankSnapshots(
                valid=[SnapshotEntry(0, {g: 0 for g in groups_of_rank.get(r, [])})],
                invalid=[],
            )
        else:
            prepared[r] = prepare_rank_snapshots(
                r, ops, groups_of_rank.get(r, []), positions
            )

    selected: Dict[str, SnapshotEntry] = {}
    fallback_trace: List[dict] = []
    invalid_report: Dict[str, List[Dict[str, object]]] = {}
    affected_ranks: List[Dict[str, str]] = []
    affected_groups: List[Dict[str, str]] = []

    for comp in _components(groups, all_ranks):
        comp_groups = sorted({g for r in comp for g in groups_of_rank.get(r, [])})

        # 1) 没有任何可用快照的 rank 直接判失败。
        blocked = [r for r in comp if not prepared[r].valid]
        if blocked:
            for r in sorted(blocked):
                info = prepared[r]
                if info.invalid:
                    detail = "；".join(str(x["reason"]) for x in info.invalid)
                elif not plans.get(r):
                    detail = "rank 无调用计划且未提供快照位置 0"
                else:
                    detail = "未提供任何快照位置"
                affected_ranks.append({"rank": r, "reason": detail})
                invalid_report[r] = info.invalid
            for g in comp_groups:
                affected_groups.append({
                    "group": g,
                    "reason": f"成员 {sorted(blocked)} 没有可用快照，组 {g} 无法共同恢复",
                })
            continue

        # 2) 从各 rank 最新可用快照开始，按组共同上限逐级回退。
        index = {r: len(prepared[r].valid) - 1 for r in comp}

        def cur(r: str) -> SnapshotEntry:
            return prepared[r].valid[index[r]]

        def counts(r: str, g: str) -> int:
            return cur(r).group_rounds.get(g, 0)

        cur_min: Dict[str, int] = {
            g: min(counts(r, g) for r in groups[g]) for g in comp_groups
        }

        def recompute_mins(touched_groups: List[str]) -> None:
            for g in touched_groups:
                cur_min[g] = min(counts(r, g) for r in groups[g])

        failed: Optional[dict] = None
        while True:
            bad_group = next(
                (g for g in comp_groups
                 if any(counts(r, g) > cur_min[g] for r in groups[g])),
                None,
            )
            if bad_group is None:
                break
            cap = cur_min[bad_group]
            for r in sorted(groups[bad_group]):
                if counts(r, bad_group) <= cap:
                    continue
                thresholds = {g: cur_min[g] for g in groups_of_rank.get(r, [])}
                new_index = _latest_feasible_index(prepared[r].valid, thresholds)
                if new_index < 0:
                    avail = [
                        {"snapshot": e.executed_calls, "rounds": e.group_rounds}
                        for e in prepared[r].valid
                    ]
                    failed = {
                        "rank": r,
                        "reason": (
                            f"rank {r} 没有能满足共同轮数上限 {thresholds} 的快照，"
                            f"可用位置及其轮数向量: {avail}"
                        ),
                    }
                    break
                target = prepared[r].valid[new_index]
                old = cur(r)
                if target.executed_calls != old.executed_calls:
                    fallback_trace.append({
                        "rank": r,
                        "group": bad_group,
                        "from_snapshot": old.executed_calls,
                        "to_snapshot": target.executed_calls,
                        "reason": (
                            f"组 {bad_group} 成员快照前轮数不一致，共同上限为 {cap}，"
                            f"rank {r} 回退到满足所有相邻组上限的最新快照"
                        ),
                    })
                    index[r] = new_index
                    recompute_mins(groups_of_rank.get(r, []))
            if failed is not None:
                break

        if failed is not None:
            affected_ranks.append({"rank": failed["rank"], "reason": failed["reason"]})
            for g in comp_groups:
                affected_groups.append({
                    "group": g,
                    "reason": f"连通分量内回退耗尽，组 {g} 找不到共同恢复轮数",
                })
            for r in comp:
                if prepared[r].invalid:
                    invalid_report[r] = prepared[r].invalid
            continue

        for r in comp:
            selected[r] = cur(r)
            if prepared[r].invalid:
                invalid_report[r] = prepared[r].invalid

    if affected_ranks or affected_groups:
        return {
            "status": "no_recovery_point",
            "affected_ranks": affected_ranks,
            "affected_groups": affected_groups,
            "invalid_snapshots": {r: items for r, items
                                  in sorted(invalid_report.items()) if items},
        }

    return _build_success(groups, plans, all_ranks, selected, fallback_trace,
                          invalid_report)


# --------------------------------------------------------------------------- #
# 成功响应：选中快照 + 可直接提交 /api/analyze 的续跑请求
# --------------------------------------------------------------------------- #

def _build_success(groups: Dict[str, List[str]], plans: Dict[str, List[Op]],
                   all_ranks: List[str], selected: Dict[str, SnapshotEntry],
                   fallback_trace: List[dict],
                   invalid_report: Dict[str, List[Dict[str, object]]]) -> dict:
    continuation_plans: Dict[str, List[dict]] = {}
    selected_report: Dict[str, dict] = {}
    dropped_report: Dict[str, List[dict]] = {}
    total_calls = 0
    total_dropped = 0

    for r in sorted(all_ranks):
        entry = selected[r]
        k = entry.executed_calls
        ops = plans.get(r, [])
        prefix, suffix = ops[:k], ops[k:]

        # 快照前已经等完的句柄：后缀里再 WAIT 它们属于空等，剔除。
        waited_handles = {op.handle for op in prefix if op.kind == "WAIT"}
        kept_calls: List[dict] = []
        dropped: List[dict] = []
        for op in suffix:
            if op.kind == "WAIT" and op.handle in waited_handles:
                assert op.target is not None
                dropped.append({
                    "line": op.line,
                    "handle": op.handle,
                    "group": op.target.group,
                    "round": op.target.round,
                    "reason": "句柄在快照前已等待完成，恢复后无需再次 WAIT",
                })
                continue
            call = {"type": op.kind, "handle": op.handle, "line": op.line}
            if op.kind == "IBARRIER":
                call["group"] = op.group
            kept_calls.append(call)
        continuation_plans[r] = kept_calls
        dropped_report[r] = dropped
        total_calls += len(kept_calls)
        total_dropped += len(dropped)
        selected_report[r] = {
            "executed_calls": k,
            "completed_rounds": entry.group_rounds,
        }

    return {
        "status": "recoverable",
        "selected_snapshots": selected_report,
        "continuation": {
            # 与 /api/analyze 请求体同构，可直接 POST；line 为原计划行号（额外字段）。
            "groups": {g: list(members) for g, members in groups.items()},
            "plans": continuation_plans,
        },
        "dropped_waits": dropped_report,
        "fallback_trace": fallback_trace,
        "invalid_snapshots": invalid_report,
        "summary": {
            "ranks": len(all_ranks),
            "total_continuation_calls": total_calls,
            "total_dropped_waits": total_dropped,
            "fallback_steps": len(fallback_trace),
        },
    }
