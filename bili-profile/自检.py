# -*- coding: utf-8 -*-
"""部署自检：一眼看清「仓库里记的」和「机器上跑的」对不对得上。

    python bili-profile/自检.py            # 只体检
    python bili-profile/自检.py --fix      # 顺手把 mcp_server.py 三份副本铺成补丁版

为什么需要它（2026-12-01 审计）：
    以前只有 `ensure_mcp_patched()` / `ensure_duty_profile()` 这类**分散的**自愈函数，
    各自在起轮时才跑，而且都是「发现不对就默默改」。问题是：**没人能一次性问出
    「现在这台机器到底处于什么状态」**。审计当场就发现了三种不一致：
      · 仓库的 index_js 补丁根本没装（报告的「只剩第一轮」bug 活着）；
      · mcp_server.patch + SHA256.txt 描述的是旧版 patched.py（照仓库重建 ≠ 现在跑的）；
      · 值班 profile 少了 settings 指针（值班轮在读主会话的模型路由）。
    这三样都不会报错，只会「安静地不对」。

判定口径：
    OK    —— 对得上
    FAIL  —— 会对行为产生影响，必须修
    WARN  —— 不影响跑，但说明有版本差异（例如上游换了基线）
"""
import hashlib
import json
import pathlib
import sys

HOME = pathlib.Path.home()
REPO = pathlib.Path(__file__).resolve().parent.parent
DUTY = pathlib.Path(__import__("os").environ.get("BILI_DUTY_HOME") or (HOME / ".dsh" / "bili-duty"))
PKG = HOME / ".dsh" / "profiles" / "web" / "node_modules" / "dsh-bili-scroll"
PROFILE = HOME / ".dsh" / "profiles" / "bili-duty" / "cordis.patch.yml"
OVERLAY = DUTY / "headless-overlay.yml"
SETTINGS = DUTY / "duty-settings.yaml"
CONFIG = DUTY / "config.json"

PATCHED_PY = REPO / "patches" / "mcp_server" / "patched.py"
BASE_PY = REPO / "patches" / "mcp_server" / "base-2.3.1.py"
SHA_PY = REPO / "patches" / "mcp_server" / "SHA256.txt"
PATCHED_JS = REPO / "patches" / "index_js" / "patched.js"
BASE_JS = REPO / "patches" / "index_js" / "base-2.3.1.js"
SHA_JS = REPO / "patches" / "index_js" / "SHA256.txt"

# 必须下发的工具（少一个，值班轮那一环就是瞎的）
NEED_TOOLS = ("bili_send_message", "bili_received_at_and_likes", "bili_reply",
              "duty_report_append", "duty_seen_append")

rows = []      # (级别, 项目, 说明, 修法)


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def add(level, item, detail, fix=""):
    rows.append((level, item, detail, fix))


def read_sha_manifest(p: pathlib.Path) -> dict:
    """解析 SHA256.txt（`base <hex>` / `patched <hex>` 两行，允许 # 注释）。"""
    out = {}
    if not p.exists():
        return out
    for ln in p.read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if len(parts) >= 2 and len(parts[1]) == 64:
            out[parts[0]] = parts[1].lower()
    return out


# ── 1. 仓库内：补丁集自己一致吗 ─────────────────────────────────────────
print("① 补丁集自洽")

if not PATCHED_PY.exists():
    add("FAIL", "patches/mcp_server/patched.py", "不存在", "仓库不完整")
else:
    real = sha(PATCHED_PY)
    man = read_sha_manifest(SHA_PY)
    if not man:
        add("FAIL", "mcp_server/SHA256.txt", "缺失或解析不出指纹", "跑 bili-profile/_dev/_刷新补丁指纹.py")
    elif man.get("patched") != real:
        add("FAIL", "mcp_server/SHA256.txt 与 patched.py",
            f"记录 {man.get('patched','')[:16]}… / 实际 {real[:16]}…（.patch 也一起过期）",
            "跑 bili-profile/_dev/_刷新补丁指纹.py")
    else:
        add("OK", "mcp_server 补丁集", f"patched.py = {real[:16]}… 与 SHA256.txt 一致")

if BASE_PY.exists() and read_sha_manifest(SHA_PY).get("base") not in (None, sha(BASE_PY)):
    add("WARN", "mcp_server/base-2.3.1.py", "与 SHA256.txt 记的 base 不一致（上游可能换版了）",
        "用 patches/生成补丁集.py 重新生成")

man_js = read_sha_manifest(SHA_JS)
if PATCHED_JS.exists():
    real_js = sha(PATCHED_JS)
    if man_js.get("patched") != real_js:
        add("FAIL", "index_js/SHA256.txt 与 patched.js",
            f"记录 {str(man_js.get('patched'))[:16]}… / 实际 {real_js[:16]}…",
            "重算 index_js/SHA256.txt")
    else:
        add("OK", "index_js 补丁集", f"patched.js = {real_js[:16]}… 与 SHA256.txt 一致")

# ── 2. 活动副本：机器上跑的是不是补丁版 ────────────────────────────────
print("② mcp_server.py 活动副本")

want_py = sha(PATCHED_PY) if PATCHED_PY.exists() else ""
copies = [
    ("家目录（overlay 直接跑这份）", DUTY / "mcp_server.py"),
    ("插件包根", PKG / "mcp_server.py"),
    ("插件包 vendor", PKG / "vendor" / "bilibili-mcp" / "mcp_server.py"),
]
bad_copies = []
for label, p in copies:
    if not p.exists():
        add("WARN", label, "不存在（插件没装？）", "dsh plugin add dsh-bili-scroll")
        continue
    got = sha(p)
    if got == want_py:
        add("OK", label, f"{got[:16]}… = 补丁版")
    else:
        base_py = sha(BASE_PY) if BASE_PY.exists() else ""
        kind = "上游原版！所有闸门都没了" if got == base_py else "旧版补丁"
        add("FAIL", label, f"{got[:16]}… ≠ 补丁版（{kind}）", "python 自检.py --fix")
        bad_copies.append(p)

# ── 3. index.js：报告的「不被砍」修好了吗 ──────────────────────────────
print("③ index.js（报告截断修复）")

installed_js = PKG / "index.js"
if not installed_js.exists():
    add("WARN", "插件包 index.js", "不存在", "dsh plugin add dsh-bili-scroll")
elif not PATCHED_JS.exists():
    add("FAIL", "patches/index_js/patched.js", "不存在", "仓库不完整")
else:
    got = sha(installed_js)
    base_js = sha(BASE_JS) if BASE_JS.exists() else ""
    if got == sha(PATCHED_JS):
        add("OK", "插件包 index.js", "= 补丁版（报告不会被砍）")
    elif got == base_js:
        add("FAIL", "插件包 index.js",
            "是**上游原版** ⇒ 每天的报告只会留下第一轮（`writeRoundNotesToReport` 截断），"
            "旧投递记录也会被静默删掉",
            "铺 patches/index_js/patched.js 过去后**重启 DSH 宿主**（index.js 只在启动时加载）")
    else:
        add("WARN", "插件包 index.js", f"{got[:16]}… 既不是原版也不是补丁版（上游升级过？）",
            "重新生成 index_js 补丁集再铺")

# ── 4. 值班 profile ────────────────────────────────────────────────────
print("④ 值班 profile")

if not PROFILE.exists():
    add("FAIL", "profiles/bili-duty/cordis.patch.yml", "不存在", "从 patches/cordis.patch.yml 铺一份")
else:
    pt = PROFILE.read_text(encoding="utf-8")
    if "workflow-worker-thread" in pt:
        add("OK", "workflow-worker-thread: disabled", "在")
    else:
        add("FAIL", "workflow-worker-thread: disabled", "缺 ⇒ 每轮在插件树加载阶段就挂，报告/私信全没有",
            "下一次 spawn_round() 会自动补；急的话手动加")
    if "duty-settings.yaml" in pt or "config.path" in pt:
        if SETTINGS.exists():
            add("OK", "settings → duty-settings.yaml", "指针在，文件也在")
        else:
            add("FAIL", "settings 指针", f"指针在但文件不存在（{SETTINGS}）", "补一份 duty-settings.yaml")
    else:
        add("FAIL", "settings → duty-settings.yaml",
            "缺 ⇒ 值班轮读主会话 settings，模型可能没有视觉 ⇒ 画面分析静默跳过",
            "下一次 spawn_round() 会自动补")

# ── 5. overlay 与配置 ──────────────────────────────────────────────────
print("⑤ overlay / 配置")

if not OVERLAY.exists():
    add("FAIL", "headless-overlay.yml", "不存在", "插件会自己生成，或从 patches/ 铺一份")
else:
    ot = OVERLAY.read_text(encoding="utf-8")
    miss = [t for t in NEED_TOOLS if t not in ot]
    if miss:
        add("FAIL", "overlay 工具白名单", "少了 " + "、".join(miss) + " ⇒ 值班轮手里根本没有这些工具",
            "ensure_overlay_tools() 会自动补，或 /mute 之类改一次 config 触发")
    else:
        add("OK", "overlay 工具白名单", "该有的都在")
    # ⭐ 2026-12-16：插件会用它自带的 96 行版本覆盖 profile，把
    #    `workflow-worker-thread: disabled` 一起抹掉 ⇒ 之后每一轮都挂在
    #    `plugin tree failed to load: … pending (waiting for service: subagents)`。
    #    overlay 是最后叠加的一层、插件不重写它 ⇒ 这条必须在 overlay 里也有一份。
    if "workflow-worker-thread" in ot:
        add("OK", "overlay 关掉 workflow-worker-thread", "在")
    else:
        add("FAIL", "overlay 关掉 workflow-worker-thread",
            "缺 ⇒ 插件一重写 profile，之后每一轮都会挂在 plugin tree failed to load",
            "ensure_overlay_tools() 会自动补，或手动加 - id: workflow-worker-thread / disabled: true")

try:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    uid = int(cfg.get("dmUid") or 0)
    if uid > 0:
        add("OK", "config.json:dmUid", str(uid))
    else:
        add("FAIL", "config.json:dmUid", "没填 ⇒ 私信会被出站闸拒发（收件人只能来自配置）",
            "在「刷B站」设置页填收件人 UID")
except Exception as e:
    add("FAIL", "config.json", f"读不出来：{e}", "检查文件是否为合法 JSON")

# ── 6. 投递台账（BV 主键）─────────────────────────────────────────────
print("⑥ 投递台账")
# 台账是 `评分.mjs` 判归属的唯一依据。脏了不会报错，只会把 `3=10` 记到别的视频上。
LEDGER = DUTY / "delivered.jsonl"
if not LEDGER.exists():
    add("WARN", "delivered.jsonl", "还不存在（装这批改动之后还没发过私信）", "发一次私信就会自己建")
else:
    # ⚠️ 变量名别叫 `rows` —— 上面那个是全局的「体检结果」列表，
    #    撞名会把 JSON 对象塞进去，汇总时 unpack 直接炸（2026-12-16 踩过）。
    bad_lines, ledger_rows = 0, []
    for ln in LEDGER.read_text(encoding="utf-8", errors="replace").splitlines():
        s = ln.strip()
        if not s:
            continue
        try:
            ledger_rows.append(json.loads(s))
        except Exception:
            bad_lines += 1
    bvs = [str(r.get("bv")) for r in ledger_rows]
    dup = len(bvs) - len(set(bvs))
    if bad_lines:
        add("FAIL", "delivered.jsonl", f"{bad_lines} 行解析不了", "修掉坏行（其余行仍可用）")
    elif dup:
        add("FAIL", "delivered.jsonl", f"{dup} 个 BV 重复入账（BV 应是主键）", "去重后再用；否则归属会打架")
    else:
        add("OK", "delivered.jsonl", f"{len(ledger_rows)} 条，BV 无重复")

# ── 汇总 ───────────────────────────────────────────────────────────────
ICON = {"OK": "  ok ", "WARN": " warn", "FAIL": " FAIL"}
print()
for level in ("FAIL", "WARN", "OK"):
    for lv, item, detail, fix in rows:
        if lv != level:
            continue
        print(f"[{ICON[lv]}] {item}\n         {detail}")
        if fix and lv != "OK":
            print(f"         → {fix}")

n_fail = sum(1 for r in rows if r[0] == "FAIL")
n_warn = sum(1 for r in rows if r[0] == "WARN")
n_ok = sum(1 for r in rows if r[0] == "OK")
print(f"\n共 {len(rows)} 项：ok {n_ok} / warn {n_warn} / FAIL {n_fail}")

if "--fix" in sys.argv:
    if not bad_copies:
        print("\n--fix：mcp_server.py 副本本来就是对的，什么都没改")
    else:
        import shutil
        for p in bad_copies:
            shutil.copy2(PATCHED_PY, p)
            print(f"--fix：已铺 {p}")
        print("--fix 完成（只处理 mcp_server.py 副本；index.js 要重启宿主，profile/overlay 由自愈函数管）")
    sys.exit(0 if n_fail == 0 else 1)

sys.exit(1 if n_fail else 0)
