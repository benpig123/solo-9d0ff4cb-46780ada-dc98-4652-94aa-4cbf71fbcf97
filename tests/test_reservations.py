"""预约生效时段的端到端集成测试。

复用 conftest 的三服务 in-process 栈，通过给 registry 的 utc_now 打补丁
把“当前时间”固定到可控时刻，覆盖：
- 预约登记/校验/列表/取消的 HTTP 语义；
- 有效预约覆盖常规版本、结束后回退；
- 重叠预约最后登记优先；
- 协调端无版本查询按当时生效清单、显式版本固定查完；
- /schedule 的下一次实际换版（同版交接跳过）；
- 保存失败 503 且沿用上次安排；
- 重启后按已保存预约恢复选版。
"""
from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import req

# 注意：不能在模块顶层 import app.registry——conftest 的 session fixture
# 才设置 REGISTRY_DATA_DIR，提前 import 会把数据目录定格成默认 /data。
# 用例统一通过 stack["registry_mod"] 取已在正确环境下加载的模块。

REGISTRY = "http://registry:8000"
COORD = "http://coordinator:8020"

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 22, 0, 0, tzinfo=UTC)


class _Clock:
    """可变时钟：registry 内所有 utc_now() 都经它取值，用例拨动 current 即可。"""

    def __init__(self, start: datetime):
        self.current = start

    def __call__(self) -> datetime:
        return self.current


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture()
def registry_mod(stack):
    return stack["registry_mod"]


@pytest.fixture()
def clock(registry_mod, monkeypatch):
    # 必须 patch 源头模块：registry 以 scheduling.utc_now 的方式取时钟，
    # ReservationStore 内部的时间戳也走这里，单处打补丁即可全局生效。
    import app.scheduling as scheduling_mod

    holder = _Clock(NOW)
    monkeypatch.setattr(scheduling_mod, "utc_now", holder)
    return holder


@pytest.fixture(autouse=True)
def _reset_store(registry_mod, clock):
    """依赖 clock 确保每个用例都已打补丁；复位预约的内存与磁盘状态。"""
    store = registry_mod.store

    def _wipe():
        store.clear()
        # 持久化文件也必须删除，否则重启类用例会读到上一个用例落盘的预约
        store.path.unlink(missing_ok=True)
        for backup in store.data_dir.glob("reservations.corrupt-*.json"):
            backup.unlink(missing_ok=True)
        # 集成栈是 session 级共享：别的测试文件可能把常规指针切到 v2，恢复基线 v1
        (registry_mod.DATA_DIR / "CURRENT").write_text("v1", encoding="utf-8")

    _wipe()
    yield
    _wipe()
    store.simulate_save_failure = False


def _reserve(stack, version, start, end, expect=(201,), reason=None):
    body = {
        "version": version,
        "start_at": _iso(start),
        "end_at": _iso(end),
        "reason": reason,
    }
    return req(stack, REGISTRY, "POST", "/reservations", body)


def test_reservation_validation_errors(stack):
    # 清单不存在 -> 404
    r = _reserve(stack, "nope", NOW, NOW + timedelta(hours=1))
    assert r.status_code == 404
    # 终点 <= 起点 -> 422
    r = _reserve(stack, "v2", NOW + timedelta(hours=1), NOW)
    assert r.status_code == 422
    # naive 时间 -> 422
    r = req(
        stack,
        REGISTRY,
        "POST",
        "/reservations",
        {"version": "v2", "start_at": "2026-12-06T22:00:00", "end_at": "2026-12-06T23:00:00"},
    )
    assert r.status_code == 422


def test_reservation_overrides_regular_then_reverts(stack, registry_mod, clock):
    # 初始常规版本 v1，无预约时生效版本就是 v1
    r = req(stack, REGISTRY, "GET", "/schedule")
    sched = r.json()
    assert sched["regular_version"] == "v1"
    assert sched["effective_version"] == "v1"
    assert sched["effective_source"] == "regular"
    assert sched["next_switch_at"] is None

    # 预约 v2 在 [NOW+1h, NOW+2h) 生效
    r = _reserve(stack, "v2", NOW + timedelta(hours=1), NOW + timedelta(hours=2), reason="夜间批次A")
    assert r.status_code == 201
    rid = r.json()["reservation_id"]
    assert r.json()["state"] == "scheduled"

    # 当前仍在预约前：生效版本保持 v1，下一次换版指向 v2
    sched = req(stack, REGISTRY, "GET", "/schedule").json()
    assert sched["effective_version"] == "v1"
    assert sched["next_switch_at"] == _iso(NOW + timedelta(hours=1))
    assert sched["next_switch_version"] == "v2"

    # 时钟拨到生效窗口内：预约覆盖常规版本
    clock.current = NOW + timedelta(hours=1, minutes=30)
    sched = req(stack, REGISTRY, "GET", "/schedule").json()
    assert sched["effective_version"] == "v2"
    assert sched["effective_source"] == "reservation"
    assert sched["active_reservation_id"] == rid
    # /manifests/current 也反映生效清单
    current = req(stack, REGISTRY, "GET", "/manifests/current").json()
    assert current["version"] == "v2"
    # 常规指针未被改动
    assert req(stack, REGISTRY, "GET", "/current-version").json()["current_version"] == "v1"

    # 窗口结束（半开，终点不含）：回退常规版本
    clock.current = NOW + timedelta(hours=2)
    sched = req(stack, REGISTRY, "GET", "/schedule").json()
    assert sched["effective_version"] == "v1"
    assert sched["active_reservation_id"] is None


def test_overlapping_reservations_last_registered_wins(stack, registry_mod, clock):
    # r1 先登记 v2，覆盖 [NOW, NOW+2h)
    r1 = _reserve(stack, "v2", NOW, NOW + timedelta(hours=2)).json()["reservation_id"]
    # r2 后登记 v1（即常规版本），与 r1 重叠 [NOW+30m, NOW+1h)
    r2 = _reserve(
        stack, "v1", NOW + timedelta(minutes=30), NOW + timedelta(hours=1)
    ).json()["reservation_id"]

    clock.current = NOW + timedelta(minutes=45)
    sched = req(stack, REGISTRY, "GET", "/schedule").json()
    # 重叠窗口内最后登记的 r2 胜出，即使它指向常规版本
    assert sched["effective_version"] == "v1"
    assert sched["active_reservation_id"] == r2

    # r2 结束后，仍有效的 r1 接回
    clock.current = NOW + timedelta(hours=1, minutes=1)
    sched = req(stack, REGISTRY, "GET", "/schedule").json()
    assert sched["effective_version"] == "v2"
    assert sched["active_reservation_id"] == r1


def test_cancel_reservation_reverts_to_remaining_then_regular(stack, registry_mod, clock):
    r1 = _reserve(stack, "v2", NOW, NOW + timedelta(hours=2)).json()
    r2 = _reserve(
        stack, "v1", NOW + timedelta(minutes=30), NOW + timedelta(hours=1)
    ).json()

    clock.current = NOW + timedelta(minutes=45)
    assert req(stack, REGISTRY, "GET", "/schedule").json()["effective_version"] == "v1"

    # 取消最后登记的 r2：立刻回到仍有效的 r1
    r = req(stack, REGISTRY, "POST", f"/reservations/{r2['reservation_id']}/cancel", None)
    assert r.status_code == 200 and r.json()["cancelled"] is True
    sched = req(stack, REGISTRY, "GET", "/schedule").json()
    assert sched["effective_version"] == "v2"
    assert sched["active_reservation_id"] == r1["reservation_id"]

    # 再取消 r1：没有有效预约，回常规版本
    req(stack, REGISTRY, "POST", f"/reservations/{r1['reservation_id']}/cancel", None)
    sched = req(stack, REGISTRY, "GET", "/schedule").json()
    assert sched["effective_version"] == "v1" and sched["active_reservation_id"] is None

    # 重复取消 -> 409；未知 id -> 404
    r = req(stack, REGISTRY, "POST", f"/reservations/{r1['reservation_id']}/cancel", None)
    assert r.status_code == 409
    assert req(stack, REGISTRY, "POST", "/reservations/rsv-missing/cancel", None).status_code == 404
    # 列表里可看到 cancelled 状态
    states = {item["reservation_id"]: item["state"]
              for item in req(stack, REGISTRY, "GET", "/reservations").json()}
    assert states[r1["reservation_id"]] == "cancelled"


def test_coordinator_uses_effective_manifest_and_pins_explicit(stack, registry_mod, clock):
    _reserve(stack, "v2", NOW, NOW + timedelta(hours=2))
    clock.current = NOW + timedelta(minutes=5)

    # 不带版本：按生效预约锁定 v2，并带来源溯源
    r = req(stack, COORD, "POST", "/queries", {})
    assert r.status_code == 201
    data = r.json()
    assert data["version"] == "v2"
    assert data["effective_source"] == "reservation"
    assert data["active_reservation_id"] is not None

    # 显式 v1：无视预约，固定 v1 查完
    pinned = req(stack, COORD, "POST", "/queries", {"version": "v1"}).json()
    assert pinned["version"] == "v1" and pinned["effective_source"] is None

    # 协调端透传版本视图
    view = req(stack, COORD, "GET", "/schedule").json()
    assert view["effective_version"] == "v2"


def test_schedule_skips_same_version_handover(stack, registry_mod, clock):
    # 常规 v1；两个相邻/重叠且同为 v2 的预约：交接不应产生实际换版事件
    _reserve(stack, "v2", NOW, NOW + timedelta(hours=2))
    _reserve(stack, "v2", NOW + timedelta(hours=1), NOW + timedelta(hours=3))
    clock.current = NOW - timedelta(minutes=1)
    sched = req(stack, REGISTRY, "GET", "/schedule").json()
    # 第一次实际换版仍是 NOW 的 v1->v2（NOW+1h 的 v2->v2 被跳过）
    assert sched["next_switch_at"] == _iso(NOW)
    assert sched["next_switch_version"] == "v2"

    clock.current = NOW + timedelta(minutes=30)
    sched = req(stack, REGISTRY, "GET", "/schedule").json()
    # 下一实际换版是 v2 全部结束后回到 v1
    assert sched["next_switch_at"] == _iso(NOW + timedelta(hours=3))
    assert sched["next_switch_version"] == "v1"


def test_save_failure_returns_503_and_keeps_previous_arrangement(stack, registry_mod, clock):
    ok = _reserve(stack, "v2", NOW, NOW + timedelta(hours=2))
    assert ok.status_code == 201
    rid = ok.json()["reservation_id"]

    # 打开失败注入：新预约登记被拒（用与已存预约不同的窗口，保证语义可辨）
    registry_mod.store.simulate_save_failure = True
    r = _reserve(stack, "v2", NOW + timedelta(hours=3), NOW + timedelta(hours=4))
    assert r.status_code == 503
    assert "沿用上次安排" in r.json()["detail"]

    # 取消同样失败且不改变状态
    r = req(stack, REGISTRY, "POST", f"/reservations/{rid}/cancel", None)
    assert r.status_code == 503

    # 生效安排仍是上次保存的 r1
    clock.current = NOW + timedelta(minutes=5)
    sched = req(stack, REGISTRY, "GET", "/schedule").json()
    assert sched["effective_version"] == "v2"
    assert sched["active_reservation_id"] == rid
    listed = req(stack, REGISTRY, "GET", "/reservations").json()
    assert len(listed) == 1 and listed[0]["cancelled"] is False

    # 关闭注入后服务恢复可写
    registry_mod.store.simulate_save_failure = False
    r = _reserve(stack, "v2", NOW + timedelta(hours=3), NOW + timedelta(hours=4))
    assert r.status_code == 201


def test_restart_reloads_saved_reservations_and_reselects(stack, registry_mod):
    rid = _reserve(stack, "v2", NOW, NOW + timedelta(hours=2)).json()["reservation_id"]
    data_dir = registry_mod.DATA_DIR

    # 模拟 registry 重启：新建 store 从磁盘恢复
    from app.scheduling import ReservationStore, effective_version

    restarted = ReservationStore(data_dir)
    restarted.load()
    got = restarted.get(rid)
    assert got is not None and got.version == "v2" and got.cancelled is False

    # 重启后在生效窗口内按已保存预约 + 当前时间选版
    moment = NOW + timedelta(minutes=10)
    version, hit = effective_version(restarted.list_all(), "v1", moment)
    assert version == "v2" and hit.reservation_id == rid
