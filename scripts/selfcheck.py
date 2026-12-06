#!/usr/bin/env python3
"""不依赖 pytest/网络的自检：直接用引擎演练 samples/ 下三个分析场景，
并对 samples/recovery-demo 下三个恢复规划场景做断言。

用法： python3 scripts/selfcheck.py
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.engine import analyze, build_plans_from_ops, parse_groups_text, parse_plan_text  # noqa: E402
from app.recovery import plan_recovery  # noqa: E402

EXPECTED = {
    "normal": "completed",
    "cross-group": "deadlock",
    "missing-initiator": "deadlock",
}

RECOVERY_DEMOS = {
    "cross-group-fallback.json": "recoverable",
    "no-recovery-point.json": "no_recovery_point",
    "dropped-wait.json": "recoverable",
}


def main() -> int:
    failures = 0
    for name, expected in EXPECTED.items():
        base = ROOT / "samples" / name
        groups = parse_groups_text((base / "groups.txt").read_text("utf-8"),
                                   source="groups.txt")
        plans = {}
        for f in sorted(base.glob("rank_*.txt")):
            rank = f.stem.removeprefix("rank_")
            plans[rank] = parse_plan_text(rank, f.read_text("utf-8"), groups,
                                          source=f.name)
        result = analyze(groups, plans)
        ok = result["status"] == expected
        failures += 0 if ok else 1
        print(f"=== 场景 {name}: 期望 {expected}，实际 {result['status']}，"
              f"calls_read={result['calls_read']} "
              f"{'PASS' if ok else 'FAIL'}")
        if result["status"] == "deadlock":
            for b in result["blocked"]:
                print(f"  卡住 rank={b['rank']} 文件行={b['line']} "
                      f"组={b['group']} 轮次={b['round']} 句柄={b['handle']} "
                      f"缺席={b['missing_members']} "
                      f"(互等中={b['missing_waiting']}, 已跑完={b['missing_finished']})")
            for c in result["cycles"]:
                print(f"  互等环(跨组={c['cross_group']}): "
                      + " -> ".join(c["nodes"] + c["nodes"][:1]))
            for a in result["absent_finished"]:
                print(f"  计划已跑完却缺席: 组={a['group']} 轮次={a['round']} "
                      f"成员={a['members']}")
        print("  完整 JSON: " + json.dumps(result, ensure_ascii=False,
                                            separators=(",", ":")))

    print("\n----- 恢复规划场景（samples/recovery-demo） -----")
    for filename, expected in RECOVERY_DEMOS.items():
        payload = json.loads((ROOT / "samples" / "recovery-demo" / filename).read_text("utf-8"))
        payload.pop("_comment", None)
        plan_ops = build_plans_from_ops(payload["groups"], payload["plans"])
        result = plan_recovery(payload["groups"], plan_ops, payload["snapshots"])
        ok = result["status"] == expected
        failures += 0 if ok else 1
        print(f"=== 恢复场景 {filename}: 期望 {expected}，实际 {result['status']} "
              f"{'PASS' if ok else 'FAIL'}")
        if result["status"] == "recoverable":
            picked = {r: s["executed_calls"] for r, s in result["selected_snapshots"].items()}
            print(f"  选中快照: {picked}")
            print(f"  续跑调用数: {result['summary']['total_continuation_calls']}，"
                  f"剔除空等 WAIT: {result['summary']['total_dropped_waits']}，"
                  f"回退步数: {result['summary']['fallback_steps']}")
            # 续跑请求必须能被原分析引擎接受并完整推进
            cont_ops = build_plans_from_ops(result["continuation"]["groups"],
                                            result["continuation"]["plans"])
            verify = analyze(result["continuation"]["groups"], cont_ops)
            sub_ok = verify["status"] == "completed"
            failures += 0 if sub_ok else 1
            print(f"  续跑请求回提 analyze -> {verify['status']} "
                  f"{'PASS' if sub_ok else 'FAIL'}")
        else:
            for a in result["affected_ranks"]:
                print(f"  受影响 rank={a['rank']} 原因={a['reason']}")
            for g in result["affected_groups"]:
                print(f"  受影响组={g['group']} 原因={g['reason']}")

    total = len(EXPECTED) + len(RECOVERY_DEMOS)
    print(f"\n结果: {total - failures}/{total} 通过")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
