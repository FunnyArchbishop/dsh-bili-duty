# -*- coding: utf-8 -*-
"""投递回执自测：`起过轮` ≠ `送到手`。

被测对象是 `bili-profile/私信控制台.py` 的 `maybe_auto_send` / `slot_receipts`。

⚠️ 2026-12-01 审计 P1-① 指出的毛病：
    `maybe_auto_send()` 以前在 `spawn_round()` 一返回就把 slot 记成已发 ——
    那只能证明**子进程起来了**。轮次因为 403 / 插件树加载失败 / 网络崩掉时，
    那天中午一封私信都没有，而且**不会有任何报错**；下一跳到 21:30 还当上午发过了。
    更糟的是 10 条分 4 封发，发到第 2 封断了也没人知道。

现在的口径：
    · 有满额回执        ⇒ 记成已送达
    · 有部分回执        ⇒ 补一轮（去重闸保证不重复），最多 AUTO_SEND_MAX_TRIES 轮
    · 一条回执都没有    ⇒ 重试；用尽次数就留痕放弃，不静默

全程离线：`spawn_round` 被打桩，不起任何真进程。
"""
import datetime
import importlib.util
import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
SRC = HERE / "私信控制台.py"
assert SRC.exists(), f"找不到 {SRC}"

tmp = pathlib.Path(tempfile.mkdtemp(prefix="bili-receipt-"))
(tmp / "out").mkdir()
os.environ["BILI_DUTY_HOME"] = str(tmp)

spec = importlib.util.spec_from_file_location("console_receipt", SRC)
m = importlib.util.module_from_spec(spec)
sys.modules["console_receipt"] = m
spec.loader.exec_module(m)

m.STATE = tmp / "console-state.json"
m.DELIVERED = tmp / "delivered.jsonl"
m.OVERLAY = tmp / "headless-overlay.yml"
m.OVERLAY.write_text("- id: x\n", encoding="utf-8")

BJ = m.BJ
ok = fail = 0


def eq(name, got, want):
    global ok, fail
    good = got == want
    ok, fail = (ok + 1, fail) if good else (ok, fail + 1)
    print(("✓ " if good else "✗ ") + name + ("" if good else f"\n    got {got!r}\n    want {want!r}"))


def truthy(name, got):
    eq(name, bool(got), True)


# ── 可编程的时钟与打桩 ──────────────────────────────────────────────────
CLOCK = {"now": datetime.datetime(2026, 12, 1, 11, 35, tzinfo=BJ)}
SPAWNED = []
BUSY = {"v": False}


def fake_now():
    return CLOCK["now"]


def fake_spawn(prompt):
    SPAWNED.append(prompt)
    return 90000 + len(SPAWNED)


def fake_busy():
    return BUSY["v"]


m.now_bj = fake_now
m.spawn_round = fake_spawn
m.duty_busy = fake_busy


def reset(now=(2026, 12, 1, 11, 35), busy=False):
    CLOCK["now"] = datetime.datetime(*now, tzinfo=BJ)
    SPAWNED.clear()
    BUSY["v"] = busy
    m.STATE.unlink(missing_ok=True)
    m.DELIVERED.unlink(missing_ok=True)


def write_receipts(n, at=(2026, 12, 1, 11, 33), start=1):
    """往台账写 n 条今天 11:30 那批的回执（BV 是主键，所以 BV 不能重复）。

    ⚠️ `date` 跟着 `at` 走 —— 台账里这两个字段本来就是同一瞬间写的。
    """
    rows = []
    for i in range(n):
        dt = datetime.datetime(*at, tzinfo=BJ)
        rows.append({
            "bv": f"BV1receipt{i:03d}".ljust(12, "x")[:12],
            "n": start + i,
            "seq": 1,
            "date": dt.strftime("%Y-%m-%d"),
            "at": dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "title": f"第 {start + i} 条",
        })
    with m.DELIVERED.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def state():
    if not m.STATE.exists():
        return {}
    return json.loads(m.STATE.read_text(encoding="utf-8"))


# ══════════════════════════════════════════════════════════════════════════
print("=== 1. 回执窗口：只认今天、只认 [slot, slot+宽限) ===")
reset()
write_receipts(2, at=(2026, 12, 1, 11, 33))
rows = m.read_delivered()
eq("读到 2 条", len(rows), 2)
eq("11:30 窗口命中 2 条", len(m.slot_receipts("11:30", rows)), 2)
eq("21:30 窗口不命中", len(m.slot_receipts("21:30", rows)), 0)

reset()
write_receipts(1, at=(2026, 12, 1, 10, 0))
eq("10:00 发的，不算 11:30 的", len(m.slot_receipts("11:30", m.read_delivered())), 0)

reset()
write_receipts(1, at=(2026, 12, 1, 13, 5))
eq("13:05 超过 90 分钟宽限，不算", len(m.slot_receipts("11:30", m.read_delivered())), 0)

reset()
write_receipts(1, at=(2026, 11, 30, 11, 33))          # 昨天的
eq("昨天的不算今天", len(m.slot_receipts("11:30", m.read_delivered())), 0)

print("\n=== 2. 一条回执都没有 ⇒ 必须重试（以前这里就静默放弃了）===")
reset()
note = m.maybe_auto_send(False)
truthy("到点会起一轮", len(SPAWNED) == 1)
truthy("话里说清是第几次", "第 1 次" in note)
eq("⛔ 没有回执就**不能**记成已送达", state().get("autoSent") or {}, {})
eq("记了一次尝试", state()["autoTries"]["2026-12-01"]["11:30"]["n"], 1)

print("\n=== 3. 起了轮但还没回执（轮次正在跑）⇒ 不叠、不重试 ===")
reset(busy=True)
eq("在跑 ⇒ 什么都不做", m.maybe_auto_send(False), "")
eq("没有起新轮", len(SPAWNED), 0)

print("\n=== 4. 失败后要等够 RETRY_MIN 才补 ===")
reset()
m.maybe_auto_send(False)                       # 第 1 次
eq("刚起过 ⇒ 冷却期内不再起", m.maybe_auto_send(False), "")
eq("确实只起了 1 轮", len(SPAWNED), 1)
# 时钟往后推 11 分钟
CLOCK["now"] = datetime.datetime(2026, 12, 1, 11, 46, tzinfo=BJ)
note = m.maybe_auto_send(False)
eq("过了冷却 ⇒ 补第 2 轮", len(SPAWNED), 2)
truthy("话里还是没回执", "第 2 次" in note)

print("\n=== 5. ⭐ 部分送达（发到第 2 封断了）⇒ 只补差额 ===")
reset()
write_receipts(3)                              # 计划 10 条，只到了 3 条
note = m.maybe_auto_send(False)
eq("补了一轮", len(SPAWNED), 1)
truthy("提示词里写了已送达 3 条", "已经送出去 3 条" in SPAWNED[0])
truthy("提示词里写了只补 7 条", "剩下的 7 条" in SPAWNED[0])
eq("⛔ 没满额就不算已送达", state().get("autoSent") or {}, {})

print("\n=== 6. 满额回执 ⇒ 确认送达，不再起轮 ===")
reset()
write_receipts(m.AUTO_SEND_PER)
note = m.maybe_auto_send(False)
eq("没有起轮", len(SPAWNED), 0)
truthy("话里说已确认送达", "已确认送达" in note)
eq("记成已送达", state()["autoSent"]["2026-12-01"], ["11:30"])
eq("同一时间点再扫也不动了", m.maybe_auto_send(False), "")

print("\n=== 7. 用尽次数 ⇒ 留痕放弃，不静默 ===")
reset()
for i in range(m.AUTO_SEND_MAX_TRIES):
    m.maybe_auto_send(False)
    CLOCK["now"] = CLOCK["now"] + datetime.timedelta(minutes=m.AUTO_SEND_RETRY_MIN + 1)
eq("正好起了 MAX_TRIES 轮", len(SPAWNED), m.AUTO_SEND_MAX_TRIES)
note = m.maybe_auto_send(False)
truthy("明确说放弃", "放弃" in note)
eq("不再起轮", len(SPAWNED), m.AUTO_SEND_MAX_TRIES)
eq("再扫一次保持安静", m.maybe_auto_send(False), "")
eq("⛔ 放弃也**不算**送达", state().get("autoSent") or {}, {})
log = (tmp / "console.log").read_text(encoding="utf-8") if (tmp / "console.log").exists() else ""
truthy("日志里留了痕", "都没有投递回执" in log)

# ⭐ 2026-12-16：放弃必须**发得出去**才算告警。以前是纯静默的，
#    结果 12-05~12-16 十几天一轮没跑成，没人发现。
alerts = state().get("alerts") or []
eq("排了一条告警", len(alerts), 1)
truthy("告警说清是一条都没送出去", "一条都没送出去" in (alerts[0].get("text") or ""))
truthy("告警带时间戳", bool(alerts[0].get("at")))

print("\n=== 8. 部分送达但用尽次数 ⇒ 记下实际条数再收尾 ===")
reset()
write_receipts(2)
for i in range(m.AUTO_SEND_MAX_TRIES):
    m.maybe_auto_send(False)
    CLOCK["now"] = CLOCK["now"] + datetime.timedelta(minutes=m.AUTO_SEND_RETRY_MIN + 1)
note = m.maybe_auto_send(False)
truthy("说清只送出 2 条", "2/10" in note or "只送出 2" in note)
eq("这时才记成已送达（不再补）", state()["autoSent"]["2026-12-01"], ["11:30"])
_pa = state().get("alerts") or []
truthy("部分送达也告警", any("只送出" in (a.get("text") or "") for a in _pa))

print("\n=== 9. 没到点 / 已过窗口 ⇒ 完全不动 ===")
reset(now=(2026, 12, 1, 9, 0))
eq("上午 9 点没到点", m.maybe_auto_send(False), "")
eq("没起轮", len(SPAWNED), 0)
reset(now=(2026, 12, 1, 13, 30))
eq("13:30 过了宽限", m.maybe_auto_send(False), "")
eq("没起轮", len(SPAWNED), 0)

print("\n=== 10. 预览模式不许起轮 ===")
reset()
note = m.maybe_auto_send(True)
eq("预览不起轮", len(SPAWNED), 0)
truthy("但要说清会挑几条", "会起一轮" in note)

print("\n=== 11. 台账坏行不该炸 ===")
reset()
m.DELIVERED.write_text("不是 JSON\n" + json.dumps({
    "bv": "BV1goodone00", "n": 1, "seq": 1, "date": "2026-12-01",
    "at": "2026-12-01T03:33:00Z", "title": "好在"}) + "\n", encoding="utf-8")
eq("坏行跳过，好行照读", len(m.read_delivered()), 1)
eq("好行照常命中窗口", len(m.slot_receipts("11:30", m.read_delivered())), 1)

print("\n=== 12. 常驻守护进程的 pid 判定（看门狗靠它）===")
# 2026-12-17：`--daemon` 常驻后台每 15 秒扫一次；它活着时计划任务和托盘都要让位。
# 这几个断言钉的就是「怎么算活着」——判错的后果是**没人扫**或者**两个一起扫**。
PIDFILE = m.CONSOLE_PID
PIDFILE.unlink(missing_ok=True)
eq("没有 pid 文件 ⇒ 不在跑", m.daemon_alive(), False)
eq("也读不到 pid", m.daemon_pid(), 0)

# 自己的 pid 不算「另一个守护进程」（否则自己一启动就把自己当成别人的）
PIDFILE.write_text(str(os.getpid()), encoding="utf-8")
eq("pid 是自己 ⇒ 不算在跑", m.daemon_alive(), False)

# 一个肯定不存在的 pid
PIDFILE.write_text("999999", encoding="utf-8")
eq("pid 已死 ⇒ 不在跑", m.daemon_alive(), False)

PIDFILE.write_text("不是数字", encoding="utf-8")
eq("坏内容 ⇒ 不在跑（不炸）", m.daemon_alive(), False)
eq("坏内容读成 0", m.daemon_pid(), 0)

PIDFILE.unlink(missing_ok=True)
eq("mark/unmark 自洽", (m.mark_daemon(), m.daemon_pid() == os.getpid(), m.unmark_daemon(),
                      PIDFILE.exists()), (None, True, None, False))

print(f"\n通过 {ok} · 失败 {fail}")
sys.exit(1 if fail else 0)
