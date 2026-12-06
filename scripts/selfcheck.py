#!/usr/bin/env python3
"""不依赖 pytest/网络的自检：直接用引擎演练 samples/ 下三个场景并打印报告。

用法： python3 scripts/selfcheck.py
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.engine import analyze, parse_groups_text, parse_plan_text  # noqa: E402

EXPECTED = {
    "normal": "completed",
    "cross-group": "deadlock",
    "missing-initiator": "deadlock",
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
    print(f"\n结果: {len(EXPECTED) - failures}/{len(EXPECTED)} 通过")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
