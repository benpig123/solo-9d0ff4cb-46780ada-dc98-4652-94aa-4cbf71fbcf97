"""预约选版/换版/持久化的纯逻辑单测。

不依赖 FastAPI 服务栈，直接驱动 ReservationStore 与纯函数，
覆盖：半开区间、最后登记优先、取消回退、同版交接跳过、
保存失败沿用上次安排、重启恢复、文件损坏容错。
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.scheduling import (
    Reservation,
    ReservationSaveError,
    ReservationStore,
    effective_version,
    next_actual_switch,
    select_active_reservation,
)

UTC = timezone.utc
T0 = datetime(2026, 12, 6, 22, 0, 0, tzinfo=UTC)


def _rsv(rid, version, start, end, registered=None, cancelled=False) -> Reservation:
    return Reservation(
        reservation_id=rid,
        version=version,
        start_at=start,
        end_at=end,
        registered_at=registered or T0,
        cancelled=cancelled,
    )


def test_half_open_window_includes_start_excludes_end():
    r = _rsv("r1", "v2", T0, T0 + timedelta(hours=2))
    assert r.is_active_at(T0) is True                    # 含起点
    assert r.is_active_at(T0 + timedelta(hours=1)) is True
    assert r.is_active_at(T0 + timedelta(hours=2)) is False  # 不含终点
    assert r.is_active_at(T0 - timedelta(seconds=1)) is False


def test_effective_version_falls_back_to_regular():
    r = _rsv("r1", "v2", T0 + timedelta(hours=1), T0 + timedelta(hours=2))
    version, hit = effective_version([r], "v1", T0)
    assert version == "v1" and hit is None
    version, hit = effective_version([r], "v1", T0 + timedelta(hours=1, minutes=30))
    assert version == "v2" and hit.reservation_id == "r1"
    # 结束后回到常规版本
    version, hit = effective_version([r], "v1", T0 + timedelta(hours=2))
    assert version == "v1" and hit is None


def test_overlapping_reservations_last_registered_wins():
    r1 = _rsv("r1", "v2", T0, T0 + timedelta(hours=2), registered=T0)
    r2 = _rsv("r2", "v3", T0 + timedelta(minutes=30), T0 + timedelta(hours=1),
              registered=T0 + timedelta(minutes=10))
    at = T0 + timedelta(minutes=45)
    assert select_active_reservation([r1, r2], at).reservation_id == "r2"
    assert effective_version([r1, r2], "v1", at)[0] == "v3"
    # 登记顺序倒过来传入，结果仍由 registered_at 决定，与列表顺序无关
    assert select_active_reservation([r2, r1], at).reservation_id == "r2"
    # r2 窗口结束后，仍有效且最后登记的是 r1
    at2 = T0 + timedelta(minutes=75)
    assert effective_version([r1, r2], "v1", at2)[0] == "v2"


def test_cancelled_reservation_never_active():
    r1 = _rsv("r1", "v2", T0, T0 + timedelta(hours=2), cancelled=True)
    version, hit = effective_version([r1], "v1", T0 + timedelta(minutes=10))
    assert version == "v1" and hit is None


def test_next_switch_reports_real_changes_and_skips_same_version_handover():
    # 常规 v1；r1: [T0, T0+2h) -> v2；r2: [T0+1h, T0+3h) -> v2（与 r1 同版）
    r1 = _rsv("r1", "v2", T0, T0 + timedelta(hours=2), registered=T0)
    r2 = _rsv("r2", "v2", T0 + timedelta(hours=1), T0 + timedelta(hours=3),
              registered=T0 + timedelta(minutes=5))
    switch = next_actual_switch([r1, r2], "v1", T0 - timedelta(minutes=1))
    # T0+1h 的同版交接必须跳过；下一次实际换版是 T0 的 v1->v2
    assert switch == (T0, "v2")
    # 从 v2 生效期间看：r1/r2 同版交接跳过，T0+3h 回到 v1
    switch = next_actual_switch([r1, r2], "v1", T0 + timedelta(minutes=5))
    assert switch == (T0 + timedelta(hours=3), "v1")


def test_next_switch_none_when_no_future_change():
    r1 = _rsv("r1", "v2", T0 - timedelta(hours=2), T0 - timedelta(hours=1))
    assert next_actual_switch([r1], "v1", T0) is None
    # 未来只有同版事件：无实际换版
    r2 = _rsv("r2", "v1", T0 + timedelta(hours=1), T0 + timedelta(hours=2))
    assert next_actual_switch([r2], "v1", T0) is None


def test_store_persists_and_reloads(tmp_path):
    store = ReservationStore(tmp_path)
    store.load()
    r1 = _rsv("r1", "v2", T0, T0 + timedelta(hours=2))
    store.add(r1)
    assert (tmp_path / "reservations.json").exists()

    reopened = ReservationStore(tmp_path)
    reopened.load()
    got = reopened.get("r1")
    assert got is not None and got.version == "v2"
    # UTC 往返不丢时区，半开区间语义保持
    assert got.is_active_at(T0) and not got.is_active_at(T0 + timedelta(hours=2))


def test_save_failure_keeps_previous_arrangement(tmp_path):
    store = ReservationStore(tmp_path)
    store.load()
    r1 = _rsv("r1", "v2", T0, T0 + timedelta(hours=2))
    store.add(r1)

    # 登记新预约时落盘失败：内存与磁盘都维持上次安排
    store.simulate_save_failure = True
    r2 = _rsv("r2", "v3", T0, T0 + timedelta(hours=2), registered=T0 + timedelta(minutes=1))
    with pytest.raises(ReservationSaveError):
        store.add(r2)
    assert store.get("r2") is None
    assert store.get("r1") is not None

    # 取消失败同样回滚，预约仍然有效
    with pytest.raises(ReservationSaveError):
        store.cancel("r1")
    assert store.get("r1").cancelled is False

    # 恢复可写后，新安排正常落盘
    store.simulate_save_failure = False
    store.add(r2)
    assert store.get("r2").version == "v3"
    reopened = ReservationStore(tmp_path)
    reopened.load()
    assert {x.reservation_id for x in reopened.list_all()} == {"r1", "r2"}


def test_corrupt_file_does_not_block_startup(tmp_path):
    (tmp_path / "reservations.json").write_text("{不是合法 JSON", encoding="utf-8")
    store = ReservationStore(tmp_path)
    store.load()  # 不抛异常
    assert store.list_all() == []
    # 备份文件存在，且仍可正常登记新预约
    assert any(tmp_path.glob("reservations.corrupt-*.json"))
    store.add(_rsv("r1", "v2", T0, T0 + timedelta(hours=1)))
    assert store.get("r1") is not None
