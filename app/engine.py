"""MPI_Ibarrier / MPI_Wait 调用计划的纯 Python 演练引擎。

语义约定（与需求一一对应）：

* 通信组成员表给出每个 group 的成员 rank 列表。
* 每个 rank 一份调用顺序文件，每行一条调用：
    IBARRIER <group> <handle>   （别名 MPI_Ibarrier）
    WAIT <handle>               （别名 MPI_Wait）
* 句柄只在定义它的 rank 内有效；WAIT 必须引用本 rank 先前发起得到的句柄。
* 同组内的 barrier 按“各成员对该组的发起次序”配对成轮次（round 从 1 开始）：
  某 rank 对组 G 第 k 次发起 IBARRIER，即与其他成员对 G 的第 k 次发起同属一轮。
* IBARRIER 发起后不阻塞，rank 可继续执行后续调用。
* WAIT 一个句柄时，必须等齐同一轮该组 *所有* 成员的 IBARRIER 发起，
  该轮 barrier 才算完成，WAIT 才能返回。
* 推进到任何 rank 都无法再前进时停止：全部结束为 completed，否则为 deadlock，
  并给出互等环、已执行完计划却缺席该轮的成员以及卡住的文件行/组/轮次。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


class EngineError(ValueError):
    """带文件/行号上下文的输入错误，API 层映射为 HTTP 422。"""

    def __init__(self, message: str, *, rank: Optional[str] = None,
                 line: Optional[int] = None, source: Optional[str] = None):
        super().__init__(message)
        self.message = message
        self.rank = rank
        self.line = line
        self.source = source

    def to_detail(self) -> dict:
        detail = {"error": self.message}
        if self.source is not None:
            detail["source"] = self.source
        if self.rank is not None:
            detail["rank"] = self.rank
        if self.line is not None:
            detail["line"] = self.line
        return detail


@dataclass(frozen=True)
class BarrierKey:
    group: str
    round: int


@dataclass(frozen=True)
class Op:
    kind: str                 # "IBARRIER" | "WAIT"
    line: int                 # 调用文件中的物理行号（从 1 开始）
    group: Optional[str] = None
    handle: Optional[str] = None
    target: Optional[BarrierKey] = None  # WAIT 指向的 barrier 轮次


@dataclass
class RankState:
    rank: str
    ops: List[Op]
    pc: int = 0                       # 下一条待执行 op 的下标
    done: bool = False
    waiting: Optional[BarrierKey] = None  # 正在 WAIT 的 barrier
    wait_line: Optional[int] = None
    wait_handle: Optional[str] = None
    handles: Dict[str, BarrierKey] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #

def _clean_lines(text: str) -> List[Tuple[int, str]]:
    """返回 (物理行号, 去注释/空白后的有效行)，行号按物理文件计数。"""
    out: List[Tuple[int, str]] = []
    for idx, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if line:
            out.append((idx, line))
    return out


def parse_groups_text(text: str, *, source: str = "groups") -> Dict[str, List[str]]:
    """解析通信组成员表，格式：``GROUP_ID: rankA, rankB, ...``。"""
    groups: Dict[str, List[str]] = {}
    for line_no, line in _clean_lines(text):
        if ":" not in line:
            raise EngineError(
                "成员表行应为 'GROUP_ID: rank1, rank2, ...' 格式",
                line=line_no, source=source,
            )
        gid, rhs = line.split(":", 1)
        gid = gid.strip()
        if not gid:
            raise EngineError("组名为空", line=line_no, source=source)
        if gid in groups:
            raise EngineError(f"组 {gid} 重复定义", line=line_no, source=source)
        members: List[str] = []
        for token in rhs.replace(",", " ").split():
            if token not in members:
                members.append(token)
        if not members:
            raise EngineError(f"组 {gid} 没有任何成员", line=line_no, source=source)
        groups[gid] = members
    if not groups:
        raise EngineError("通信组成员表为空", source=source)
    return groups


def _canonical_op(token: str) -> str:
    token = token.upper()
    if token in ("MPI_IBARRIER", "IBARRIER"):
        return "IBARRIER"
    if token in ("MPI_WAIT", "WAIT"):
        return "WAIT"
    raise EngineError(f"未知调用 {token!r}，仅支持 IBARRIER / WAIT")


def parse_plan_text(rank: str, text: str, groups: Dict[str, List[str]],
                    *, source: Optional[str] = None) -> List[Op]:
    """解析单个 rank 的调用顺序文本。"""
    source = source or f"rank {rank}"
    ops: List[Op] = []
    ordinal: Dict[str, int] = {}
    handles: Dict[str, BarrierKey] = {}
    for line_no, line in _clean_lines(text):
        tokens = line.replace(",", " ").split()
        try:
            kind = _canonical_op(tokens[0])
        except EngineError as exc:
            raise EngineError(exc.message, rank=rank, line=line_no, source=source)
        args = tokens[1:]
        if kind == "IBARRIER":
            if len(args) != 2:
                raise EngineError(
                    "IBARRIER 需要两个参数：<group> <handle>",
                    rank=rank, line=line_no, source=source,
                )
            gid, handle = args
            if gid not in groups:
                raise EngineError(
                    f"未知通信组 {gid!r}", rank=rank, line=line_no, source=source,
                )
            if rank not in groups[gid]:
                raise EngineError(
                    f"rank {rank} 不是组 {gid} 的成员，不能对其发起 IBARRIER",
                    rank=rank, line=line_no, source=source,
                )
            if handle in handles:
                raise EngineError(
                    f"句柄 {handle!r} 在本 rank 内重复定义",
                    rank=rank, line=line_no, source=source,
                )
            ordinal[gid] = ordinal.get(gid, 0) + 1
            key = BarrierKey(gid, ordinal[gid])
            handles[handle] = key
            ops.append(Op("IBARRIER", line_no, group=gid, handle=handle, target=key))
        else:  # WAIT
            if len(args) != 1:
                raise EngineError(
                    "WAIT 需要一个参数：<handle>",
                    rank=rank, line=line_no, source=source,
                )
            handle = args[0]
            if handle not in handles:
                raise EngineError(
                    f"WAIT 引用了本 rank 未定义的句柄 {handle!r}",
                    rank=rank, line=line_no, source=source,
                )
            ops.append(Op("WAIT", line_no, handle=handle, target=handles[handle]))
    return ops


def build_plans_from_ops(groups: Dict[str, List[str]],
                         raw_plans: Dict[str, List[dict]]) -> Dict[str, List[Op]]:
    """把 JSON API 传入的结构化调用转成内部 Op（行号按数组顺序合成）。"""
    plans: Dict[str, List[Op]] = {}
    for rank, op_list in raw_plans.items():
        text_lines = []
        for idx, item in enumerate(op_list, start=1):
            kind = str(item.get("type", "")).upper()
            if kind in ("MPI_IBARRIER", "IBARRIER"):
                text_lines.append(
                    f"IBARRIER {item.get('group', '')} {item.get('handle', '')}  # line {idx}"
                )
            elif kind in ("MPI_WAIT", "WAIT"):
                text_lines.append(f"WAIT {item.get('handle', '')}  # line {idx}")
            else:
                raise EngineError(
                    f"未知调用类型 {kind!r}，仅支持 IBARRIER / WAIT",
                    rank=rank, line=idx, source="json",
                )
        plans[rank] = parse_plan_text(
            rank, "\n".join(text_lines), groups, source=f"json rank {rank}"
        )
    return plans


# --------------------------------------------------------------------------- #
# 演练
# --------------------------------------------------------------------------- #

def _tarjan_scc(nodes: List[str], edges: Dict[str, List[str]]) -> List[List[str]]:
    """Tarjan 强连通分量，返回节点数 >=2 的 SCC（即互等环），顺序确定。"""
    index_counter = [0]
    stack: List[str] = []
    on_stack: Dict[str, bool] = {}
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    result: List[List[str]] = []

    def strongconnect(v: str) -> None:
        indices[v] = index_counter[0]
        lowlink[v] = index_counter[0]
        index_counter[0] += 1
        stack.append(v)
        on_stack[v] = True
        for w in sorted(edges.get(v, [])):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif on_stack.get(w):
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: List[str] = []
            while True:
                w = stack.pop()
                on_stack[w] = False
                comp.append(w)
                if w == v:
                    break
            if len(comp) >= 2:
                result.append(comp)

    for v in sorted(nodes):
        if v not in indices:
            strongconnect(v)
    return result


def analyze(groups: Dict[str, List[str]],
            plans: Dict[str, List[Op]]) -> dict:
    """对调用计划做单步推进演练，返回结构化的推进/死锁报告。"""
    # 组成员以外、没有计划文件的 rank 视为空计划（上线后什么都不做）。
    all_ranks: List[str] = []
    for members in groups.values():
        for r in members:
            if r not in all_ranks:
                all_ranks.append(r)
    for r in plans:
        if r not in all_ranks:
            all_ranks.append(r)

    states: Dict[str, RankState] = {}
    physical_lines = 0
    calls_read = 0
    for rank in all_ranks:
        ops = plans.get(rank, [])
        physical_lines += len(ops)  # JSON 入口下即合成行数
        calls_read += len(ops)
        states[rank] = RankState(rank=rank, ops=ops)

    initiators: Dict[BarrierKey, set] = {}
    completed: set = set()

    # 主推进循环：发起阶段（IBARRIER 不阻塞）-> 完成判定 -> 唤醒 WAIT。
    progress_made = True
    while progress_made:
        progress_made = False

        # 1) 让所有可运行 rank 一路跑到下一条阻塞 WAIT 或计划结束。
        for rank in sorted(states):
            st = states[rank]
            while not st.done and st.waiting is None:
                if st.pc >= len(st.ops):
                    st.done = True
                    progress_made = True
                    break
                op = st.ops[st.pc]
                if op.kind == "IBARRIER":
                    assert op.target is not None
                    initiators.setdefault(op.target, set()).add(rank)
                    st.handles[op.handle] = op.target
                    st.pc += 1
                    progress_made = True
                else:  # WAIT：登记阻塞，交给完成判定阶段
                    assert op.target is not None
                    st.waiting = op.target
                    st.wait_line = op.line
                    st.wait_handle = op.handle
                    break

        # 2) 等齐同轮全部成员的发起 -> barrier 完成。
        for key, who in initiators.items():
            if key in completed:
                continue
            if who == set(groups[key.group]):
                completed.add(key)

        # 3) 唤醒等待已完成 barrier 的 rank。
        for rank in sorted(states):
            st = states[rank]
            if st.waiting is not None and st.waiting in completed:
                st.waiting = None
                st.wait_line = None
                st.wait_handle = None
                st.pc += 1
                progress_made = True

    blocked_states = [s for s in states.values() if s.waiting is not None]
    status = "completed" if not blocked_states else "deadlock"

    # ---- 死锁分析 --------------------------------------------------------
    member_of: Dict[str, List[str]] = {g: list(m) for g, m in groups.items()}
    blocked_rank_names = sorted(s.rank for s in blocked_states)

    blocked_report: List[dict] = []
    edge_records: List[dict] = []
    edges: Dict[str, List[str]] = {r: [] for r in blocked_rank_names}
    absent_finished_map: Dict[Tuple[str, int], List[str]] = {}

    for st in sorted(blocked_states, key=lambda s: s.rank):
        key = st.waiting
        assert key is not None
        members = set(member_of[key.group])
        arrived = initiators.get(key, set())
        missing = sorted(members - arrived)
        missing_waiting: List[str] = []
        missing_finished: List[str] = []
        for m in missing:
            other = states.get(m)
            if other is not None and other.waiting is not None:
                missing_waiting.append(m)
                edges[st.rank].append(m)
                edge_records.append({
                    "from_rank": st.rank,
                    "group": key.group,
                    "round": key.round,
                    "to_rank": m,
                    "to_group": other.waiting.group,
                    "to_round": other.waiting.round,
                })
            else:
                missing_finished.append(m)
        if missing_finished:
            absent_finished_map[(key.group, key.round)] = missing_finished
        blocked_report.append({
            "rank": st.rank,
            "line": st.wait_line,
            "handle": st.wait_handle,
            "group": key.group,
            "round": key.round,
            "missing_members": missing,
            "missing_waiting": missing_waiting,
            "missing_finished": missing_finished,
        })

    # 互等环：等待图上的强连通分量。
    cycles: List[dict] = []
    for comp in _tarjan_scc(blocked_rank_names, edges):
        comp_set = set(comp)
        start = min(comp)
        ordered = [start]
        seen = {start}
        while True:
            nxts = sorted(n for n in edges[ordered[-1]] if n in comp_set and n not in seen)
            if not nxts:
                break
            ordered.append(nxts[0])
            seen.add(nxts[0])
        cycle_edges = []
        groups_seen = set()
        for a, b in zip(ordered, ordered[1:] + ordered[:1]):
            rec = next(e for e in edge_records
                       if e["from_rank"] == a and e["to_rank"] == b)
            cycle_edges.append({"from_rank": a, "to_rank": b,
                                "group": rec["group"], "round": rec["round"]})
            groups_seen.add(rec["group"])
        cycles.append({
            "nodes": ordered,
            "edges": cycle_edges,
            "cross_group": len(groups_seen) > 1,
        })

    absent_finished = [
        {"group": g, "round": rnd, "members": sorted(members)}
        for (g, rnd), members in sorted(absent_finished_map.items())
    ]

    barriers_report = [
        {
            "group": key.group,
            "round": key.round,
            "initiators": sorted(who),
            "members": sorted(member_of[key.group]),
            "complete": key in completed,
        }
        for key, who in sorted(initiators.items(),
                               key=lambda kv: (kv[0].group, kv[0].round))
    ]

    ranks_report = {}
    for rank in sorted(states):
        st = states[rank]
        ranks_report[rank] = {
            "calls": len(st.ops),
            "status": "done" if st.done else "blocked",
            "executed_calls": st.pc,
            "blocked_line": st.wait_line,
            "blocked_handle": st.wait_handle,
            "group": st.waiting.group if st.waiting else None,
            "round": st.waiting.round if st.waiting else None,
        }

    return {
        "status": status,
        "calls_read": calls_read,
        "physical_lines_read": physical_lines,
        "groups": {g: list(m) for g, m in sorted(groups.items())},
        "ranks": ranks_report,
        "barriers": barriers_report,
        "blocked": blocked_report,
        "wait_for_edges": edge_records,
        "cycles": cycles,
        "absent_finished": absent_finished,
    }
