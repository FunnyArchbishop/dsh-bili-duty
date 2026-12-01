"""出站闸自测：收件人 / 评论作者 / 元数据不可用 —— 三条都要求「零出站」。

被测对象是 `patches/mcp_server/patched.py` 里的 `bili_send_message` / `bili_reply` /
`_delivery_check` / `_verify_owner_comment`。

⚠️ 2026-12-01 审计挖出来的三个洞（都在这份测试里钉死）：
  ① `bili_send_message` 直接信模型传的 `receiver_uid` ⇒ 可能把主人的口味私信发给陌生人；
  ② `bili_reply` 只做 bvid 去重，不看作者、也不拦 `rpid=0`（发新顶层评论）——
     而实测 AT 列表 16 条里 **15 条是别人**（其中一个的昵称跟本号只差一个字，
     极容易被误认成本人）；
  ③ `_delivery_check` 的兜底是**不对称** fail-open：`checked >= 4 且全不匹配 ⇒ 全放行`，
     于是 3 条查不到会拦、4 条查不到全过 —— 而 `AUTO_SEND_MSGS=4`、每条 2~3 个视频，
     正好落在「能过」那一侧。

全程离线：网络全部打桩，不碰真实账号、不发真私信。
"""
import asyncio
import importlib.util
import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
SRC = HERE.parent / "patches" / "mcp_server" / "patched.py"
assert SRC.exists(), f"找不到 {SRC}"

OWNER = 10000001           # 假 UID：真值只在 config.json 里，不进仓库
OTHER = 20000002           # 假 UID：代表「另一个人」，AT 里 15/16 条都是他这类

tmp = pathlib.Path(tempfile.mkdtemp(prefix="bili-outbound-"))
(tmp / "out").mkdir()
os.environ["BILI_DUTY_HOME"] = str(tmp)
os.environ["BILI_STYLE_OFF"] = "1"          # 语感闸门另有专门测试

spec = importlib.util.spec_from_file_location("mcp_outbound", SRC)
m = importlib.util.module_from_spec(spec)
sys.modules["mcp_outbound"] = m
spec.loader.exec_module(m)

ok = fail = 0


def eq(name, got, want):
    global ok, fail
    good = got == want
    ok, fail = (ok + 1, fail) if good else (ok, fail + 1)
    print(("✓ " if good else "✗ ") + name + ("" if good else f"\n    got {got!r}\n    want {want!r}"))


def truthy(name, got):
    eq(name, bool(got), True)


# ── 可编程的假网络 ───────────────────────────────────────────────────────
CALLS = {"send_msg": [], "send_comment": [], "get_at": 0, "fetch": []}
AT = {"items": []}          # 用 dict 包一层，方便在函数里改
METAS = {}                  # bvid -> meta dict | Exception


def reset():
    CALLS["send_msg"].clear()
    CALLS["send_comment"].clear()
    CALLS["fetch"].clear()
    CALLS["get_at"] = 0
    AT["items"] = []
    AT["boom"] = False
    METAS.clear()
    # 发成功会写去重账，不清掉的话下一条用例会被「以前推过」挡住（那是正确行为，只是用例要独立）
    (tmp / "sent-bvids.txt").unlink(missing_ok=True)
    (tmp / "replied-comments.txt").unlink(missing_ok=True)
    (tmp / "delivered.jsonl").unlink(missing_ok=True)


async def fake_get_at(credential=None, **kw):
    CALLS["get_at"] += 1
    if AT.get("boom"):
        raise RuntimeError("网络抽风")
    return {"cursor": {}, "items": AT["items"]}


async def fake_send_msg(**kw):
    CALLS["send_msg"].append(kw)
    return {"code": 0, "msg_key": "mk-test"}


async def fake_send_comment(**kw):
    CALLS["send_comment"].append(kw)
    return {"rpid": 998877, "rpid_str": "998877"}


async def fake_fetch_meta(bvid):
    CALLS["fetch"].append(bvid)
    v = METAS.get(bvid)
    if isinstance(v, Exception):
        raise v
    if v is None:
        raise RuntimeError(f"{bvid} 查不到")
    return v


async def no_style(*a, **k):
    return ""


class FakeVideo:
    def __init__(self, **kw):
        pass

    async def get_info(self):
        return {"aid": 114514}


m.session.get_at = fake_get_at
m.session.send_msg = fake_send_msg
m.comment.send_comment = fake_send_comment
m._fetch_meta = fake_fetch_meta
m.get_cred = lambda: "FAKE-CRED"
m._style_reason = no_style
m._record_replied = lambda bvid: None
m._ledger_append = lambda *a, **k: None
m.video.Video = FakeVideo


def write_config(d):
    (tmp / "config.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def meta(title):
    return {"title": title, "duration": 60.0, "view": 100000, "up": "某人", "pages": 1}


def dm_text(n=1, bad_titles=False):
    """构造一条合格的私信正文（每条形如 `[1] 标题` + 链接行）。"""
    lines = []
    for i in range(1, n + 1):
        bv = "BV1" + ("a" * 9) if i == 1 else f"BV1{'abcdefghij'[i-2]}{'b' * 8}"
        lines.append(f"[{i}] 标题{i}")
        lines.append(f"https://www.bilibili.com/video/{bv} · 理由{i}")
    return "\n".join(lines)


def bvs_of(n):
    return [("BV1" + "a" * 9) if i == 1 else f"BV1{'abcdefghij'[i-2]}{'b' * 8}" for i in range(1, n + 1)]


def call_dm(text, uid):
    return json.loads(asyncio.run(m.bili_send_message(receiver_uid=uid, text=text)))


def call_reply(bvid, text, rpid, root=0):
    return json.loads(asyncio.run(m.bili_reply(bvid=bvid, text=text, rpid=rpid, root=root)))


# ══════════════════════════════════════════════════════════════════════════
print("=== 1. 私信收件人只能来自配置 ===")
write_config({"dmUid": OWNER, "excludeWords": []})
eq("_owner_uid 读到 dmUid", m._owner_uid(), OWNER)

for bv in bvs_of(1):
    METAS[bv] = meta("标题1")
reset()
r = call_dm(dm_text(1), OTHER)
eq("发给别人 ⇒ 拒发", r.get("success"), False)
eq("发给别人 ⇒ 零出站", len(CALLS["send_msg"]), 0)
truthy("理由里点出了正确 uid", str(OWNER) in r.get("error", ""))

reset()
r = call_dm(dm_text(1), 0)
eq("uid=0 ⇒ 拒发", r.get("success"), False)
eq("uid=0 ⇒ 零出站", len(CALLS["send_msg"]), 0)

write_config({"excludeWords": []})
reset()
r = call_dm(dm_text(1), OWNER)
eq("配置里没有 dmUid ⇒ 拒发", r.get("success"), False)
eq("配置里没有 dmUid ⇒ 零出站", len(CALLS["send_msg"]), 0)

write_config({"dmUid": OWNER, "dmOwnerUid": OWNER, "excludeWords": []})
reset()
for bv in bvs_of(1):
    METAS[bv] = meta("标题1")
r = call_dm(dm_text(1), OWNER)
eq("发给本人 ⇒ 发出去了", r.get("success"), True)
eq("只发了一条", len(CALLS["send_msg"]), 1)
eq("收件人是配置里的 uid（不是模型传的）", CALLS["send_msg"][0].get("receiver_id"), OWNER)

print("\n=== 2. 元数据查不到 ⇒ 一律拦（不再有 3 条拦、4 条过的洞）===")
for n in (1, 2, 3, 4, 5):
    write_config({"dmUid": OWNER, "excludeWords": []})
    reset()
    for bv in bvs_of(n):
        METAS[bv] = RuntimeError("接口抽风")
    r = call_dm(dm_text(n), OWNER)
    eq(f"{n} 条全查不到 ⇒ 拒发", r.get("success"), False)
    eq(f"{n} 条全查不到 ⇒ 零出站", len(CALLS["send_msg"]), 0)

reset()
for bv in bvs_of(4):
    METAS[bv] = RuntimeError("接口抽风")
r = call_dm(dm_text(4), OWNER)
truthy("理由说清「没核过，稍后重试」", "没核过" in (r.get("error") or "") or "查不到" in (r.get("error") or ""))

reset()
for bv in bvs_of(3):
    METAS[bv] = meta("标题" + bv[-1])
r = call_dm(dm_text(3), OWNER)
eq("元数据都在 ⇒ 放行", r.get("success"), True)

print("\n=== 3. 体检自己崩了 ⇒ 也拦（以前是 `bad = []` 直接放行）===")


async def boom_check(text):
    raise RuntimeError("体检炸了")


real_check = m._delivery_check
m._delivery_check = boom_check
write_config({"dmUid": OWNER, "excludeWords": []})
reset()
for bv in bvs_of(1):
    METAS[bv] = meta("标题1")
r = call_dm(dm_text(1), OWNER)
eq("体检抛异常 ⇒ 拒发", r.get("success"), False)
eq("体检抛异常 ⇒ 零出站", len(CALLS["send_msg"]), 0)
m._delivery_check = real_check

# ══════════════════════════════════════════════════════════════════════════
print("\n=== 4. 评论只允许回复「他本人 @ 我的那条」 ===")
BV_OK = "BV1iLxw6cEPV"
OWNER_RPID = 324369225552
OTHER_RPID = 323565634352


def at_item(mid, source_id, bvid, target_id=0):
    return {
        "id": 1,
        "user": {"mid": mid, "nickname": "x"},
        "item": {
            "source_id": source_id, "root_id": 0, "target_id": target_id,
            "uri": f"https://www.bilibili.com/video/{bvid}",
        },
    }


write_config({"dmUid": OWNER, "excludeWords": []})

reset()
r = call_reply(BV_OK, "写得真好", 0)
eq("rpid=0（发新顶层评论）⇒ 拒", r.get("success"), False)
eq("rpid=0 ⇒ 零出站", len(CALLS["send_comment"]), 0)

reset()
at_items = [at_item(OWNER, OWNER_RPID, BV_OK)]
AT["items"] = at_items
r = call_reply(BV_OK, "写得真好", OTHER_RPID)
eq("rpid 不在通知里 ⇒ 拒", r.get("success"), False)
eq("rpid 不在通知里 ⇒ 零出站", len(CALLS["send_comment"]), 0)

reset()
AT["items"] = [at_item(OTHER, OTHER_RPID, BV_OK)]
r = call_reply(BV_OK, "写得真好", OTHER_RPID)
eq("评论是另一个人发的 ⇒ 拒", r.get("success"), False)
eq("别人发的 ⇒ 零出站", len(CALLS["send_comment"]), 0)
truthy("理由说的是「找不到他本人那条」", "找不到" in (r.get("error") or ""))

reset()
AT["items"] = [at_item(OWNER, OWNER_RPID, "BV1other777")]
r = call_reply(BV_OK, "写得真好", OWNER_RPID)
eq("本人发的但 BV 对不上 ⇒ 拒", r.get("success"), False)
eq("BV 对不上 ⇒ 零出站", len(CALLS["send_comment"]), 0)

reset()
AT["items"] = [at_item(OWNER, OWNER_RPID, BV_OK)]
r = call_reply(BV_OK, "写得真好", OWNER_RPID)
eq("本人 + 对得上 ⇒ 允许回复", r.get("success"), True)
eq("确实发出一条", len(CALLS["send_comment"]), 1)
eq("root 取 rpid（回复一级评论）", CALLS["send_comment"][0].get("root"), OWNER_RPID)
eq("parent 就是 rpid", CALLS["send_comment"][0].get("parent"), OWNER_RPID)

reset()
AT["items"] = [at_item(OWNER, 100, BV_OK, target_id=200)]
r = call_reply(BV_OK, "写得真好", 200, root=100)
eq("楼中楼：rpid=target_id + root=source_id ⇒ 允许", r.get("success"), True)
eq("root 用传入的根评论", CALLS["send_comment"][0].get("root"), 100)

print("\n=== 5. 查不到通知 ⇒ 拒（可重试，不是放行）===")
reset()
AT["boom"] = True
r = call_reply(BV_OK, "写得真好", OWNER_RPID)
eq("网络失败 ⇒ 拒发", r.get("success"), False)
eq("网络失败 ⇒ 零出站", len(CALLS["send_comment"]), 0)
truthy("理由说明是网络问题、下轮会重试", "重试" in (r.get("error") or ""))
AT["boom"] = False

print("\n=== 6. 本人 uid 缺失时也要拒 ===")
write_config({"excludeWords": []})
reset()
AT["items"] = [at_item(OWNER, OWNER_RPID, BV_OK)]
r = call_reply(BV_OK, "写得真好", OWNER_RPID)
eq("没有 dmUid ⇒ 拒（认不出主人）", r.get("success"), False)
eq("没有 dmUid ⇒ 零出站", len(CALLS["send_comment"]), 0)

print("\n=== 7. 投递台账：BV 就是主键 ===")
# 使用者 2026-12-01 定调「ID 就用视频号」—— 台账一条视频一行，BV 是主键，
# 顺带记着它出现在哪一封私信的第几号，`评分.mjs` 靠这个把 `3=10` 对到正确的视频上。


def ledger():
    p = tmp / "delivered.jsonl"
    if not p.exists():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


write_config({"dmUid": OWNER, "excludeWords": []})
reset()
for bv in bvs_of(2):
    METAS[bv] = meta("标题" + bv[-1])
r = call_dm(dm_text(2), OWNER)
eq("两封里的第一条：发出去了", r.get("success"), True)
rows = ledger()
eq("台账写了 2 行（一条视频一行）", len(rows), 2)
eq("主键就是 BV", sorted(x["bv"] for x in rows), sorted(bvs_of(2)))
eq("编号照原样记下来", [x["n"] for x in rows], [1, 2])
eq("同一个 seq（同一封私信归成一批）", len({x["seq"] for x in rows}), 1)
truthy("带标题", all(x["title"].startswith("标题") for x in rows))
truthy("带时间戳（UTC ISO）", all(str(x["at"]).endswith("Z") for x in rows))

reset()
for bv in bvs_of(2):
    METAS[bv] = meta("标题" + bv[-1])
call_dm(dm_text(2), OWNER)          # 同一批再发一次：去重闸会拦，但不该写重复账
reset_before = len(ledger())
r = call_dm(dm_text(2), OWNER)
eq("同一批重发被去重闸拦住", r.get("success"), False)
eq("台账没有新增（BV 是主键，不重复入账）", len(ledger()), reset_before)

print("\n=== 8. 第二封私信 ⇒ seq 递增 ===")
reset()
METAS[bvs_of(1)[0]] = meta("标题a")
call_dm(dm_text(1), OWNER)
seq1 = {x["seq"] for x in ledger()}
# 换一批新 BV（改第 1 条的 BV，避开去重闸）
bv_old = "BV1" + "a" * 9
bv_new = "BV1zzzzzzzzz"
METAS[bv_new] = meta("标题z")
r = call_dm(f"[1] 标题z\nhttps://www.bilibili.com/video/{bv_new} · 理由", OWNER)
eq("第二条也发出去了", r.get("success"), True)
seq_all = [x["seq"] for x in ledger()]
eq("台账共 2 行", len(seq_all), 2)
eq("第二封的 seq 比第一封大", max(seq_all) > min(seq_all), True)
eq("同一天 seq 从 1 开始", min(seq_all), 1)

print("\n=== 9. 元数据按 BV 缓存（省钱）===")
(tmp / "meta-cache.json").unlink(missing_ok=True)
m._META_MEM.clear()
eq("没缓存时读不到", m._meta_cache_get("BV1cached001"), None)
m._meta_cache_put("BV1cached001", meta("缓存标题"))
eq("写进去就能读到", m._meta_cache_get("BV1cached001")["title"], "缓存标题")
eq("进程内也有一份", m._META_MEM.get("BV1cached001", {}).get("title"), "缓存标题")

m._META_MEM.clear()
eq("清掉内存后走磁盘", m._meta_cache_get("BV1cached001")["title"], "缓存标题")

# 过期的条目不该再被用
cache = json.loads((tmp / "meta-cache.json").read_text(encoding="utf-8"))
cache["BV1cached001"]["at"] = 1.0            # 很久以前
(tmp / "meta-cache.json").write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
m._META_MEM.clear()
eq("超过 6 小时就不用缓存", m._meta_cache_get("BV1cached001"), None)

(tmp / "meta-cache.json").unlink(missing_ok=True)
m._META_MEM.clear()

print("\n=== 10. 贵调用前先挡「已经推过的」 ===")
reset()
BV_SEEN = "BV1seenold01"
(tmp / "sent-bvids.txt").write_text(BV_SEEN + "\n", encoding="utf-8")
eq("新视频 ⇒ 放行", m._spend_guard("BV1brandnew1", "bili_subtitle"), "")
guard = m._spend_guard(BV_SEEN, "bili_subtitle")
truthy("推过的 ⇒ 挡下来", guard)
g = json.loads(guard)
eq("说的是跳过而不是报错", g.get("skipped"), True)
truthy("点出了是哪个工具", "bili_subtitle" in g.get("reason", ""))
eq("画面/封面也一样挡", json.loads(m._spend_guard(BV_SEEN, "bili_frames")).get("skipped"), True)

print(f"\n通过 {ok} · 失败 {fail}")
sys.exit(1 if fail else 0)
