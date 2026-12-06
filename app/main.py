"""FastAPI 入口：提供 JSON、multipart 文件、数据目录三种分析入口。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .engine import (
    EngineError,
    analyze,
    build_plans_from_ops,
    parse_groups_text,
    parse_plan_text,
)
from .recovery import plan_recovery

DATA_ROOT = Path(os.environ.get("MPI_DATA_ROOT", "/data")).resolve()
_RANK_FILE = re.compile(r"^rank_(?P<id>[A-Za-z0-9_\-\.]+)\.txt$")


class CallItem(BaseModel):
    # 续跑请求会携带原计划行号 line 作为额外字段；默认 extra="ignore" 会丢弃它，
    # 不参与校验、也不会污染“数组下标即行号”的合成解析。
    type: str = Field(..., description="IBARRIER 或 WAIT（可带 MPI_ 前缀）")
    group: Optional[str] = Field(None, description="IBARRIER 的通信组")
    handle: str = Field(..., description="IBARRIER 产生的句柄，或 WAIT 引用的句柄")


class AnalyzeRequest(BaseModel):
    groups: Dict[str, List[str]] = Field(
        ..., description="通信组成员表：组名 -> 成员 rank 列表"
    )
    plans: Dict[str, List[CallItem]] = Field(
        ..., description="每个 rank 的调用顺序，数组下标即行号（从 1 开始）"
    )


class RecoveryRequest(BaseModel):
    groups: Dict[str, List[str]] = Field(
        ..., description="通信组成员表：组名 -> 成员 rank 列表（沿用原分析请求）"
    )
    plans: Dict[str, List[CallItem]] = Field(
        ..., description="每个 rank 的原调用计划（沿用原分析请求，数组下标即行号）"
    )
    snapshots: Dict[str, List[int]] = Field(
        ...,
        description="每个 rank 已落盘的快照位置，以已执行的调用数表示（计划前缀长度，0=从头）",
    )


app = FastAPI(
    title="MPI Ibarrier Wait 调用计划演练器",
    version="1.0.0",
    description="读入通信组成员表和各 rank 调用顺序，演练 MPI_Ibarrier/MPI_Wait，"
                "定位第一次无法推进时卡住的行、组、轮次，以及互等环和缺席成员。",
)


def _run_analysis(groups: dict, plans_text_or_ops, *, from_files: bool):
    try:
        if from_files:
            plan_ops = {}
            for rank, (text, src) in plans_text_or_ops.items():
                plan_ops[rank] = parse_plan_text(rank, text, groups, source=src)
        else:
            plan_ops = build_plans_from_ops(groups, plans_text_or_ops)
        return analyze(groups, plan_ops)
    except EngineError as exc:
        raise HTTPException(status_code=422, detail=exc.to_detail()) from exc


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "data_root": str(DATA_ROOT),
            "data_root_exists": DATA_ROOT.is_dir()}


@app.post("/api/analyze")
def analyze_json(req: AnalyzeRequest) -> dict:
    """JSON 入口：直接提交组成员表与各 rank 调用数组。"""
    if not req.groups:
        raise HTTPException(status_code=422, detail={"error": "通信组成员表为空"})
    groups = {gid: list(dict.fromkeys(members)) for gid, members in req.groups.items()}
    raw = {rank: [item.model_dump() for item in ops] for rank, ops in req.plans.items()}
    return _run_analysis(groups, raw, from_files=False)


@app.post("/api/analyze/files")
async def analyze_files(
    groups_file: UploadFile = File(..., description="通信组成员表文本"),
    rank_files: List[UploadFile] = File(..., description="rank_<id>.txt 调用顺序文件"),
) -> dict:
    """multipart 入口：上传组成员表与若干 rank_<id>.txt。"""
    try:
        groups_text = (await groups_file.read()).decode("utf-8")
        groups = parse_groups_text(groups_text, source=groups_file.filename or "groups")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=422,
                            detail={"error": f"成员表不是 UTF-8 文本: {exc}"})
    plans = {}
    for up in rank_files:
        name = up.filename or ""
        m = _RANK_FILE.match(name)
        if not m:
            raise HTTPException(
                status_code=422,
                detail={"error": f"调用文件名需为 rank_<id>.txt，实际为 {name!r}"},
            )
        try:
            text = (await up.read()).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=422,
                                detail={"error": f"{name} 不是 UTF-8 文本: {exc}"})
        plans[m.group("id")] = (text, name)
    if not plans:
        raise HTTPException(status_code=422, detail={"error": "未提供任何 rank 调用文件"})
    return _run_analysis(groups, plans, from_files=True)


@app.post("/api/analyze/dir")
def analyze_dir(path: str = Form(..., description="DATA_ROOT 下的子目录名")) -> dict:
    """数据目录入口：读取容器内 /data/<path>/ 下的 groups.txt 与 rank_*.txt。"""
    candidate = (DATA_ROOT / path).resolve()
    # 防路径穿越：解析后的真实路径必须仍在 DATA_ROOT 之内。
    if DATA_ROOT not in candidate.parents and candidate != DATA_ROOT:
        raise HTTPException(status_code=400, detail={"error": "路径越界，拒绝访问"})
    if not candidate.is_dir():
        raise HTTPException(status_code=404,
                            detail={"error": f"目录不存在: {candidate}"})
    groups_path = candidate / "groups.txt"
    if not groups_path.is_file():
        raise HTTPException(status_code=404,
                            detail={"error": f"缺少成员表文件: {groups_path}"})
    try:
        groups = parse_groups_text(groups_path.read_text(encoding="utf-8"),
                                   source=str(groups_path))
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=422,
                            detail={"error": f"成员表不是 UTF-8 文本: {exc}"})
    plans = {}
    for f in sorted(candidate.iterdir()):
        m = _RANK_FILE.match(f.name)
        if not m or not f.is_file():
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=422,
                                detail={"error": f"{f.name} 不是 UTF-8 文本: {exc}"})
        plans[m.group("id")] = (text, str(f))
    if not plans:
        raise HTTPException(status_code=422,
                            detail={"error": f"目录 {candidate} 下没有 rank_*.txt"})
    return _run_analysis(groups, plans, from_files=True)


@app.post("/api/recovery/plan")
def recovery_plan(req: RecoveryRequest) -> dict:
    """中断恢复规划：为每个 rank 选出能一起恢复的最晚快照并生成续跑请求。

    成功返回 ``recoverable``：选中快照、可直接提交 ``/api/analyze`` 的续跑请求
    （每条调用带原行号 ``line``）、被剔除的空等 WAIT 与回退过程；
    无共同恢复点时返回 ``no_recovery_point`` 及受影响的 rank/通信组和原因。
    """
    if not req.groups:
        raise HTTPException(status_code=422, detail={"error": "通信组成员表为空"})
    groups = {gid: list(dict.fromkeys(members)) for gid, members in req.groups.items()}
    raw = {rank: [item.model_dump() for item in ops]
           for rank, ops in req.plans.items()}
    try:
        # 先复用原解析链做完整输入校验，非法计划仍按原约定返回 422（带 rank/line）。
        plan_ops = build_plans_from_ops(groups, raw)
        return plan_recovery(groups, plan_ops, dict(req.snapshots))
    except EngineError as exc:
        raise HTTPException(status_code=422, detail=exc.to_detail()) from exc


@app.exception_handler(EngineError)
def engine_error_handler(_request, exc: EngineError) -> JSONResponse:  # pragma: no cover
    return JSONResponse(status_code=422, content={"detail": exc.to_detail()})
