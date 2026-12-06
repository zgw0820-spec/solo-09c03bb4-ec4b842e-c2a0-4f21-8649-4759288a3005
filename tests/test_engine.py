"""引擎级与 API 级自测。"""

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.engine import (
    EngineError,
    analyze,
    parse_groups_text,
    parse_plan_text,
)
from app.main import app

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def _load_sample(name: str):
    base = SAMPLES / name
    groups = parse_groups_text((base / "groups.txt").read_text("utf-8"),
                               source="groups.txt")
    plans = {}
    for f in sorted(base.glob("rank_*.txt")):
        rank = f.stem.removeprefix("rank_")
        plans[rank] = parse_plan_text(rank, f.read_text("utf-8"), groups,
                                      source=f.name)
    return groups, plans


def test_normal_completion_and_call_count():
    groups, plans = _load_sample("normal")
    result = analyze(groups, plans)
    assert result["status"] == "completed"
    assert result["calls_read"] == 8
    assert result["blocked"] == []
    assert result["cycles"] == []
    assert result["absent_finished"] == []
    assert len(result["barriers"]) == 2
    assert all(b["complete"] for b in result["barriers"])
    assert {b["round"] for b in result["barriers"]} == {1, 2}
    assert all(v["status"] == "done" for v in result["ranks"].values())
    assert result["ranks"]["r0"]["executed_calls"] == 4


def test_cross_group_cycle_detected():
    groups, plans = _load_sample("cross-group")
    result = analyze(groups, plans)
    assert result["calls_read"] == 12
    assert result["status"] == "deadlock"
    assert len(result["blocked"]) == 3
    blocked = {b["rank"]: b for b in result["blocked"]}
    assert blocked["r0"]["line"] == 3
    assert blocked["r0"]["group"] == "G0"
    assert blocked["r0"]["round"] == 1
    assert blocked["r1"]["group"] == "G1"
    assert blocked["r2"]["group"] == "G2"
    assert len(result["cycles"]) == 1
    cycle = result["cycles"][0]
    assert cycle["cross_group"] is True
    assert set(cycle["nodes"]) == {"r0", "r1", "r2"}
    assert len(cycle["edges"]) == 3
    # 每一条等待边都有明确的组和轮次
    assert all(e["group"] and e["round"] == 1 for e in cycle["edges"])
    # 该场景没有“计划已执行完”的缺席成员，缺席者全在互等环上
    assert result["absent_finished"] == []


def test_missing_initiator_reports_absent_finished():
    groups, plans = _load_sample("missing-initiator")
    result = analyze(groups, plans)
    assert result["status"] == "deadlock"
    assert result["calls_read"] == 2
    blocked = result["blocked"]
    assert len(blocked) == 1
    b0 = blocked[0]
    assert b0["rank"] == "r0"
    assert b0["line"] == 2
    assert b0["group"] == "G0"
    assert b0["round"] == 1
    assert b0["missing_members"] == ["r1"]
    assert b0["missing_finished"] == ["r1"]
    assert result["absent_finished"] == [
        {"group": "G0", "round": 1, "members": ["r1"]}
    ]
    assert result["cycles"] == []
    assert result["ranks"]["r1"]["status"] == "done"
    assert result["ranks"]["r1"]["calls"] == 0


def test_handle_scope_is_rank_local():
    groups = {"G0": ["r0", "r1"]}
    r0 = parse_plan_text("r0", "IBARRIER G0 h\nWAIT h\n", groups)
    r1 = parse_plan_text("r1", "IBARRIER G0 h\nWAIT h\n", groups)
    # 同名句柄在不同 rank 各自合法，且互不串用
    result = analyze(groups, {"r0": r0, "r1": r1})
    assert result["status"] == "completed"

    bad = parse_plan_text("r0", "WAIT nope\n", groups) if False else None
    with pytest.raises(EngineError) as ei:
        parse_plan_text("r1", "WAIT ghost\n", groups)
    assert ei.value.rank == "r1"
    assert ei.value.line == 1
    assert "ghost" in ei.value.message


def test_round_pairing_uses_per_member_ordinal():
    # r0 先连投两轮，r1 慢半拍：次序配对必须按各成员发起序，而非全局到达序
    groups = {"G0": ["r0", "r1"]}
    r0 = parse_plan_text(
        "r0",
        "IBARRIER G0 a\nIBARRIER G0 b\nWAIT a\nWAIT b\n",
        groups,
    )
    r1 = parse_plan_text(
        "r1",
        "IBARRIER G0 a\nWAIT a\nIBARRIER G0 b\nWAIT b\n",
        groups,
    )
    result = analyze(groups, {"r0": r0, "r1": r1})
    assert result["status"] == "completed"
    rounds = {(b["group"], b["round"]): b for b in result["barriers"]}
    assert rounds[("G0", 1)]["initiators"] == ["r0", "r1"]
    assert rounds[("G0", 2)]["initiators"] == ["r0", "r1"]


def test_input_errors_are_rejected():
    groups = parse_groups_text("G0: r0, r1\n")
    with pytest.raises(EngineError):
        parse_groups_text("G0 r0 r1\n")  # 缺冒号
    with pytest.raises(EngineError):
        parse_plan_text("r0", "IBARRIER GX h\n", groups)  # 未知组
    with pytest.raises(EngineError):
        parse_plan_text("r0", "IBARRIER G0 h\nIBARRIER G0 h\n", groups)  # 重复句柄
    with pytest.raises(EngineError):
        parse_plan_text("r2", "IBARRIER G0 h\n", groups)  # 非组成员
    with pytest.raises(EngineError):
        parse_plan_text("r0", "BAILOUT G0 h\n", groups)  # 未知调用


def test_api_json_endpoint_all_three_scenarios():
    client = TestClient(app)
    for name, expected in [
        ("normal", "completed"),
        ("cross-group", "deadlock"),
        ("missing-initiator", "deadlock"),
    ]:
        groups, plans = _load_sample(name)
        payload = {
            "groups": groups,
            "plans": {
                rank: [
                    ({"type": op.kind, "group": op.group, "handle": op.handle})
                    for op in ops
                ]
                for rank, ops in plans.items()
            },
        }
        resp = client.post("/api/analyze", json=payload)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == expected
        assert body["calls_read"] == sum(len(v) for v in plans.values())


def test_api_upload_and_dir_endpoints(tmp_path, monkeypatch):
    monkeypatch.setattr("app.main.DATA_ROOT", tmp_path.resolve())
    client = TestClient(app)

    # multipart 上传
    base = SAMPLES / "missing-initiator"
    with (base / "groups.txt").open("rb") as gf, \
         (base / "rank_r0.txt").open("rb") as f0, \
         (base / "rank_r1.txt").open("rb") as f1:
        resp = client.post(
            "/api/analyze/files",
            files=[
                ("groups_file", ("groups.txt", gf, "text/plain")),
                ("rank_files", ("rank_r0.txt", f0, "text/plain")),
                ("rank_files", ("rank_r1.txt", f1, "text/plain")),
            ],
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "deadlock"
    assert body["absent_finished"][0]["members"] == ["r1"]

    # 目录入口
    target = tmp_path / "case1"
    target.mkdir()
    for f in base.iterdir():
        (target / f.name).write_text(f.read_text("utf-8"), encoding="utf-8")
    resp2 = client.post("/api/analyze/dir", data={"path": "case1"})
    assert resp2.status_code == 200
    assert resp2.json()["status"] == "deadlock"

    # 路径穿越被拒
    resp3 = client.post("/api/analyze/dir", data={"path": "../../etc"})
    assert resp3.status_code == 400

    # 坏文件名被拒
    bad = io.BytesIO(b"IBARRIER G0 h\n")
    resp4 = client.post(
        "/api/analyze/files",
        files=[
            ("groups_file", ("groups.txt", io.BytesIO(b"G0: r0, r1\n"),
                             "text/plain")),
            ("rank_files", ("r0.txt", bad, "text/plain")),
        ],
    )
    assert resp4.status_code == 422


def test_api_rejects_bad_handle_with_line_info():
    client = TestClient(app)
    payload = {
        "groups": {"G0": ["r0", "r1"]},
        "plans": {"r0": [{"type": "WAIT", "handle": "ghost"}]},
    }
    resp = client.post("/api/analyze", json=payload)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["rank"] == "r0"
    assert detail["line"] == 1


def test_health():
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
