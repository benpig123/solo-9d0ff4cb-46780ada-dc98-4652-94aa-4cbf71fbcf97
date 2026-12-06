"""预约生效时段（scheduled reservations）核心逻辑。

术语：
- 常规版本（regular）：由 registry 的 CURRENT 指针维护，即原激活入口更新的版本；
- 预约（reservation）：发布工程师为已存在清单预约的生效时段 [start_at, end_at)，
  时间一律使用 UTC，含起点、不含终点；
- 生效版本（effective）：某一时刻真正对外服务的版本——若该时刻有有效预约，
  取“最后登记成功”的预约所指清单，否则取常规版本。

本模块刻意不依赖 FastAPI：存储/选版/下一次换版均为可单测的纯逻辑，
registry 只做薄薄一层 HTTP 适配。

持久化：
- 所有预约写入单个 JSON 文件，临时文件 + os.replace 原子改名；
- 保存失败（含测试注入的模拟失败）时抛 ReservationSaveError，
  内存状态不改变，即“保存失败沿用上次安排”；
- 启动时从该文件恢复；文件损坏不阻断启动，退回空预约集合并保留损坏文件备份。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

RESERVATIONS_FILE = "reservations.json"


class ReservationSaveError(RuntimeError):
    """预约落盘失败：调用方应保持原有安排不变。"""


def utc_now() -> datetime:
    """统一取 UTC 当前时间（tz-aware），测试可对该函数打补丁。"""
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        # schemas 层已拒绝 naive 时间，这里再兜底一次
        raise ValueError("时间必须带时区（UTC）")
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    """统一 UTC ISO-8601 输出，以 Z 结尾。"""
    return _ensure_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Reservation:
    reservation_id: str
    version: str
    start_at: datetime          # tz-aware UTC
    end_at: datetime            # tz-aware UTC，半开区间：start <= t < end
    registered_at: datetime     # 登记成功时刻，决定“最后登记优先”
    sequence: int = 0           # 存储层分配的严格递增登记序号，同刻登记的最终裁决
    reason: Optional[str] = None
    cancelled: bool = False
    cancelled_at: Optional[datetime] = None

    def to_record(self) -> dict:
        data = asdict(self)
        for key in ("start_at", "end_at", "registered_at", "cancelled_at"):
            if data[key] is not None:
                data[key] = _iso(data[key])
        return data

    @classmethod
    def from_record(cls, data: dict) -> "Reservation":
        def parse(value: Optional[str]) -> Optional[datetime]:
            if value is None:
                return None
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)

        return cls(
            reservation_id=data["reservation_id"],
            version=data["version"],
            start_at=parse(data["start_at"]),  # type: ignore[arg-type]
            end_at=parse(data["end_at"]),  # type: ignore[arg-type]
            registered_at=parse(data["registered_at"]),  # type: ignore[arg-type]
            sequence=int(data.get("sequence", 0)),
            reason=data.get("reason"),
            cancelled=bool(data.get("cancelled", False)),
            cancelled_at=parse(data.get("cancelled_at")),
        )

    def is_active_at(self, moment: datetime) -> bool:
        """时刻 moment 是否落在本预约的半开区间内（已取消的预约无效）。"""
        if self.cancelled:
            return False
        moment = _ensure_utc(moment)
        return self.start_at <= moment < self.end_at

    def state_at(self, moment: datetime) -> str:
        """供列表 API 展示的派生状态。"""
        moment = _ensure_utc(moment)
        if self.cancelled:
            return "cancelled"
        if moment < self.start_at:
            return "scheduled"
        if moment < self.end_at:
            return "active"
        return "expired"


def select_active_reservation(
    reservations: list[Reservation], moment: datetime
) -> Optional[Reservation]:
    """返回 moment 时刻的生效预约。

    多个预约同时有效时，用最后登记成功的清单——
    先比 registered_at；同一时刻登记（如批量登记）则由存储层分配的
    严格递增 sequence 裁决，保证“后者覆盖前者”确定且可复现。
    """
    active = [r for r in reservations if r.is_active_at(moment)]
    if not active:
        return None
    return max(active, key=lambda r: (r.registered_at, r.sequence))


def effective_version(
    reservations: list[Reservation], regular_version: str, moment: datetime
) -> tuple[str, Optional[Reservation]]:
    """某时刻真正生效的版本：有效预约优先，否则常规版本。"""
    hit = select_active_reservation(reservations, moment)
    if hit is None:
        return regular_version, None
    return hit.version, hit


def next_actual_switch(
    reservations: list[Reservation],
    regular_version: str,
    moment: datetime,
) -> Optional[tuple[datetime, str]]:
    """计算下一次“实际换版”的 (时刻, 新版本)；同版交接跳过，没有则返回 None。

    做法：把所有未取消预约的起点/终点作为候选事件时刻，按时序逐个推演
    生效版本，只在版本确实发生变化时报告一次。取消的预约整体不参与推演。
    """
    moment = _ensure_utc(moment)
    live = [r for r in reservations if not r.cancelled]
    event_times = sorted(
        {t for r in live for t in (r.start_at, r.end_at) if t > moment}
    )
    current_version, _ = effective_version(live, regular_version, moment)
    for event_time in event_times:
        # 事件时刻本身：起点已生效（<=），终点已失效（<），与半开区间一致
        candidate_version, _ = effective_version(live, regular_version, event_time)
        if candidate_version != current_version:
            return event_time, candidate_version
        current_version = candidate_version
    return None


class ReservationStore:
    """预约集合的线程安全存储，带原子持久化与失败注入。"""

    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / RESERVATIONS_FILE
        self._lock = threading.RLock()
        self._items: dict[str, Reservation] = {}
        # 严格递增的登记序号：即使同刻登记，也能确定“谁是最后登记成功”
        self._next_seq = 1
        # 测试/演练开关：置 True 后下一次落盘必然失败，内存安排保持不变
        self.simulate_save_failure = False

    # ---------------- 持久化 ----------------

    def load(self) -> None:
        with self._lock:
            self._items.clear()
            self._next_seq = 1
            if not self.path.exists():
                return
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                for record in payload.get("reservations", []):
                    rsv = Reservation.from_record(record)
                    self._items[rsv.reservation_id] = rsv
                # 序号水位取已存最大值 +1，重启后继续单调递增
                if self._items:
                    self._next_seq = max(r.sequence for r in self._items.values()) + 1
            except (OSError, ValueError, KeyError) as exc:
                # 损坏文件不阻断启动：备份后退回空集合，仍可重新登记预约
                backup = self.path.with_suffix(f".corrupt-{int(utc_now().timestamp())}.json")
                try:
                    self.path.replace(backup)
                except OSError:
                    pass
                print(f"[registry] 预约文件损坏，已忽略并备份到 {backup}: {exc}")

    def _persist_locked(self) -> None:
        if self.simulate_save_failure:
            # 模拟磁盘不可写/权限错误；在写临时文件之前抛出，现场不留半成品
            raise ReservationSaveError("模拟保存失败：存储不可用，沿用上次安排")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "saved_at": _iso(utc_now()),
            "reservations": [r.to_record() for r in self.list_all_locked()],
        }
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=self.data_dir,
                prefix=RESERVATIONS_FILE + ".",
                suffix=".tmp",
                delete=False,
                encoding="utf-8",
            ) as tmp:
                json.dump(payload, tmp, ensure_ascii=False, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp_name = tmp.name
            os.replace(tmp_name, self.path)
        except OSError as exc:
            try:
                if os.path.exists(tmp_name):  # type: ignore[possibly-undefined]
                    os.unlink(tmp_name)  # type: ignore[possibly-undefined]
            except OSError:
                pass
            raise ReservationSaveError(f"预约落盘失败，沿用上次安排: {exc}") from exc

    # ---------------- 操作 ----------------

    def list_all_locked(self) -> list[Reservation]:
        # 登记顺序天然有序；字典保序，加载时也是按文件顺序
        return list(self._items.values())

    def list_all(self) -> list[Reservation]:
        with self._lock:
            return self.list_all_locked()

    def get(self, reservation_id: str) -> Optional[Reservation]:
        with self._lock:
            return self._items.get(reservation_id)

    def add(self, reservation: Reservation) -> None:
        """登记新预约：落盘成功才提交。

        先写入内存再持久化，失败即在锁内回滚——持锁期间外部观察不到半成品，
        效果等价于“保存失败沿用上次安排”。
        """
        with self._lock:
            if reservation.reservation_id in self._items:
                raise ReservationSaveError(
                    f"预约 {reservation.reservation_id} 已存在"
                )
            reservation.sequence = self._next_seq
            self._items[reservation.reservation_id] = reservation
            try:
                self._persist_locked()
            except ReservationSaveError:
                self._items.pop(reservation.reservation_id, None)
                raise
            self._next_seq += 1

    def cancel(self, reservation_id: str) -> Reservation:
        """取消预约：同样先落盘成功再提交内存状态。"""
        with self._lock:
            rsv = self._items.get(reservation_id)
            if rsv is None:
                raise KeyError(reservation_id)
            if rsv.cancelled:
                raise ValueError(f"预约 {reservation_id} 已取消")
            original = (rsv.cancelled, rsv.cancelled_at)
            rsv.cancelled = True
            rsv.cancelled_at = utc_now()
            try:
                self._persist_locked()
            except ReservationSaveError:
                rsv.cancelled, rsv.cancelled_at = original
                raise
            return rsv

    def clear(self) -> None:
        """仅供测试复位。"""
        with self._lock:
            self._items.clear()
            self._next_seq = 1
            self.simulate_save_failure = False
