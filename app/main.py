"""FastAPI 应用：提交一批瓦片、查看尝试状态、下载成品、打包发版。

运行后访问 /docs 可通过 Swagger UI 提交任务、建包并试发 Range 请求。
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from .manager import (
    JOB_SUCCEEDED,
    JobManager,
)
from .packages import PackageManager
from .tiles import all_tile_ids

STATIC_DIR = Path(os.environ.get("STATIC_DIR", "/data/static"))
OUT_DIR = Path(os.environ.get("OUT_DIR", "/data/output"))
MAX_SLOTS = int(os.environ.get("MAX_SLOTS", "2"))
HEDGE_THRESHOLD = float(os.environ.get("HEDGE_THRESHOLD", "2.0"))
TICK_INTERVAL = float(os.environ.get("TICK_INTERVAL", "0.1"))

manager = JobManager(
    max_slots=MAX_SLOTS,
    static_dir=STATIC_DIR,
    out_dir=OUT_DIR,
    tick_interval=TICK_INTERVAL,
    default_hedge_threshold=HEDGE_THRESHOLD,
)
package_manager = PackageManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await manager.start()
    try:
        yield
    finally:
        await manager.stop()


app = FastAPI(
    title="地图瓦片缩略图出图与发版打包服务",
    description=(
        "固定子进程槽位（默认 2）的对冲调度：原任务超时未出图且有空槽、"
        "无排队原任务时加跑一次副本；首份成功成品即交付，其余进程终止；"
        "新瓦片排队时撤掉原进程仍在跑的副本让位。\n\n"
        "发版打包：提交一组作业号，受理时已有的成品列入 STORED ZIP（PNG 以"
        "作业号命名），归档只存元数据、直接读取现有 PNG；支持整包与单段 "
        "Range（含后缀范围），同包地址在本次运行内字节不变。"
    ),
    version="2.0.0",
    lifespan=lifespan,
)


class TileSpec(BaseModel):
    tile_id: str = Field(..., description="内置图块 ID，见 GET /tiles")
    # 原任务（original）配置
    original_duration: float = Field(
        1.0, ge=0, description="原任务模拟处理耗时（秒）")
    original_fail: bool = Field(False, description="原任务模拟失败")
    # 副本（duplicate）配置
    duplicate_duration: float = Field(
        0.5, ge=0, description="副本模拟处理耗时（秒）")
    duplicate_fail: bool = Field(False, description="副本模拟失败")
    hedge_threshold: float | None = Field(
        None, ge=0,
        description="原任务运行超过该秒数仍未出图才加跑副本；"
                    "留空用服务默认值")

    @field_validator("tile_id")
    @classmethod
    def _check_tile(cls, v: str) -> str:
        if v not in all_tile_ids():
            raise ValueError(
                f"unknown tile_id {v!r}，可用值见 GET /tiles")
        return v


class BatchSubmitRequest(BaseModel):
    tiles: list[TileSpec] = Field(..., min_length=1, max_length=50)


class BatchSubmitResponse(BaseModel):
    job_ids: list[str]
    jobs: list[dict]


@app.get("/tiles", tags=["tiles"], summary="列出内置地图图块")
async def list_tiles() -> dict:
    return {"tiles": manager.list_tile_ids(), "count": len(manager.list_tile_ids())}


@app.get("/tiles/{tile_id}", tags=["tiles"], summary="查看内置图块原图")
async def get_tile_image(tile_id: str) -> FileResponse:
    if tile_id not in all_tile_ids():
        raise HTTPException(status_code=404, detail="unknown tile_id")
    path = STATIC_DIR / f"{tile_id}.png"
    return FileResponse(path, media_type="image/png")


@app.post("/jobs", response_model=BatchSubmitResponse, tags=["jobs"],
          summary="提交一批瓦片出图任务")
async def submit_batch(req: BatchSubmitRequest) -> BatchSubmitResponse:
    jobs = []
    for spec in req.tiles:
        job = await manager.submit(
            tile_id=spec.tile_id,
            hedge_threshold=spec.hedge_threshold,
            original_duration=spec.original_duration,
            duplicate_duration=spec.duplicate_duration,
            original_fail=spec.original_fail,
            duplicate_fail=spec.duplicate_fail,
        )
        jobs.append(job)
    return BatchSubmitResponse(
        job_ids=[j.job_id for j in jobs],
        jobs=[j.to_dict() for j in jobs],
    )


@app.get("/jobs", tags=["jobs"], summary="查看全部任务及尝试状态")
async def list_jobs() -> dict:
    jobs = await manager.list_jobs()
    occupied, queued = await manager.slot_snapshot()
    return {
        "max_slots": manager.max_slots,
        "occupied_slots": occupied,
        "queued_originals": queued,
        "jobs": [j.to_dict() for j in jobs],
    }


@app.get("/jobs/{job_id}", tags=["jobs"], summary="查看单个任务及尝试状态")
async def get_job(job_id: str) -> dict:
    job = await manager.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job.to_dict()


@app.get("/jobs/{job_id}/thumbnail", tags=["jobs"],
         summary="下载成品缩略图（首份成功的尝试产出）")
async def download_thumbnail(job_id: str) -> FileResponse:
    job = await manager.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    if job.state != JOB_SUCCEEDED or not job.result_path:
        raise HTTPException(
            status_code=409,
            detail=f"job 尚未出图（当前状态: {job.state}）",
        )
    path = Path(job.result_path)
    if not path.exists():
        raise HTTPException(status_code=410, detail="成品文件已丢失")
    return FileResponse(
        path,
        media_type="image/png",
        filename=f"{job.tile_id}-thumb.png",
    )


# ======================================================================
# 发版打包
# ======================================================================

class PackageBuildRequest(BaseModel):
    job_ids: list[str] = Field(
        ..., min_length=1, max_length=200,
        description="要打包的作业号列表；重复作业号自动去重",
    )

    @field_validator("job_ids")
    @classmethod
    def _strip_dedup(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        deduped: list[str] = []
        for value in values:
            jid = value.strip()
            if not jid:
                raise ValueError("job_id 不能为空")
            if jid not in seen:
                seen.add(jid)
                deduped.append(jid)
        return deduped


class PackageEntryOut(BaseModel):
    job_id: str
    tile_id: str
    file_name: str
    size: int
    crc32: str
    header_offset: int
    source_path: str
    thumbnail_url: str


class PackageOut(BaseModel):
    package_id: str
    status: str
    entry_count: int
    total_size: int
    archive_url: str
    file_name: str
    entries: list[PackageEntryOut]
    not_ready: list[dict]
    unknown_job_ids: list[str]
    created_at: float


def _range_not_satisfiable(total_size: int) -> HTTPException:
    return HTTPException(
        status_code=416,
        detail="Range 不满足要求（仅支持单段 bytes= 范围）",
        headers={"Content-Range": f"bytes */{total_size}"},
    )


def _parse_single_range(range_header: Optional[str],
                        total_size: int) -> Optional[tuple[int, int]]:
    """解析单段 bytes 范围，返回闭区间 [start, end]；无 Range 头返回 None。

    仅支持单段；多段（含逗号）、其它单位、语法错误一律 416。
    """
    if range_header is None:
        return None
    if not range_header.startswith("bytes="):
        raise _range_not_satisfiable(total_size)
    spec = range_header[len("bytes="):].strip()
    if "," in spec or not spec:
        raise _range_not_satisfiable(total_size)
    if spec.startswith("-"):  # 后缀范围 bytes=-N：最后 N 个字节
        suffix = spec[1:]
        if not suffix.isdigit():
            raise _range_not_satisfiable(total_size)
        length = int(suffix)
        if length == 0:
            raise _range_not_satisfiable(total_size)
        start = max(0, total_size - length)
        return start, total_size - 1
    if "-" not in spec:
        raise _range_not_satisfiable(total_size)
    start_s, end_s = spec.split("-", 1)
    if not start_s.isdigit():
        raise _range_not_satisfiable(total_size)
    start = int(start_s)
    end = int(end_s) if end_s.isdigit() else total_size - 1  # bytes=N- 开放范围
    if start > end or start >= total_size:
        raise _range_not_satisfiable(total_size)
    return start, min(end, total_size - 1)


@app.post("/packages", response_model=PackageOut, tags=["packages"],
          status_code=201,
          summary="提交作业号建 ZIP 包（只收录受理时已有的成品）")
async def build_package(req: PackageBuildRequest) -> PackageOut:
    products, not_ready, unknown = await manager.product_snapshot(
        req.job_ids)
    if not products:
        # 一个成品都没有：提示未就绪，不产生空包
        raise HTTPException(
            status_code=409,
            detail={
                "message": "所列作业在受理时均无成品，未就绪，未创建包",
                "not_ready": not_ready,
                "unknown_job_ids": unknown,
            },
        )
    pkg = await package_manager.build_package(
        products, not_ready=not_ready, unknown_job_ids=unknown)
    return PackageOut(**pkg.to_dict())


@app.get("/packages", tags=["packages"], summary="列出本次运行内的所有包")
async def list_packages() -> dict:
    packages = await package_manager.list_packages()
    return {
        "count": len(packages),
        "packages": [p.to_dict() for p in packages],
    }


@app.get("/packages/{package_id}", response_model=PackageOut,
         tags=["packages"], summary="查看单个包的元数据与条目（预览）")
async def get_package(package_id: str) -> PackageOut:
    pkg = await package_manager.get_package(package_id)
    if pkg is None:
        raise HTTPException(status_code=404, detail="package not found")
    return PackageOut(**pkg.to_dict())


@app.get("/packages/{package_id}/archive", tags=["packages"],
         summary="下载 ZIP（STORED 不压缩，支持单段 Range，含后缀范围）")
async def download_package(
    package_id: str,
    range: Optional[str] = Header(
        default=None,
        description="Range 头，例如 bytes=0-99、bytes=100- 或 bytes=-200",
    ),
) -> StreamingResponse:
    pkg = await package_manager.get_package(package_id)
    if pkg is None:
        raise HTTPException(status_code=404, detail="package not found")

    # 下载前确认引用的 PNG 仍在（包字节不可变：文件内容由调度器保证不被改写）
    missing = [p for p in pkg.source_paths() if not Path(p).exists()]
    if missing:
        raise HTTPException(
            status_code=410,
            detail={"message": "部分源 PNG 已丢失，无法重建归档字节",
                    "missing": missing},
        )

    total_size = pkg.total_size
    parsed = _parse_single_range(range, total_size)
    media_type = "application/zip"
    disposition = (
        f'attachment; filename="{pkg.file_name}"; '
        f"filename*=utf-8''{pkg.file_name}")

    if parsed is None:
        # 整包：200，分段流式输出，文件段按需读取
        return StreamingResponse(
            pkg.iter_chunks(0, total_size - 1),
            status_code=200,
            media_type=media_type,
            headers={
                "Content-Length": str(total_size),
                "Content-Disposition": disposition,
                "Accept-Ranges": "bytes",
            },
        )

    start, end = parsed
    return StreamingResponse(
        pkg.iter_chunks(start, end),
        status_code=206,
        media_type=media_type,
        headers={
            "Content-Length": str(end - start + 1),
            "Content-Range": f"bytes {start}-{end}/{total_size}",
            "Content-Disposition": disposition,
            "Accept-Ranges": "bytes",
        },
    )


@app.get("/health", tags=["ops"], summary="健康检查")
async def health() -> dict:
    return {"status": "ok", "max_slots": manager.max_slots}
