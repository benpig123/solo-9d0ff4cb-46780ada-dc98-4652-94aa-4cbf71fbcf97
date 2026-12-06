"""清单注册表服务。

职责：
- 保存每个版本的待下线镜像摘要清单（不可变，重复提交冲突报错）；
- 维护“常规版本”指针 CURRENT（原激活入口），仅在没有有效预约时它才是生效版本；
- 管理预约生效时段（UTC 半开区间 [start_at, end_at)），支持登记/查看/取消，
  多预约重叠时最后登记成功的清单生效，预约记录原子落盘、重启恢复；
- 对外提供“当前生效清单”与“下一次实际换版”视图：
  有效预约覆盖常规版本，同版交接跳过。
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from datetime import timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException

from . import scheduling
from .scheduling import (
    Reservation,
    ReservationSaveError,
    ReservationStore,
    effective_version,
    next_actual_switch,
)
from .schemas import (
    CurrentVersion,
    ManifestInfo,
    ManifestSubmit,
    ReservationInfo,
    ReservationSubmit,
    ScheduleStatus,
)

DATA_DIR = Path(os.environ.get("REGISTRY_DATA_DIR", "/data/registry"))
POINTER_FILE = "CURRENT"

# 模块级单例，测试可直接访问以注入保存失败/复位状态
store = ReservationStore(DATA_DIR)


def _save_failure_injected() -> bool:
    """演练开关：RESERVATION_SIMULATE_SAVE_FAILURE 为真时预约落盘必然失败，
    用于实测“保存失败沿用上次安排”；默认关闭，生产不设置即可。"""
    return os.environ.get("RESERVATION_SIMULATE_SAVE_FAILURE", "").lower() in ("1", "true", "yes")


def _manifest_path(version: str) -> Path:
    # version 已由 pydantic 限制字符集，杜绝路径穿越
    return DATA_DIR / f"manifest-{version}.json"


def _read_pointer() -> str:
    ptr = DATA_DIR / POINTER_FILE
    if not ptr.exists():
        raise HTTPException(status_code=404, detail="尚无常规激活清单版本")
    return ptr.read_text(encoding="utf-8").strip()


def _reservation_info(rsv: Reservation, now) -> ReservationInfo:
    return ReservationInfo(
        reservation_id=rsv.reservation_id,
        version=rsv.version,
        start_at=rsv.start_at,
        end_at=rsv.end_at,
        registered_at=rsv.registered_at,
        sequence=rsv.sequence,
        reason=rsv.reason,
        cancelled=rsv.cancelled,
        cancelled_at=rsv.cancelled_at,
        state=rsv.state_at(now),
    )


def build_schedule_status(now=None) -> ScheduleStatus:
    """汇总常规版本、当前生效版本与下一次实际换版（供本服务与协调端复用）。"""
    now = now or scheduling.utc_now()
    regular = _read_pointer()
    reservations = store.list_all()
    eff_version, active = effective_version(reservations, regular, now)
    switch = next_actual_switch(reservations, regular, now)
    return ScheduleStatus(
        now=now,
        regular_version=regular,
        effective_version=eff_version,
        effective_source="reservation" if active is not None else "regular",
        active_reservation_id=active.reservation_id if active is not None else None,
        next_switch_at=switch[0] if switch else None,
        next_switch_version=switch[1] if switch else None,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 每次启动重新读取环境变量，保证晚于 import 的配置（如测试栈）生效
    global DATA_DIR
    DATA_DIR = Path(os.environ.get("REGISTRY_DATA_DIR", "/data/registry"))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    store.data_dir = DATA_DIR
    store.path = DATA_DIR / "reservations.json"
    # 仅在显式设置演练开关时覆盖；测试直接操作 store.simulate_save_failure 不受影响
    if "RESERVATION_SIMULATE_SAVE_FAILURE" in os.environ:
        store.simulate_save_failure = _save_failure_injected()
    store.load()  # 重启后按已保存的预约 + 当前时间选版
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="镜像清单注册表", version="2.0.0", lifespan=lifespan)

    @app.get("/health")
    def health():
        p = DATA_DIR / POINTER_FILE
        current = p.read_text(encoding="utf-8").strip() if p.exists() else None
        try:
            status = build_schedule_status()
            effective = status.effective_version
        except HTTPException:
            effective = None
        return {
            "service": "registry",
            "status": "ok",
            "data_dir": str(DATA_DIR),
            "regular_version": current,
            "current_version": current,  # 向后兼容旧字段
            "effective_version": effective,
            "reservations_loaded": len(store.list_all()),
        }

    # ---------------- 清单 ----------------

    @app.post("/manifests", response_model=ManifestInfo, status_code=201)
    def submit_manifest(body: ManifestSubmit):
        path = _manifest_path(body.version)
        if path.exists():
            raise HTTPException(status_code=409, detail=f"版本 {body.version} 已存在，清单不可变")
        digests = list(dict.fromkeys(body.image_digests))  # 去重保序
        info = ManifestInfo(
            version=body.version,
            image_digests=digests,
            digest_count=len(digests),
        )
        # 先写临时文件再原子改名，避免读到半成品
        tmp = path.with_suffix(".tmp")
        tmp.write_text(info.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp, path)
        if body.activate:
            _write_pointer(body.version)
        return info

    @app.get("/manifests", response_model=list[ManifestInfo])
    def list_manifests():
        result = []
        for p in sorted(DATA_DIR.glob("manifest-*.json")):
            result.append(ManifestInfo.model_validate_json(p.read_text(encoding="utf-8")))
        return result

    @app.get("/manifests/current", response_model=ManifestInfo)
    def get_current_manifest():
        """当前“生效”清单：有效预约优先，否则用常规激活版本。"""
        status = build_schedule_status()
        return get_manifest(status.effective_version)

    @app.get("/manifests/regular", response_model=ManifestInfo)
    def get_regular_manifest():
        """常规激活清单（不看预约），便于核对原激活入口维护的指针。"""
        return get_manifest(_read_pointer())

    @app.get("/manifests/{version}", response_model=ManifestInfo)
    def get_manifest(version: str):
        path = _manifest_path(version)
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"清单版本 {version} 不存在")
        return ManifestInfo.model_validate_json(path.read_text(encoding="utf-8"))

    @app.post("/manifests/{version}/activate", response_model=CurrentVersion)
    def activate_manifest(version: str):
        """原激活入口：只更新常规版本；存在有效预约时生效版本仍由预约决定。"""
        path = _manifest_path(version)
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"清单版本 {version} 不存在")
        _write_pointer(version)
        return CurrentVersion(current_version=version)

    @app.get("/current-version", response_model=CurrentVersion)
    def current_version():
        """常规版本指针（原语义保持不变）。生效版本请看 /schedule。"""
        return CurrentVersion(current_version=_read_pointer())

    # ---------------- 预约生效时段 ----------------

    @app.post("/reservations", response_model=ReservationInfo, status_code=201)
    def create_reservation(body: ReservationSubmit):
        # 预约只能针对已登记的清单
        if not _manifest_path(body.version).exists():
            raise HTTPException(status_code=404, detail=f"清单版本 {body.version} 不存在，无法预约")
        now = scheduling.utc_now()
        rsv = Reservation(
            reservation_id=f"rsv-{uuid.uuid4().hex[:12]}",
            version=body.version,
            start_at=body.start_at.astimezone(timezone.utc),
            end_at=body.end_at.astimezone(timezone.utc),
            registered_at=now,
            reason=body.reason,
        )
        try:
            store.add(rsv)
        except ReservationSaveError as exc:
            # 保存失败沿用上次安排：本次预约不生效，返回 503 提示稍后重试
            raise HTTPException(status_code=503, detail=str(exc))
        return _reservation_info(rsv, now)

    @app.get("/reservations", response_model=list[ReservationInfo])
    def list_reservations():
        now = scheduling.utc_now()
        return [_reservation_info(r, now) for r in store.list_all()]

    @app.get("/reservations/{reservation_id}", response_model=ReservationInfo)
    def get_reservation(reservation_id: str):
        rsv = store.get(reservation_id)
        if rsv is None:
            raise HTTPException(status_code=404, detail="预约不存在")
        return _reservation_info(rsv, scheduling.utc_now())

    @app.post("/reservations/{reservation_id}/cancel", response_model=ReservationInfo)
    def cancel_reservation(reservation_id: str):
        try:
            rsv = store.cancel(reservation_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="预约不存在")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ReservationSaveError as exc:
            # 取消的保存同样遵循“保存失败沿用上次安排”
            raise HTTPException(status_code=503, detail=str(exc))
        return _reservation_info(rsv, scheduling.utc_now())

    @app.get("/schedule", response_model=ScheduleStatus)
    def schedule_status():
        """当前版本 + 下一次实际换版的时间与版本（同版交接已跳过）。"""
        return build_schedule_status()

    return app


def _write_pointer(version: str) -> None:
    ptr = DATA_DIR / POINTER_FILE
    ptr_tmp = ptr.with_suffix(".tmp")
    ptr_tmp.write_text(version, encoding="utf-8")
    os.replace(ptr_tmp, ptr)


app = create_app()
