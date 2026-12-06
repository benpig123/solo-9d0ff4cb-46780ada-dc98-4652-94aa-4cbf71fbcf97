#!/usr/bin/env python3
"""预约生效时段的真实 HTTP 实测脚本（仅标准库）。

用真实时间（UTC）安排“几秒后生效、十几秒后结束”的预约，驱动本地四服务栈，
覆盖需求中的关键场景：
  A. 预约生效前/中/后，生效版本与 /schedule 的下一次换版；
  B. 两个预约重叠，最后登记成功的清单生效；
  C. 取消预约后回到仍有效预约、再回到常规版本；
  D. 同版交接跳过（/schedule 不报告 v2->v2 的假换版）；
  E. 协调端：无版本查询按当时生效清单，显式版本固定查完；
  F. 保存失败（由 RESERVATION_SIMULATE_SAVE_FAILURE 注入）沿用上次安排；
  G. 重启 registry 后按已保存预约恢复选版。

用法：先 ./scripts/run_local.sh start，再 python3 scripts/demo_reservations.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REGISTRY = os.environ.get("REGISTRY_URL", "http://localhost:8000")
COORD = os.environ.get("COORDINATOR_URL", "http://localhost:8020")
UTC = timezone.utc
PASS, FAIL = 0, 0


def call(method: str, url: str, body=None, expect=(200, 201, 202)):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())
    except urllib.error.URLError:
        # 进程重启窗口内连接被拒/未监听：视为不可用，便于轮询等待
        return 0, {}


def check(name: str, cond: bool, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def banner(t):
    print("\n" + "=" * 72 + f"\n  {t}\n" + "=" * 72)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def reserve(version, start, end, reason=""):
    return call(
        "POST", f"{REGISTRY}/reservations",
        {"version": version, "start_at": iso(start), "end_at": iso(end), "reason": reason},
    )


def schedule():
    return call("GET", f"{REGISTRY}/schedule")[1]


def wait_until(target: datetime):
    delta = (target - datetime.now(UTC)).total_seconds()
    if delta > 0:
        time.sleep(delta + 0.05)


def restart_registry(root: Path, extra_env: dict | None = None, log_name: str = "restart-registry.log"):
    """只重启 registry（其余服务保持运行）：先停旧进程释放 8000，再以新环境启动。"""
    pid_file = root / ".run" / "registry.pid"
    if pid_file.exists():
        try:
            os.kill(int(pid_file.read_text().strip()), 15)
        except (ProcessLookupError, ValueError):
            pass
        pid_file.unlink(missing_ok=True)
    for _ in range(20):  # 等端口释放
        if call("GET", f"{REGISTRY}/health")[0] != 200:
            break
        time.sleep(0.25)
    env = dict(os.environ)
    pylibs = root / ".pylibs" / "lib" / "python3.11" / "site-packages"
    env["PYTHONPATH"] = str(root) + (os.pathsep + str(pylibs) if pylibs.exists() else "")
    env["REGISTRY_DATA_DIR"] = str(root / "data" / "registry")
    if extra_env:
        env.update(extra_env)
    log = open(root / ".run" / log_name, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.registry:app", "--host", "127.0.0.1", "--port", "8000"],
        cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    (root / ".run" / "registry.pid").write_text(str(proc.pid))
    for _ in range(40):
        if call("GET", f"{REGISTRY}/health")[0] == 200:
            return proc, log
        time.sleep(0.25)
    proc.terminate()
    raise RuntimeError(f"registry 重启超时，见 {root / '.run' / log_name}")


def main() -> int:
    code, health = call("GET", f"{REGISTRY}/health")
    if code != 200:
        print("registry 不可达，请先 ./scripts/run_local.sh start")
        return 1
    print("registry health:", json.dumps(health, ensure_ascii=False))

    # 干净起点：常规版本切回 v1
    call("POST", f"{REGISTRY}/manifests/v1/activate", {})
    base = datetime.now(UTC).replace(microsecond=0)
    print(f"基线时刻 now0={iso(base)}，常规版本 v1")

    # ---------- A/B：登记两个重叠预约，验证最后登记优先 ----------
    banner("A/B 登记重叠预约：r1(v2) 宽窗口，r2(v1) 嵌套窗口且后登记")
    r1_start, r1_end = base + timedelta(seconds=3), base + timedelta(seconds=15)
    r2_start, r2_end = base + timedelta(seconds=6), base + timedelta(seconds=10)
    c, r1 = reserve("v2", r1_start, r1_end, "夜间批次-宽窗")
    check("r1 登记成功 201", c == 201, str(r1))
    c, r2 = reserve("v1", r2_start, r2_end, "夜间批次-嵌套后登记")
    check("r2 登记成功 201", c == 201, str(r2))
    check("登记序号严格递增 r2.seq > r1.seq", r2["sequence"] > r1["sequence"],
          f"{r2['sequence']} vs {r1['sequence']}")

    s = schedule()
    check("生效前：当前生效=常规 v1", s["effective_version"] == "v1")
    check("生效前：下一次换版指向 r1 起点的 v2",
          s["next_switch_version"] == "v2" and s["next_switch_at"] == iso(r1_start),
          json.dumps(s, ensure_ascii=False))

    # 进入 r1 窗口（r2 尚未开始）：应为 v2
    wait_until(r1_start)
    s = schedule()
    check("r1 窗口内、r2 未开始：生效 v2（预约覆盖常规）",
          s["effective_version"] == "v2" and s["effective_source"] == "reservation"
          and s["active_reservation_id"] == r1["reservation_id"], json.dumps(s, ensure_ascii=False))
    check("/manifests/current 同步反映生效 v2",
          call("GET", f"{REGISTRY}/manifests/current")[1]["version"] == "v2")
    check("常规指针仍是 v1（激活入口语义不变）",
          call("GET", f"{REGISTRY}/current-version")[1]["current_version"] == "v1")

    # 进入重叠窗口：最后登记的 r2（v1）胜出
    wait_until(r2_start)
    s = schedule()
    check("重叠窗口：最后登记的 r2(v1) 胜出",
          s["effective_version"] == "v1" and s["active_reservation_id"] == r2["reservation_id"],
          json.dumps(s, ensure_ascii=False))

    # ---------- E：协调端按生效清单查询；显式版本固定 ----------
    banner("E 协调查询：无版本跟随生效清单，显式版本固定")
    c, q_eff = call("POST", f"{COORD}/queries", {})
    check("无版本查询锁定当时生效版本 v1 且标注来源 reservation",
          c == 201 and q_eff["version"] == "v1" and q_eff["effective_source"] == "reservation",
          json.dumps(q_eff, ensure_ascii=False)[:200])
    c, q_pin = call("POST", f"{COORD}/queries", {"version": "v2"})
    check("显式 v2 查询无视预约固定 v2", c == 201 and q_pin["version"] == "v2"
          and q_pin["effective_source"] is None)
    check("协调端透传 /schedule", call("GET", f"{COORD}/schedule")[1]["effective_version"] == "v1")

    # ---------- C：取消 r2，回到 r1 ----------
    banner("C 取消预约：取消 r2 后回到仍有效的 r1(v2)")
    c, cancelled = call("POST", f"{REGISTRY}/reservations/{r2['reservation_id']}/cancel", {})
    check("取消 r2 成功", c == 200 and cancelled["cancelled"] is True, str(cancelled))
    s = schedule()
    check("取消后立即回到 r1 的 v2",
          s["effective_version"] == "v2" and s["active_reservation_id"] == r1["reservation_id"],
          json.dumps(s, ensure_ascii=False))
    c, _ = call("POST", f"{REGISTRY}/reservations/{r2['reservation_id']}/cancel", {})
    check("重复取消返回 409", c == 409)

    # r1 结束：回到常规 v1
    wait_until(r1_end)
    s = schedule()
    check("r1 结束（半开不含终点）：回退常规 v1",
          s["effective_version"] == "v1" and s["active_reservation_id"] is None
          and s["next_switch_at"] is None, json.dumps(s, ensure_ascii=False))

    # ---------- D：同版交接跳过 ----------
    banner("D 同版交接跳过：两个相邻的 v2 预约不产生 v2->v2 换版")
    b2 = datetime.now(UTC).replace(microsecond=0)
    a_start, a_end = b2 + timedelta(seconds=3), b2 + timedelta(seconds=7)
    b_start, b_end = b2 + timedelta(seconds=7), b2 + timedelta(seconds=11)  # 与 a 首尾相接
    reserve("v2", a_start, a_end, "同版-A")
    reserve("v2", b_start, b_end, "同版-B")
    s = schedule()
    # 从现在到 a_start 是 v1->v2；a_end/b_start 的 v2->v2 必须被跳过
    check("下一次实际换版只有 v1->v2（同版交接跳过）",
          s["next_switch_version"] == "v2" and s["next_switch_at"] == iso(a_start),
          json.dumps(s, ensure_ascii=False))
    wait_until(b2 + timedelta(seconds=9))  # 已在 B 窗口
    s = schedule()
    check("B 窗口内仍为 v2，下一实际换版是回到 v1（B 终点）",
          s["effective_version"] == "v2"
          and s["next_switch_at"] == iso(b_end) and s["next_switch_version"] == "v1",
          json.dumps(s, ensure_ascii=False))
    wait_until(b_end)

    # ---------- G：重启恢复 ----------
    banner("G 重启 registry：按已保存预约与当前时间重新选版")
    b3 = datetime.now(UTC).replace(microsecond=0)
    g_start, g_end = b3 + timedelta(seconds=3), b3 + timedelta(seconds=12)
    c, g = reserve("v2", g_start, g_end, "重启验证")
    check("重启前登记预约成功", c == 201)
    root = Path(__file__).resolve().parents[1]
    proc, log = restart_registry(root)
    try:
        listed = call("GET", f"{REGISTRY}/reservations")[1]
        check("重启后预约从磁盘恢复（数量含本次全部登记）",
              any(x["reservation_id"] == g["reservation_id"] for x in listed))
        wait_until(g_start)
        s = schedule()
        check("重启后在窗口内按已保存预约选到 v2",
              s["effective_version"] == "v2"
              and s["active_reservation_id"] == g["reservation_id"], json.dumps(s, ensure_ascii=False))
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        log.close()
    wait_until(g_end)

    # ---------- F：保存失败沿用上次安排 ----------
    banner("F 保存失败：带注入开关重启 registry，登记/取消均 503 且安排不变")
    proc2, log2 = restart_registry(
        root, {"RESERVATION_SIMULATE_SAVE_FAILURE": "1"}, log_name="registry-fail.log"
    )
    try:
        b4 = datetime.now(UTC).replace(microsecond=0)
        c, body = reserve("v2", b4 + timedelta(seconds=2), b4 + timedelta(seconds=8), "应失败")
        check("保存失败时登记返回 503", c == 503 and "沿用上次安排" in body.get("detail", ""), str(body))
        existing = call("GET", f"{REGISTRY}/reservations")[1]
        g_ids = {x["reservation_id"] for x in existing}
        check("失败登记未写入：仍是上次保存的安排", g["reservation_id"] in g_ids
              and all(x.get("reason") != "应失败" for x in existing))
        # 对一条已保存预约做取消，也应 503 且不被取消
        target = next(x["reservation_id"] for x in existing if not x["cancelled"])
        c, body = call("POST", f"{REGISTRY}/reservations/{target}/cancel", {})
        check("保存失败时取消返回 503", c == 503, str(body))
        after = {x["reservation_id"]: x["cancelled"]
                 for x in call("GET", f"{REGISTRY}/reservations")[1]}
        check("取消未生效：目标预约仍未取消", after.get(target) is False)
    finally:
        proc2.terminate()
        proc2.wait(timeout=10)
        log2.close()

    # 恢复正常 registry 收尾（其余服务全程未动）
    restart_registry(root, log_name="registry-restore.log")

    banner(f"实测结果：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
