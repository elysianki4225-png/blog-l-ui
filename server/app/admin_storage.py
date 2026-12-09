"""管理后台 API（四）：媒体存储位置（TG/磁盘）查看、迁移、进度、全量导出"""
import asyncio
from datetime import date

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import common, storage_migrate

router = APIRouter()


class MigratePayload(BaseModel):
    direction: str = Field(pattern="^(tg_to_local|local_to_tg)$")


@router.get("/storage/info")
async def storage_info(request: Request):
    common.require_cap(request, "storage")
    return storage_migrate.storage_info()


@router.get("/storage/plan")
async def storage_plan(request: Request, direction: str = ""):
    common.require_cap(request, "storage")
    if direction not in ("tg_to_local", "local_to_tg"):
        raise HTTPException(status_code=400, detail="direction 必须是 tg_to_local 或 local_to_tg")
    try:
        return storage_migrate.migration_plan(direction)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/storage/migrate")
async def storage_migrate_start(payload: MigratePayload, request: Request):
    common.require_cap(request, "storage")
    try:
        return await storage_migrate.start_migration(payload.direction)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.get("/storage/migrate/status")
async def storage_migrate_status(request: Request):
    common.require_cap(request, "storage")
    return storage_migrate.job.snapshot()


@router.post("/storage/migrate/cancel")
async def storage_migrate_cancel(request: Request):
    common.require_cap(request, "storage")
    if storage_migrate.job.state == "running":
        storage_migrate.job.cancel_requested = True
        return {"ok": True}
    return {"ok": False, "detail": "当前没有正在进行的迁移"}


@router.get("/storage/export")
async def storage_export(request: Request):
    common.require_cap(request, "storage")
    filename = f"myblog-export-{date.today().isoformat()}.tar.gz"
    return StreamingResponse(
        storage_migrate.export_tar_gz_stream(),
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
