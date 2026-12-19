#!/usr/bin/env python3
"""
Bilibili MCP Server
B站数据采集 MCP 服务，支持 OpenClaw / Claude Code / Cursor / Cline

功能：搜索视频、抓取评论、获取字幕、弹幕、回复评论
首次运行需扫码登录B站，凭证自动保存复用
"""

# ⭐ 这个文件是从上游 AGI_Ananas/bilibili-mcp（MIT，见同目录 LICENSE）vendor 进来的。
#    本插件在它上面只加了下面这几处 —— **将来重新 vendor 时，这几处要原样补回来**（漏一处就少一道闸 ✗）：
#      ① `_ALLOWED` + `tool()` 白名单替身：工具按名单注册，名单外的连名字都不出现（见下）
#      ② `load_credential` 读取容错 + encoding="utf-8" + isinstance(data, dict) 校验
#      ③ 登录成功后凭证**原子写**（先写 .tmp 再 os.replace）
#      ④ `bili_comments` 把抓取异常带进返回（风控 -412 不再伪装成"这条视频 0 条评论"）
#      ⑤ `bili_reply` 回执带上 `rpid` / `rpid_str` / `root` / `parent`（判重表与评论复核要用）
#      ⑥ `bili_cover` / `bili_frames`：封面和画面帧**作为图片**返回（上游没有；
#         图能不能进模型上下文由宿主判断）
import asyncio
import random
import json
import re
import base64
import os
import struct
import sys
import tempfile
from pathlib import Path
from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent

from bilibili_api import video, search, comment, Credential, dynamic, opus
from bilibili_api import hot, rank, user, session, favorite_list
from bilibili_api import homepage
from bilibili_api.video_uploader import (
    VideoUploader, VideoUploaderPage, VideoMeta, Lines,
)
from bilibili_api.utils.picture import Picture
from bilibili_api.login_v2 import QrCodeLogin, QrCodeLoginEvents

# 2.3.0 throttle: every read tool sleeps 0.6-1.6s before running
async def _throttle():
    try:
        await asyncio.sleep(random.uniform(0.6, 1.6))
    except Exception:
        pass

# ========== 初始化 ==========

CRED_FILE = Path(__file__).parent / "bili_credential.json"

mcp = FastMCP("bilibili-mcp")

# ⭐ 工具白名单（2026-10-17 审查里的 H3）：宿主通过 overlay 的 env 下发 BILI_MCP_TOOLS（逗号分隔）。
#    · 不给这个变量 ⇒ **全放**（手工跑、或老配置，行为一点不变 ✓）
#    · 给了 ⇒ 只注册名单里的；不在名单里的工具**连名字都不会出现在 list_tools 里**，
#      模型那边等于根本不存在 —— 这才是真的闸门（光靠提示词说"别用"不算）✓
_ALLOWED = {t.strip() for t in os.environ.get("BILI_MCP_TOOLS", "").split(",") if t.strip()}

# ⭐⭐ 2026-11-05：**召回工具不受白名单限制**。
#   起因：值班轮以前只能看到 bili_search / bili_recommend ⇒ 候选永远是"搜索那几百条 +
#   全时段播放量排序"⇒ 反复端上同一批历史头部，候选池很快枯竭（使用者实测：都不够看了）。
#   这几个都是**只读的榜单接口**，放行它们安全；而且白名单是插件侧 index.js 生成的，
#   要改它就得改插件 + 重启 DSH —— 在这里放行可以立刻生效 ✓
_ALWAYS = {"bili_rank", "bili_hot_videos", "bili_weekly_hot", "bili_video_zones"}
if _ALLOWED:
    _ALLOWED |= _ALWAYS


def tool():
    """@tool() 的替身：白名单里没有这个函数名，就原样返回、**不注册**。"""
    def deco(fn):
        if _ALLOWED and fn.__name__ not in _ALLOWED:
            return fn
        return mcp.tool()(fn)
    return deco


# ⭐⭐ 2026-10-23 安全加固（issue #39）：**白名单以前只挡"注册"，不挡"直接调用"** ——
#    agent 手里有 python/shell，可以自己写脚本 import 这个文件再调函数 ⇒ 闸门形同虚设。
#    ⇒ 每个"会往 B站 写东西"的函数入口都过一遍 _guard()；没开就直接返回、什么都不做 ✓
def _guard(name: str) -> str:
    """没开这个工具就返回一句提示；开着返回空串。"""
    if _ALLOWED and name not in _ALLOWED:
        print(f"[bili-mcp] 拒绝调用 {name}（不在 BILI_MCP_TOOLS 白名单里）", file=sys.stderr)
        return f"这个工具没开：{name}"
    return ""


# ⭐⭐ 语感闸门（治"鱼八股"）：**发评论之前，先在函数里拦一道**
#   背景：章程里写"要有具体细节、别客套"，模型照样写"这条我认""值得一看" ——
#         禁令没有范例有效、自觉没有拦截可靠 ⇒ 在执行层做最后一道检查（跟 _guard 同一思路）。
#   三道检查（便宜、纯本地 / 一次轻请求）：
#     ① 开头八股黑名单（正则）
#     ② 跟**自己以前发过的评论**太像（bigram 相似度）—— 治"每条一个味"
#     ③ 跟**这条视频现有热评**太像 —— 治"跟别的鱼撞车"
#   ⚠️ 撞了就**不发**，把原因和改法返回给模型，让它重写一句。
#   ⚠️ 关掉：`BILI_STYLE_OFF=1`。
_STYLE_OFF = os.environ.get("BILI_STYLE_OFF", "") in ("1", "true", "yes")
_STYLE_LEAD = re.compile(
    r"^\s*(?:"
    r"这条(?:我认|我记下了|值得)|我记下了|值得一看|确实值得|不得不说|"
    r"好家伙|这个(?:必须|真的要)|强烈推荐|感谢分享|学到了|受教了|"
    r"作为一个|总之|综上"
    r")"
)


def _bigrams(s: str) -> set:
    t = re.sub(r"[^\w\u4e00-\u9fff]", "", "".join(ch for ch in str(s or "") if not ch.isspace()))
    if len(t) < 2:
        return set(t)
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _sim(a: str, b: str) -> float:
    """bigram Jaccard —— 够用、够快、零依赖"""
    x, y = _bigrams(a), _bigrams(b)
    if not x or not y:
        return 0.0
    return len(x & y) / max(1, len(x | y))


def _ledger_path():
    try:
        return DUTY_HOME / "comments.md"
    except Exception:
        return Path(__file__).parent / "comments.md"


def _ledger_recent(n: int = 30):
    """最近 n 条"自己发过的评论"正文（台账一行：`- 日期 BVID rpid=… · 正文`）"""
    try:
        p = _ledger_path()
        if not p.exists():
            return []
        out = []
        for ln in p.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln.startswith("- "):
                continue
            body = ln.split("·", 1)[1].strip() if "·" in ln else ln[2:].strip()
            if body:
                out.append(body)
        return out[-n:]
    except Exception:
        return []


def _ledger_append(text: str, bvid: str, rpid=None):
    try:
        p = _ledger_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"- {_dt.datetime.now().strftime('%Y-%m-%d %H:%M')} {bvid} rpid={rpid or 0} · {' '.join(str(text).split())}\n")
    except Exception:
        pass


async def _style_reason(text: str, bvid: str, cred) -> str:
    """返回"为什么这句不能发"；空串 = 可以发"""
    if _STYLE_OFF:
        return ""
    body = " ".join(str(text or "").split())
    if not body:
        return "评论是空的。"
    m = _STYLE_LEAD.match(body)
    if m:
        return (f"开头「{m.group(0).strip()}」是鱼八股。直接说这条视频里的具体东西："
                "「这期讲了什么 + 一个只有看了才说得出的细节」，开头别用套话。")
    for old in _ledger_recent(30):
        s = _sim(body, old)
        if s >= 0.55:
            return (f"这句跟你以前发过的「{old[:18]}…」太像了（相似度 {s:.2f}）。"
                    "换开头、换关注点，别套同一个句式。")
    try:
        v = video.Video(bvid=bvid, credential=cred)
        aid = (await v.get_info())["aid"]
        resp = await comment.get_comments(
            oid=aid, type_=comment.CommentResourceType.VIDEO, page_index=1,
            order=comment.OrderType.LIKE, credential=cred,
        )
        for c in (resp.get("replies") or [])[:20]:
            other = " ".join(str((c.get("content") or {}).get("message", "")).split())
            if not other:
                continue
            s = _sim(body, other)
            if s >= 0.5:
                return (f"这条视频底下已经有一句很像的（相似度 {s:.2f}）：{other[:24]}… "
                        "撞车了 —— 换个角度写，或者这一轮不发。")
    except Exception:
        pass  # 读不到热评就不做这道检查（不能因为读不到就不让发）
    return ""


def load_credential() -> Credential:
    """从文件加载凭证"""
    if not CRED_FILE.exists():
        return None
    try:
        with open(CRED_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        # ⚠️ 文件写坏一次（上一次写被打断）会让**所有**工具一起 JSONDecodeError：
        #    这里退化成「没登录」，重新扫一次码就能恢复。（2026-10-16 审查修）
        print(f"[bili-mcp] 凭证读不了（{type(e).__name__}: {e}）：{CRED_FILE}", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        return None
    return Credential(
        sessdata=data.get("sessdata", ""),
        bili_jct=data.get("bili_jct", ""),
        buvid3=data.get("buvid3") or "",
        dedeuserid=data.get("dedeuserid", ""),
    )


# ========== 登录会话（进程级缓存） ==========

_login_session: QrCodeLogin | None = None


def get_cred() -> Credential:
    """获取凭证，未登录时引导用户调用 bili_login"""
    cred = load_credential()
    if not cred:
        raise Exception("未登录B站！请先调用 bili_login 工具获取登录二维码，让用户扫码登录。")
    return cred


# ========== Tool: 扫码登录（生成二维码） ==========

@tool()
async def bili_login() -> str:
    """
    生成B站登录二维码，返回二维码图片（base64）供用户扫码。
    用户扫码后，调用 bili_login_check 检查登录状态。

    Returns:
        包含二维码base64图片数据的JSON，前端可直接渲染为图片展示给用户
    """
    global _login_session

    # 如果已有凭证，直接返回
    cred = load_credential()
    if cred:
        return json.dumps({
            "status": "already_logged_in",
            "message": "已登录B站，无需重复登录",
        }, ensure_ascii=False)

    # 生成新的登录会话
    _login_session = QrCodeLogin()
    await _login_session.generate_qrcode()

    # 获取二维码图片的 base64（无损PNG）
    pic = _login_session.get_qrcode_picture()
    img_base64 = base64.b64encode(pic.content).decode("utf-8")

    # 保存二维码图片到项目根目录
    qr_file = Path(__file__).parent / "qrcode_login.png"
    with open(qr_file, "wb") as f:
        f.write(pic.content)

    # 获取终端文本版二维码（纯文本客户端备用）
    terminal_qr = _login_session.get_qrcode_terminal()

    # 获取原始扫码URL（用户也可以手动在B站App打开）
    qr_url = getattr(_login_session, "_QrCodeLogin__qr_link", "")

    return json.dumps({
        "status": "qrcode_ready",
        "message": "请用B站App扫描二维码登录（180秒内有效）",
        "qrcode_image": f"data:image/png;base64,{img_base64}",
        "qrcode_file": str(qr_file),
        "qrcode_terminal": terminal_qr,
        "qrcode_url": qr_url,
        "next_step": "用户扫码后，请调用 bili_login_check 检查登录状态",
    }, ensure_ascii=False)


# ========== Tool: 检查登录状态 ==========

@tool()
async def bili_login_check() -> str:
    """
    检查B站扫码登录状态。在用户扫码后调用此工具。
    如果返回 "scanning" 或 "confirming"，请等待几秒后再次调用。
    如果返回 "done"，登录成功，可以使用其他工具了。
    如果返回 "timeout"，需要重新调用 bili_login 生成新二维码。

    Returns:
        当前登录状态
    """
    global _login_session

    if not _login_session:
        # 没有登录会话，检查是否已登录
        cred = load_credential()
        if cred:
            return json.dumps({
                "status": "already_logged_in",
                "message": "已登录B站",
            }, ensure_ascii=False)
        return json.dumps({
            "status": "no_session",
            "message": "没有进行中的登录，请先调用 bili_login 生成二维码",
        }, ensure_ascii=False)

    state = await _login_session.check_state()

    if state == QrCodeLoginEvents.SCAN:
        return json.dumps({
            "status": "scanning",
            "message": "已扫码，等待用户在手机上确认...",
            "next_step": "请等待3秒后再次调用 bili_login_check",
        }, ensure_ascii=False)

    elif state == QrCodeLoginEvents.CONF:
        return json.dumps({
            "status": "confirming",
            "message": "用户已确认，正在处理...",
            "next_step": "请等待2秒后再次调用 bili_login_check",
        }, ensure_ascii=False)

    elif state == QrCodeLoginEvents.TIMEOUT:
        _login_session = None
        # 清理二维码文件
        qr_file = Path(__file__).parent / "qrcode_login.png"
        if qr_file.exists():
            qr_file.unlink()
        return json.dumps({
            "status": "timeout",
            "message": "二维码已过期，请重新调用 bili_login 生成新二维码",
        }, ensure_ascii=False)

    elif state == QrCodeLoginEvents.DONE:
        # 登录成功，保存凭证
        cred = _login_session.get_credential()
        # ⚠️ 原子写：原来直接 open(w) 先截断再 dump，写到一半被打断就毁掉旧凭证，
        #    此后所有工具都读不了。（2026-10-16 审查修）
        tmp_cred = CRED_FILE.with_name(CRED_FILE.name + ".tmp")
        with open(tmp_cred, "w", encoding="utf-8") as f:
            json.dump({
                "sessdata": cred.sessdata,
                "bili_jct": cred.bili_jct,
                "buvid3": cred.buvid3,
                "dedeuserid": cred.dedeuserid,
            }, f)
        os.replace(tmp_cred, CRED_FILE)
        _login_session = None
        # 清理二维码文件
        qr_file = Path(__file__).parent / "qrcode_login.png"
        if qr_file.exists():
            qr_file.unlink()
        return json.dumps({
            "status": "done",
            "message": "登录成功！凭证已保存，现在可以使用所有B站功能了",
        }, ensure_ascii=False)

    return json.dumps({
        "status": "unknown",
        "message": f"未知状态: {state}",
    }, ensure_ascii=False)


# ========== Tool: 登录状态查询 ==========

@tool()
async def bili_check_credential() -> str:
    """
    检查当前B站登录凭证是否有效

    Returns:
        登录状态信息
    """
    cred = load_credential()
    if not cred:
        return json.dumps({
            "logged_in": False,
            "message": "未登录，请调用 bili_login 进行扫码登录",
        }, ensure_ascii=False)

    # 尝试用凭证请求一下，验证是否过期
    try:
        my_info = await user.User(
            uid=int(cred.dedeuserid), credential=cred
        ).get_user_info()
        return json.dumps({
            "logged_in": True,
            "uid": cred.dedeuserid,
            "username": my_info.get("name", ""),
            "message": "凭证有效",
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({
            "logged_in": False,
            "message": f"凭证可能已过期: {str(e)}，请重新调用 bili_login 登录",
        }, ensure_ascii=False)


# ========== Tool 1: 搜索视频 ==========

@tool()
async def bili_search(keyword: str, num: int = 10, order: str = "totalrank", page: int = 1) -> str:
    """
    搜索B站视频

    Args:
        keyword: 搜索关键词，如"AI Agent"、"大模型教程"
        num: 返回视频数量，默认10，最大50
        order: 排序方式 totalrank=综合 click=播放量 pubdate=最新 dm=弹幕
        page: 第几页，从 1 开始（一页约 20 条；想多看一屏就翻页）

    ⚠️ 刷一轮的用法（2026-10-29 使用者反馈"刷来的都有点新、热度不高"之后改的）：
        · 排序一律用 order="click"（播放量从高到低）—— 热度高的排前面，别用 pubdate 追最新；
        · 每条都带 pubdate（unix 秒）和 play：**先看这两个数再决定细看谁**，
          别按返回顺序从头读；
        · 时间窗放宽到近 30 天：宁可要两三周前、播放量几万甚至几十万的，
          也别要昨天刚发、播放量三位数的（还没人验证过，评论区也帮不上判断）；
        · 超过 30 天的老视频，只有"同题材里断层第一"那种热度才值得挑。

    Returns:
        JSON格式的视频列表，包含标题、BV号、播放量、评论数、UP主等
    """
    await _throttle()
    order_map = {
        "totalrank": search.OrderVideo.TOTALRANK,
        "click": search.OrderVideo.CLICK,
        "pubdate": search.OrderVideo.PUBDATE,
        "dm": search.OrderVideo.DM,
    }
    order_enum = order_map.get(order, search.OrderVideo.TOTALRANK)

    result = await search.search_by_type(
        keyword=keyword,
        search_type=search.SearchObjectType.VIDEO,
        page=max(1, int(page or 1)),
        order_type=order_enum,
    )

    videos = []
    for item in result.get("result", [])[:num]:
        title = item.get("title", "").replace('<em class="keyword">', "").replace("</em>", "")
        videos.append({
            "bvid": item.get("bvid", ""),
            "aid": item.get("aid", 0),
            "title": title,
            "author": item.get("author", ""),
            "play": item.get("play", 0),
            "review": item.get("review", 0),
            "danmaku": item.get("video_review", 0),
            "duration": item.get("duration", ""),
            "pubdate": item.get("pubdate", 0),
            "description": item.get("description", "")[:200],
        })

    return json.dumps({"keyword": keyword, "count": len(videos), "videos": videos}, ensure_ascii=False)


# ========== Tool 2: 获取评论 ==========

@tool()
async def bili_comments(bvid: str, num: int = 30) -> str:
    """
    获取B站视频的热门评论

    Args:
        bvid: 视频BV号，如"BV1uNk1YxEJQ"
        num: 获取评论数量，默认30
    
    Returns:
        JSON格式的评论列表，包含用户名、评论内容、点赞数、回复数
    """
    await _throttle()
    cred = get_cred()
    v = video.Video(bvid=bvid, credential=cred)
    info = await v.get_info()
    aid = info["aid"]

    comments = []
    page = 1
    fetch_error = None
    while len(comments) < num:
        try:
            resp = await comment.get_comments(
                oid=aid,
                type_=comment.CommentResourceType.VIDEO,
                page_index=page,
                order=comment.OrderType.LIKE,
                credential=cred,
            )
            replies = resp.get("replies") or []
            if not replies:
                break

            for r in replies:
                member = r.get("member", {})
                content = r.get("content", {})
                c = {
                    "rpid": r.get("rpid", 0),
                    "user": member.get("uname", ""),
                    "content": content.get("message", ""),
                    "like": r.get("like", 0),
                    "reply_count": r.get("rcount", 0),
                    "time": r.get("ctime", 0),
                }
                # 子评论
                sub_replies = []
                for sub in (r.get("replies") or [])[:2]:
                    sub_replies.append({
                        "user": sub.get("member", {}).get("uname", ""),
                        "content": sub.get("content", {}).get("message", ""),
                        "like": sub.get("like", 0),
                    })
                if sub_replies:
                    c["top_replies"] = sub_replies
                comments.append(c)

            page += 1
            await asyncio.sleep(0.5)
        except Exception as e:
            # ⚠️ 抓取失败（风控 -412 / 网络错）不能吞成「这条视频 0 条评论」：
            #    调用方必须能分辨「真没评论」和「没抓到」，否则日报静默失真。（2026-10-16 审查修）
            fetch_error = f"{type(e).__name__}: {e}"
            break

    out = {"bvid": bvid, "count": len(comments[:num]), "comments": comments[:num]}
    if fetch_error:
        out["error"] = fetch_error
    return json.dumps(out, ensure_ascii=False)


# ========== Tool 3: 获取字幕 ==========

@tool()
async def bili_subtitle(bvid: str) -> str:
    """
    获取B站视频的AI字幕（语音转文字）

    Args:
        bvid: 视频BV号，如"BV1uNk1YxEJQ"
    
    Returns:
        视频的完整字幕文本
    """
    _skip = _spend_guard(bvid, "bili_subtitle")
    if _skip: return _skip
    await _throttle()
    cred = get_cred()
    v = video.Video(bvid=bvid, credential=cred)

    info = await v.get_info()
    cid = info.get("cid", 0)
    if not cid and info.get("pages"):
        cid = info["pages"][0].get("cid", 0)

    if not cid:
        return json.dumps({"error": "无法获取cid"}, ensure_ascii=False)

    subtitle_list = await v.get_subtitle(cid=cid)
    subtitles = subtitle_list.get("subtitles", [])

    if not subtitles:
        return json.dumps({"message": "该视频没有字幕"}, ensure_ascii=False)

    # 优先AI中文字幕
    target = None
    for s in subtitles:
        if s.get("lan") in ["ai-zh", "zh-CN", "zh"]:
            target = s
            break
    if not target:
        target = subtitles[0]

    # 下载字幕
    import aiohttp
    sub_url = target.get("subtitle_url", "")
    if sub_url.startswith("//"):
        sub_url = "https:" + sub_url

    async with aiohttp.ClientSession() as session:
        async with session.get(sub_url) as resp:
            sub_data = await resp.json()

    texts = [item.get("content", "") for item in sub_data.get("body", [])]
    full_text = "\n".join(texts)

    return json.dumps({
        "bvid": bvid,
        "title": info.get("title", ""),
        "language": target.get("lan_doc", ""),
        "segments": len(texts),
        "text": full_text,
    }, ensure_ascii=False)


# ========== Tool 4: 获取弹幕 ==========

@tool()
async def bili_danmaku(bvid: str, num: int = 100) -> str:
    """
    获取B站视频的弹幕

    Args:
        bvid: 视频BV号
        num: 获取弹幕数量，默认100
    
    Returns:
        弹幕列表，包含弹幕文本和出现时间
    """
    _skip = _spend_guard(bvid, "bili_danmaku")
    if _skip: return _skip
    cred = get_cred()
    v = video.Video(bvid=bvid, credential=cred)

    danmakus = await v.get_danmakus(page_index=0)
    result = []
    for d in danmakus[:num]:
        result.append({
            "text": d.text,
            "time": d.dm_time,
        })

    return json.dumps({"bvid": bvid, "count": len(result), "danmakus": result}, ensure_ascii=False)


# ========== Tool 5: 视频详情 ==========

@tool()
async def bili_video_info(bvid: str) -> str:
    """
    获取B站视频的详细信息

    Args:
        bvid: 视频BV号
    
    Returns:
        视频标题、描述、UP主、播放量、评论数、收藏数等详细数据
    """
    cred = get_cred()
    v = video.Video(bvid=bvid, credential=cred)
    info = await v.get_info()
    stat = info.get("stat", {})

    return json.dumps({
        "bvid": info.get("bvid"),
        "aid": info.get("aid"),
        "title": info.get("title"),
        "description": info.get("desc"),
        "author": info.get("owner", {}).get("name"),
        "duration": info.get("duration"),
        "pages": len(info.get("pages", [])),
        "tags": [t.get("tag_name") for t in info.get("tag", []) if t.get("tag_name")],
        "stat": {
            "view": stat.get("view", 0),
            "danmaku": stat.get("danmaku", 0),
            "reply": stat.get("reply", 0),
            "favorite": stat.get("favorite", 0),
            "coin": stat.get("coin", 0),
            "like": stat.get("like", 0),
            "share": stat.get("share", 0),
        },
    }, ensure_ascii=False)


# ========== Tool 6: 回复评论 ==========

@tool()
async def bili_reply(bvid: str, text: str, rpid: int = 0, root: int = 0) -> str:
    """
    在B站视频下发表评论或回复某条评论

    Args:
        bvid: 视频BV号
        text: 评论/回复的文本内容
        rpid: 要回复的目标评论ID（0表示发表新评论）
        root: 楼层根评论ID（回复一级评论时不用填，回复楼中楼时填根评论ID）
    
    Returns:
        发表结果
    """
    _deny = _guard("bili_reply")
    if _deny: return _deny
    # ⭐⭐ 2026-12-01 审计：先确认「这条评论确实是他本人发的、就在这个视频下」。
    #    以前这里只做 bvid 去重，作者一概不看 —— 而 AT 列表 16 条里 15 条是别人。
    #    放在最前面是因为它顺带把 `rpid=0`（发新顶层评论）这条路彻底关掉了。
    try:
        _r, _root = int(rpid or 0), int(root or 0)
    except Exception:
        _r, _root = 0, 0
    _why = await _verify_owner_comment(bvid, _r, _root)
    if _why:
        return json.dumps({"success": False, "sent": False, "blocked_by": "not_owner",
                           "error": _why}, ensure_ascii=False)
    # ⭐ 语感闸门：撞八股 / 撞自己以前的 / 撞这条视频的热评 ⇒ 不发，把改法告诉模型
    _style = await _style_reason(text, bvid, get_cred())
    if _style:
        return json.dumps({"ok": False, "sent": False, "blocked_by": "style", "error": _style}, ensure_ascii=False)
    cred = get_cred()
    v = video.Video(bvid=bvid, credential=cred)
    info = await v.get_info()
    aid = info["aid"]

    # ⭐⭐ 2026-12-01：同一个视频只留一条评论（用户实测被回了 3 次）
    try:
        if bvid in _replied_bvids():
            return json.dumps({
                "success": False, "sent": False, "blocked_by": "duplicate",
                "error": f"{bvid} 下已经留过评论了 ⇒ 这次不发（同一个视频只留一条）。"
                         "他后来又 @ 了的话，在报告里写一句就够，不需要再评论一次。",
            }, ensure_ascii=False)
    except Exception as e:
        print(f"[bili-duty] 评论去重检查出错（已放行）：{e}", file=sys.stderr)

    try:
        if _r == 0:
            # ⚠️ 走不到这里了：上面的 _verify_owner_comment() 会先把 rpid=0 拒掉
            #    （rpid=0 的含义是「发一条新的顶层评论」，本号不做这件事）。
            #    这段保留只为不让 send_comment 的参数结构断掉，要放开得先改闸门。
            result = await comment.send_comment(
                text=text,
                oid=aid,
                type_=comment.CommentResourceType.VIDEO,
                credential=cred,
            )
        else:
            # 回复评论
            # root=0 表示回复一级评论，root=rpid
            # root!=0 表示回复楼中楼，root=根评论，parent=目标评论
            actual_root = _root if _root != 0 else _r
            result = await comment.send_comment(
                text=text,
                oid=aid,
                type_=comment.CommentResourceType.VIDEO,
                root=actual_root,
                parent=_r,
                credential=cred,
            )

        # ⭐ 把回执里的 rpid 带回去：判重表要靠它记「我们发过哪条」，宿主的评论复核
        #    （lib/verify.mjs）也要拿它去 B站 查公开可见性。只回 success 的话那条链是断的。
        #（2026-10-16 审查修：原实现把上面的 result 丢掉了）
        out = {"success": True, "message": "评论发送成功"}
        _record_replied(bvid)      # ⭐ 记下来：同一个视频下次不再评论
        _ledger_append(text, bvid, result.get("rpid") if isinstance(result, dict) else None)
        if isinstance(result, dict):
            for key in ("rpid", "rpid_str", "root", "parent"):
                val = result.get(key)
                if isinstance(val, (int, str)) and str(val).strip() and str(val) != "0":
                    out[key] = val
        return json.dumps(out, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, ensure_ascii=False)


# ========== Tool 7: 批量采集 ==========

@tool()
async def bili_crawl(keyword: str, max_videos: int = 5, comments_per_video: int = 20, get_subtitles: bool = True) -> str:
    """
    批量采集：搜索B站视频并抓取每个视频的评论和字幕

    Args:
        keyword: 搜索关键词
        max_videos: 最多采集视频数，默认5
        comments_per_video: 每个视频采集评论数，默认20
        get_subtitles: 是否获取字幕，默认True
    
    Returns:
        包含视频信息、评论和字幕的完整采集数据
    """
    cred = get_cred()

    # 搜索
    search_result = await search.search_by_type(
        keyword=keyword,
        search_type=search.SearchObjectType.VIDEO,
        page=1,
        order_type=search.OrderVideo.TOTALRANK,
    )

    results = []
    for item in search_result.get("result", [])[:max_videos]:
        bvid = item.get("bvid", "")
        if not bvid:
            continue

        title = item.get("title", "").replace('<em class="keyword">', "").replace("</em>", "")
        video_data = {
            "bvid": bvid,
            "title": title,
            "author": item.get("author", ""),
            "play": item.get("play", 0),
            "review": item.get("review", 0),
        }

        # 评论
        comments_json = await bili_comments(bvid=bvid, num=comments_per_video)
        comments_data = json.loads(comments_json)

        # 字幕
        subtitle_text = ""
        if get_subtitles:
            try:
                subtitle_json = await bili_subtitle(bvid=bvid)
                subtitle_data = json.loads(subtitle_json)
                subtitle_text = subtitle_data.get("text", "")
            except:
                pass

        results.append({
            "video": video_data,
            "comments": comments_data.get("comments", []),
            "subtitle_text": subtitle_text,
        })

        await asyncio.sleep(1)

    return json.dumps({
        "keyword": keyword,
        "video_count": len(results),
        "total_comments": sum(len(r["comments"]) for r in results),
        "results": results,
    }, ensure_ascii=False)


# ========== 辅助：封面处理 ==========

import subprocess

# ⚠️⚠️ 2026-12-17 · 使用者的硬要求：**任何时候都不要弹出控制台窗口**。
#    MCP 进程本身是被 CREATE_NO_WINDOW 起的（没有控制台），
#    这时再裸起 ffmpeg / 转写进程，Windows 会给子进程**新开一个黑窗口**弹出来。
#    所以这里每一处起进程都要带它；bili-profile/测无窗口.py 会静态检查这件事。
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _extract_cover_from_video(video_path: str) -> Picture:
    """从视频第3秒截取一帧作为封面，返回 Picture 对象"""
    tmp_cover = os.path.join(tempfile.gettempdir(), f"bili_cover_{os.getpid()}.png")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "3", "-i", video_path,
             "-vframes", "1", "-q:v", "2", tmp_cover],
            capture_output=True, timeout=30,
            creationflags=_NO_WINDOW,
        )
        if os.path.isfile(tmp_cover) and os.path.getsize(tmp_cover) > 0:
            return Picture.from_file(tmp_cover)
    finally:
        if os.path.isfile(tmp_cover):
            os.remove(tmp_cover)
    # fallback: 第0秒
    tmp_cover2 = os.path.join(tempfile.gettempdir(), f"bili_cover2_{os.getpid()}.png")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "0", "-i", video_path,
             "-vframes", "1", "-q:v", "2", tmp_cover2],
            capture_output=True, timeout=30,
            creationflags=_NO_WINDOW,
        )
        if os.path.isfile(tmp_cover2) and os.path.getsize(tmp_cover2) > 0:
            return Picture.from_file(tmp_cover2)
    finally:
        if os.path.isfile(tmp_cover2):
            os.remove(tmp_cover2)
    raise RuntimeError(f"无法从视频截取封面: {video_path}")

@tool()
async def bili_video_zones() -> str:
    """
    获取B站视频常用分区ID列表，供上传视频时选择tid参数

    Returns:
        常用分区ID及名称
    """
    zones = {
        "科技": {
            188: "科技资讯", 122: "野生技术协会", 95: "数码",
            208: "科技", 209: "手工",
        },
        "知识": {
            201: "科学", 124: "社科·法律·心理", 207: "财经商业",
            228: "人文历史", 36: "科技(知识)",
        },
        "生活": {
            21: "日常", 160: "生活记录", 230: "其他",
            231: "美食", 234: "健身", 161: "搞笑",
        },
        "游戏": {
            17: "单机游戏", 171: "电子竞技", 172: "手机游戏",
            65: "网络游戏",
        },
        "影视": {
            183: "影视杂谈", 138: "搞笑", 182: "影视剪辑",
        },
        "动画": {
            32: "完结动画", 33: "连载动画", 51: "MAD·AMV",
        },
        "音乐": {
            28: "原创音乐", 31: "翻唱", 59: "演奏",
        },
    }
    return json.dumps(zones, ensure_ascii=False)


# ========================================================================
#                        V1.2 — 数据分析 & 互动运营
# ========================================================================


# ========== Tool 13: 热门视频 ==========

@tool()
async def bili_hot_videos(pn: int = 1, ps: int = 20) -> str:
    """
    获取B站当前热门视频列表

    Args:
        pn: 页码，默认1
        ps: 每页数量，默认20，最大50

    Returns:
        热门视频列表，包含标题、播放量、UP主等
    """
    result = await hot.get_hot_videos(pn=pn, ps=min(ps, 50))
    videos = []
    for item in result.get("list", []):
        stat = item.get("stat", {})
        videos.append({
            "bvid": item.get("bvid", ""),
            "title": item.get("title", ""),
            "author": item.get("owner", {}).get("name", ""),
            "play": stat.get("view", 0),
            "like": stat.get("like", 0),
            "danmaku": stat.get("danmaku", 0),
            "reply": stat.get("reply", 0),
            "desc": (item.get("desc", "") or "")[:100],
            "duration": item.get("duration", 0),
            "tname": item.get("tname", ""),
        })
    return json.dumps({"page": pn, "count": len(videos), "videos": videos}, ensure_ascii=False)


# ========== Tool 14: 热搜关键词 ==========

@tool()
async def bili_hot_buzzwords(page_num: int = 1, page_size: int = 20) -> str:
    """
    获取B站热搜词/热门关键词

    Args:
        page_num: 页码，默认1
        page_size: 每页数量，默认20

    Returns:
        热搜词列表
    """
    result = await hot.get_hot_buzzwords(page_num=page_num, page_size=page_size)
    return json.dumps(result, ensure_ascii=False)


# ========== Tool 15: 每周必看 ==========

@tool()
async def bili_weekly_hot(week: int = 0) -> str:
    """
    获取B站每周必看视频推荐

    Args:
        week: 期数（0表示获取期数列表，>0表示获取该期的视频）

    Returns:
        每周必看期数列表或指定期的视频列表
    """
    if week <= 0:
        result = await hot.get_weekly_hot_videos_list()
        return json.dumps(result, ensure_ascii=False)
    else:
        result = await hot.get_weekly_hot_videos(week=week)
        return json.dumps(result, ensure_ascii=False)


# ========== Tool 16: 排行榜 ==========

@tool()
async def bili_rank(category: str = "all", day: int = 3) -> str:
    """
    获取B站各分区排行榜

    Args:
        category: 分区名，可选值：
            all=全站 original=原创 rookie=新人
            douga=动画 music=音乐 dance=舞蹈 game=游戏
            knowledge=知识 technology=科技 sports=运动 car=汽车
            life=生活 food=美食 animal=动物 fashion=时尚
            ent=娱乐 cinephile=影视
        day: 时间维度，3=三日 7=七日

    Returns:
        排行榜视频列表
    """
    type_map = {
        "all": rank.RankType.All, "original": rank.RankType.Original,
        "rookie": rank.RankType.Rookie, "douga": rank.RankType.Douga,
        "music": rank.RankType.Music, "dance": rank.RankType.Dance,
        "game": rank.RankType.Game, "knowledge": rank.RankType.Knowledge,
        "technology": rank.RankType.Technology, "sports": rank.RankType.Sports,
        "car": rank.RankType.Car, "life": rank.RankType.Life,
        "food": rank.RankType.Food, "animal": rank.RankType.Animal,
        "fashion": rank.RankType.Fashion, "ent": rank.RankType.Ent,
        "cinephile": rank.RankType.Cinephile,
    }
    day_map = {3: rank.RankDayType.THREE_DAY, 7: rank.RankDayType.WEEK}

    rank_type = type_map.get(category.lower(), rank.RankType.All)
    rank_day = day_map.get(day, rank.RankDayType.THREE_DAY)

    result = await rank.get_rank(type_=rank_type, day=rank_day)
    videos = []
    for item in result.get("list", []):
        stat = item.get("stat", {})
        videos.append({
            "bvid": item.get("bvid", ""),
            "title": item.get("title", ""),
            "author": item.get("owner", {}).get("name", ""),
            "play": stat.get("view", 0),
            "like": stat.get("like", 0),
            "coin": stat.get("coin", 0),
            "score": item.get("score", 0),
            "tname": item.get("tname", ""),
        })
    return json.dumps({"category": category, "day": day, "count": len(videos), "videos": videos}, ensure_ascii=False)


# ========== Tool 17: 用户信息 ==========

@tool()
async def bili_user_info(uid: int) -> str:
    """
    获取B站用户的详细信息

    Args:
        uid: 用户UID

    Returns:
        用户昵称、粉丝数、关注数、签名、等级、视频数等
    """
    cred = get_cred()
    u = user.User(uid=uid, credential=cred)
    info = await u.get_user_info()

    # 尝试获取UP主数据
    up_stat = {}
    try:
        up_stat = await u.get_up_stat()
    except:
        pass

    relation = {}
    try:
        relation = await u.get_relation_info()
    except:
        pass

    return json.dumps({
        "uid": uid,
        "name": info.get("name", ""),
        "sign": info.get("sign", ""),
        "level": info.get("level", 0),
        "face": info.get("face", ""),
        "fans": relation.get("follower", info.get("follower", 0)),
        "following": relation.get("following", info.get("following", 0)),
        "likes": up_stat.get("likes", 0),
        "archive_view": up_stat.get("archive", {}).get("view", 0),
        "article_view": up_stat.get("article", {}).get("view", 0),
        "is_senior_member": info.get("is_senior_member", 0),
        "top_photo": info.get("top_photo", ""),
    }, ensure_ascii=False)


# ========== Tool 18: 用户视频列表 ==========

@tool()
async def bili_user_videos(uid: int, pn: int = 1, ps: int = 30, order: str = "pubdate", keyword: str = "") -> str:
    """
    获取B站用户的投稿视频列表

    Args:
        uid: 用户UID
        pn: 页码，默认1
        ps: 每页数量，默认30
        order: 排序方式 pubdate=最新 click=播放量 stow=收藏
        keyword: 搜索关键词（在该用户视频中搜索）

    Returns:
        视频列表
    """
    cred = get_cred()
    u = user.User(uid=uid, credential=cred)

    order_map = {
        "pubdate": user.VideoOrder.PUBDATE,
        "click": user.VideoOrder.VIEW,
        "stow": user.VideoOrder.FAVORITE,
    }
    order_enum = order_map.get(order, user.VideoOrder.PUBDATE)

    result = await u.get_videos(pn=pn, ps=ps, order=order_enum, keyword=keyword)
    videos = []
    for item in result.get("list", {}).get("vlist", []):
        videos.append({
            "bvid": item.get("bvid", ""),
            "title": item.get("title", ""),
            "play": item.get("play", 0),
            "comment": item.get("comment", 0),
            "created": item.get("created", 0),
            "length": item.get("length", ""),
            "description": (item.get("description", "") or "")[:100],
        })
    return json.dumps({
        "uid": uid,
        "page": pn,
        "total": result.get("page", {}).get("count", 0),
        "count": len(videos),
        "videos": videos,
    }, ensure_ascii=False)


# ========== Tool 19: 收藏夹列表 ==========

@tool()
async def bili_favorite_lists(uid: int = 0) -> str:
    """
    获取用户的收藏夹列表

    Args:
        uid: 用户UID（0表示获取自己的收藏夹）

    Returns:
        收藏夹列表，包含ID、名称、视频数量
    """
    cred = get_cred()
    if uid == 0:
        # 从凭证获取自己的UID
        import json as _json
        with open(CRED_FILE) as f:
            data = _json.load(f)
        uid = int(data.get("dedeuserid", 0))

    result = await favorite_list.get_video_favorite_list(uid=uid, credential=cred)
    fav_lists = []
    for item in (result.get("list", []) or []):
        fav_lists.append({
            "id": item.get("id", 0),
            "title": item.get("title", ""),
            "media_count": item.get("media_count", 0),
            "fav_state": item.get("fav_state", 0),
        })
    return json.dumps({"uid": uid, "count": len(fav_lists), "lists": fav_lists}, ensure_ascii=False)


# ========== Tool 20: 收藏夹内容 ==========

@tool()
async def bili_favorite_content(media_id: int, page: int = 1, keyword: str = "") -> str:
    """
    获取收藏夹内的视频列表

    Args:
        media_id: 收藏夹ID（从 bili_favorite_lists 获取）
        page: 页码，默认1
        keyword: 搜索关键词（在收藏夹内搜索）

    Returns:
        收藏夹内的视频列表
    """
    cred = get_cred()
    result = await favorite_list.get_video_favorite_list_content(
        media_id=media_id,
        page=page,
        keyword=keyword if keyword else None,
        credential=cred,
    )
    medias = []
    for item in (result.get("medias", []) or []):
        medias.append({
            "bvid": item.get("bvid", ""),
            "title": item.get("title", ""),
            "play": item.get("cnt_info", {}).get("play", 0),
            "collect": item.get("cnt_info", {}).get("collect", 0),
            "author": item.get("upper", {}).get("name", ""),
            "duration": item.get("duration", 0),
            "fav_time": item.get("fav_time", 0),
        })
    return json.dumps({
        "media_id": media_id,
        "page": page,
        "has_more": result.get("has_more", False),
        "count": len(medias),
        "medias": medias,
    }, ensure_ascii=False)


# ========== 发送前「重复投递」检查（2026-11-08 加）==========
# 为什么要在代码里拦：章程只让模型 duty_seen_recent(limit=40) 查最近 40 条，
# 而判重表里已经有 110 条「挑了」⇒ 更早的它看不到；靠"自觉判重"迟早重复推。
_BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")


def _duty_today_str() -> str:
    """北京时间的今天（YYYY-MM-DD）。"""
    return (_dt.datetime.utcnow() + _dt.timedelta(hours=8)).strftime("%Y-%m-%d")


def _sent_file():
    """真正发成功过的 BV 记在这里（DUTY_HOME 在本文件后半段才定义，所以现算）。"""
    return DUTY_HOME / "sent-bvids.txt"


def _ledger_file():
    """投递台账：**以 BV 为主键**，一条视频一行。

    2026-12-01 使用者定调：「ID 就用视频号」—— 不另造一套编号体系，BV 本身就是身份。

    为什么需要它：`评分.mjs` 以前是**从私信正文倒推** `[N] → BV` 的。私信历史是分页拉的
    （一次 20~50 条），历史一缺批次就缺；更糟的是找不到时会「回落到最后一批」，
    于是早先给某条打的分会被算到后来那批同名编号的视频上，把口味画像喂错。
    有了这张账，归属是**查出来的**，不是猜出来的。
    """
    return DUTY_HOME / "delivered.jsonl"


# 一封私信里的一个条目：`[3] 标题` … 后面某处出现 BV（可能在下一行的链接里）
_LEDGER_ITEM = re.compile(r"\[(\d{1,2})\]([\s\S]{0,400}?)(BV[0-9A-Za-z]{10})")


def _ledger_items(text: str) -> list:
    """从一封私信正文里抽出 [(编号, BV, 标题)]，按出现顺序。

    正文形如：
        [1] 标题一
        https://www.bilibili.com/video/BV1xxxxxxxxx · 理由
    中间那段（最多 400 字符、取到第一个 BV 之前）再砍掉 URL 和「· 理由」就是标题。
    """
    out = []
    for m in _LEDGER_ITEM.finditer(str(text or "")):
        head = re.split(r"https?://", m.group(2) or "")[0]
        head = re.split(r"[·\u00b7]", head)[0]
        title = " ".join(head.split()).strip(" :：、.-—")
        out.append((int(m.group(1)), m.group(3), title[:90]))
    return out


def _delivery_ledger_append(text: str) -> None:
    """把这一封私信里的条目写进 delivered.jsonl（BV 主键；已经在账上的不再写）。

    `seq` = 当天第几封私信 —— 同一封里的 [1][2][3] 靠它归成一批。
    `date` 用北京时间（和 seen.md 一致），`at` 用 UTC ISO（排序用，和 ratings.jsonl 一致）。
    """
    items = _ledger_items(text)
    if not items:
        return

    rows = []
    try:
        for ln in _ledger_file().read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                rows.append(json.loads(ln))
            except Exception:
                continue                      # 坏行跳过，别让一行脏数据堵住整张账
    except Exception:
        rows = []

    have = {str(r.get("bv")) for r in rows}
    today = _duty_today_str()
    seq = max([int(r.get("seq") or 0) for r in rows if str(r.get("date")) == today] or [0]) + 1
    now = (_dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z")

    new = []
    for n, bv, title in items:
        if bv in have:                        # BV 是主键 ⇒ 一条视频只入账一次
            continue
        have.add(bv)
        new.append({"bv": bv, "n": n, "seq": seq, "date": today, "at": now, "title": title})
    if not new:
        return
    with _ledger_file().open("a", encoding="utf-8") as f:
        for r in new:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _delivered_bvids() -> set:
    """「已经推送过」的 BV。

    三个来源：
      1. sent-bvids.txt —— 真正发成功过的（最准，含今天发过的）；
      2. 判重表里状态是「挑了」的，**排除今天**（今天那条可能是本轮刚写的）；
      3. 日报里的 ### 行，**排除今天的日报**（同理）。

    ⚠️ 为什么必须排除今天：章程要求的顺序是「报告 → 判重表 → 归档 → 私信」，
       模型写完报告再发私信时，闸门会读到它自己刚写下的记录，
       若把今天的也算进去 ⇒ 判定"以前推过" ⇒ 整条私信被挡回（2026-11-18 实测翻车）。
    ⚠️「跳过」不算推过 —— 那只是没挑，下次还该有机会。
    """
    got: set = set()
    today = _duty_today_str()

    # ① 真正发出去的（含今天）
    try:
        for ln in _sent_file().read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if _BV_RE.fullmatch(s):
                got.add(s)
    except Exception:
        pass

    # ② 判重表（排除今天）
    try:
        for line in (DUTY_HOME / "seen.md").read_text(encoding="utf-8", errors="replace").splitlines():
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 6:
                continue
            # 行以 | 开头 ⇒ split 后 parts[0] 是空串，BV 在 parts[2]
            day, bv, status = parts[1], parts[2], parts[-2]
            if _BV_RE.fullmatch(bv) and status == "挑了" and day != today:
                got.add(bv)
    except Exception:
        pass

    # ③ 日报（排除今天那份）
    try:
        for f in (DUTY_HOME / "out").glob("*.md"):
            if f.stem == today:
                continue
            try:
                txt = f.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            for m in re.finditer(r"^#{2,3}\s*(BV[0-9A-Za-z]{10})", txt, re.M):
                got.add(m.group(1))
    except Exception:
        pass
    return got


def _replied_file():
    """自己记的「已评论过的视频」列表。"""
    return DUTY_HOME / "replied-comments.txt"


def _replied_bvids() -> set:
    """已经发过评论的 BV（同一个视频只留一条评论）。

    2026-12-01 用户截图：`BV1iLxw6cEPV` 被回复了 3 次（11-18 / 11-20 / 12-01），
    第三次还跟前两次重复 —— 因为闸门只挂在私信上，评论那条路没有任何检查，
    而 @ 通知不会因为回复过就消失，每轮查 @ 都能看到它。

    来源两处：
      1. 判重表 seen.md：评论记录**没有独立表**，就写在判重表里，靠最后一列区分 ——
             `| 日期 | BV | 标题…｜评论 rpid=xxx root=xxx | UP | 评论 |`
         所以判法是「最后一列是 `评论` 且第二列是 BV」。
         （第一版我以为是独立的「评论记录」表、第一列是 BV，结果一条都认不出来 ✗
           2026-12-01 用真实数据一验就露馅：共 0 个。）
      2. replied-comments.txt（每次发成功自己记一行）。
    """
    got: set = set()
    try:
        for line in (DUTY_HOME / "seen.md").read_text(encoding="utf-8", errors="replace").splitlines():
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 6:
                continue
            cells = parts[1:-1]                       # [日期, BV, 标题, UP, 状态]
            if len(cells) < 5:
                continue
            if cells[-1] == "评论" and _BV_RE.fullmatch(cells[1]):
                got.add(cells[1])                     # 判重表里状态=评论的那行
            elif _BV_RE.fullmatch(cells[0]):
                got.add(cells[0])                     # 兼容独立评论记录表（第一列就是BV）
    except Exception:
        pass
    try:
        for ln in _replied_file().read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if _BV_RE.fullmatch(s):
                got.add(s)
    except Exception:
        pass
    return got


def _record_replied(bvid: str) -> None:
    """评论发成功之后记一行（下次同一个视频就不再评论）。"""
    try:
        with _replied_file().open("a", encoding="utf-8") as f:
            f.write(str(bvid) + "\n")
    except Exception:
        pass


def _record_sent(text: str) -> None:
    """发成功之后记两笔账（两笔都是「唯一可靠来源」）：

    ① `sent-bvids.txt` —— 去重闸用（BV 列表）。
    ② `delivered.jsonl` —— 评分归属用（BV 主键 + 编号 + 哪封 + 什么时候）。
    """
    try:
        bvs = list(dict.fromkeys(_BV_RE.findall(text)))
        if bvs:
            with _sent_file().open("a", encoding="utf-8") as f:
                for bv in bvs:
                    f.write(bv + "\n")
    except Exception as e:
        print(f"[bili-duty] sent-bvids 写入出错（不影响发送）：{e}", file=sys.stderr)
    try:
        _delivery_ledger_append(text)
    except Exception as e:
        print(f"[bili-duty] 投递台账写入出错（不影响发送）：{e}", file=sys.stderr)


def _items_missing_link(text: str) -> list:
    """每个 [N] 条目都必须带链接（BV 号或 bilibili.com）。返回缺链接的编号。

    2026-11-20 用户截图反馈：私信里 [3]、[6] 没有链接，模型后来自己补发「[3] 补个链接」。
    根因是 B站 把 URL 转卡片但仍占 40+ 字符，模型为省字符把链接砍了 ⇒ 必须硬拦。

    判法：以 `[N]` 开头的行开启一个条目，该行以及它下面、下一个 `[N]` 之前的行里
    出现 BV 号或 bilibili.com 就算有链接。
    ⚠️ 用**列表**逐条记，不要用 dict —— 编号重复时 dict 会互相覆盖，查不出问题。
    """
    items = []                      # [(number, has_link)]
    for ln in text.splitlines():
        m = re.match(r"^\s*\[(\d{1,2})\]", ln)
        if m:
            items.append([int(m.group(1)),
                          bool(_BV_RE.search(ln) or "bilibili.com" in ln)])
        elif items:
            if _BV_RE.search(ln) or "bilibili.com" in ln:
                items[-1][1] = True
    return [n for n, ok in items if not ok]


def _dup_numbers(text: str) -> list:
    """同一轮里重复出现的 `[N]` 编号（章程禁止：会让使用者打分对不上号）。"""
    nums = [int(x) for x in re.findall(r"^\s*\[(\d{1,2})\]", text, re.M)]
    seen, dup = set(), set()
    for n in nums:
        if n in seen:
            dup.add(n)
        seen.add(n)
    return sorted(dup)


def _strip_duplicates(text: str):
    """剔掉「以前推过」的行（也管本条私信内部的重复）。返回 (新文本, 被剔的 BV 列表)。

    只按行剔：模型发的是 `[1] 标题 BV号 —— 理由` 这种一行一条，
    整行删掉不会把句子删成半截；一行里有多个 BV 且只有部分是旧的，就整行留着不动。
    """
    seen = _delivered_bvids()
    lines = text.splitlines()
    if not seen and len(lines) < 2:
        return text, []
    local: set = set()
    kept, dropped = [], []
    for ln in lines:
        bvs = _BV_RE.findall(ln)
        if bvs and all((b in seen) or (b in local) for b in bvs):
            dropped.extend(bvs)
            continue
        local.update(bvs)
        kept.append(ln)
    if not dropped:
        return text, []
    return "\n".join(kept).strip(), dropped


# ========== 发送前「链接体检」（2026-11-05 加）==========
# 起因：使用者报「第 4 条的链接和描述不匹配」——
#   私信里写《【东方原曲合集】793P》，链接却是 BV1ms411m7Pf，
#   而这条 BV 实际是《【兽人】I GOT YOU》（2015 年、2.2 万播放、转自 youtube）；
#   正确的那条是 **BV1Ms411m7Pf**（大写 M）——《【东方原曲合集】正作…共793P》，366 万播放。
# ⇒ B站 BV 号**大小写敏感**，模型重打一遍就会指到另一个真实存在的视频 ✗
#   （光靠"这串 BV 存不存在"抓不到：错的写法也指向一个真视频）
# ⇒ 所以在真正发出去之前，把文本里每个 BV 都拿**真标题**核一遍：
#   与私信里那段文字的相似度太低 ⇒ 拒发，并把「链接实际是什么」回给模型让它自己改 ✓
# ⚠️ 一律 fail-open：网络 / 接口 / 解析任何一步出错都放行，绝不因为体检把投递搞挂。

_BV_TOKEN = re.compile(r"BV[0-9A-Za-z]{10}")
_ITEM_START = re.compile(r"\[\d{1,2}\]")


def _squash(s: str) -> str:
    """只留字母/数字（含中日韩）、全小写 —— 比较前把标点/空格/emoji 抹平"""
    return "".join(ch for ch in str(s or "").lower() if ch.isalnum())


def _lcs_len(a: str, b: str) -> int:
    """最长公共子序列长度（串都很短，O(n·m) 够用）"""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for ca in a:
        cur = [0]
        for j, cb in enumerate(b, 1):
            cur.append(prev[j - 1] + 1 if ca == cb else max(prev[j], cur[-1]))
        prev = cur
    return prev[-1]


def _title_match_ratio(block: str, title: str) -> float:
    """私信里那段文字 vs 链接真实标题的匹配度 = LCS / 较短串长度。
    实测：写【东方原曲合集】793P 对真标题 ≈ 0.67（过）；
          写【东方原曲合集】793P 对《【兽人】I GOT YOU》≈ 0.0（拦）。
    阈值 0.35 以下是「写的标题和链接指向的根本不是一个东西」。
    """
    a, b = _squash(block), _squash(title)
    if not a or not b:
        return 1.0
    return _lcs_len(a, b) / min(len(a), len(b))


def _item_blocks(text: str) -> list:
    """按 `[1]` `[2]` … 切条目块；没有编号就整段算一块（保底）"""
    starts = [m.start() for m in _ITEM_START.finditer(text)]
    if not starts:
        return [text]
    return [text[s:e] for s, e in zip(starts, starts[1:] + [len(text)])]


# ⭐⭐ 2026-12-01 审计 P1-②：元数据按 BV 缓存。
#    同一条 BV 在一轮里会被查好几次（链接体检 + 投递闸门 + 模型自己看一眼），
#    以前每次都真打一次 view 接口。现在：
#      ① 进程内缓存（一轮之内必中）；
#      ② 落盘缓存（跨轮复用，6 小时过期）—— 时长/UP 名不会变，播放量 6 小时内的
#         误差对闸门没有影响（minPlay 默认还是 0 = 关）。
_META_MEM: dict = {}
META_CACHE_TTL_S = 6 * 3600
META_CACHE_MAX = 400


def _meta_cache_file():
    return DUTY_HOME / "meta-cache.json"


def _meta_cache_load() -> dict:
    try:
        d = json.loads(_meta_cache_file().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _meta_cache_get(bvid: str):
    hit = _META_MEM.get(bvid)
    if hit:
        return hit
    d = _meta_cache_load()
    ent = d.get(bvid)
    if not isinstance(ent, dict):
        return None
    import time as _t
    if _t.time() - float(ent.get("at") or 0) > META_CACHE_TTL_S:
        return None
    meta = ent.get("meta")
    if not isinstance(meta, dict):
        return None
    _META_MEM[bvid] = meta
    return meta


def _meta_cache_put(bvid: str, meta: dict) -> None:
    _META_MEM[bvid] = meta
    try:
        import time as _t
        d = _meta_cache_load()
        if bvid in d:                     # 已有就不重写，省一次全文件落盘
            return
        d[bvid] = {"at": round(_t.time(), 3), "meta": meta}
        if len(d) > META_CACHE_MAX:       # 超了按写入时间砍掉最旧的
            keep = sorted(d.items(), key=lambda kv: float((kv[1] or {}).get("at") or 0))[-META_CACHE_MAX:]
            d = dict(keep)
        _meta_cache_file().write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass                              # 缓存写不进去不影响主流程


async def _fetch_meta(bvid: str, fresh: bool = False) -> dict:
    """拿一条 BV 的真实元信息（BV 不存在 / 稿件不可见会抛）。
    ⚠️ 这个接口**一次就把标题、时长、播放量、UP 名全返回了** —— 所以后面的
    投递闸门是零额外请求成本（体检本来就要查它）。
    ⭐ 带缓存；`fresh=True` 可强制重查（BV 刚改过标题这类场景）。"""
    if not fresh:
        cached = _meta_cache_get(bvid)
        if cached:
            return cached
    cred = load_credential()
    v = video.Video(bvid=bvid, credential=cred)
    info = await v.get_info()
    stat = info.get("stat") or {}
    owner = info.get("owner") or {}
    meta = {
        "title": str(info.get("title") or ""),
        "duration": float(info.get("duration") or 0),
        "view": int(stat.get("view") or 0),
        "up": str(owner.get("name") or ""),
        "pages": int(info.get("videos") or 1),
    }
    _meta_cache_put(bvid, meta)
    return meta


async def _fetch_title(bvid: str) -> str:
    return (await _fetch_meta(bvid))["title"]


def _spend_guard(bvid: str, tool: str) -> str:
    """花字幕 / 弹幕 / 画面 / 封面之前先挡一下：已经推过或评论过的视频不再重复分析。

    2026-12-01 审计 P1-②：这几样是**一轮里最贵的调用** —— 字幕一次几十 KB 文本、
    画面要过一次视觉模型，而判重表里早就记过哪些视频看过了。
    以前模型每轮都从头看一遍，钱就花在重看老视频上。

    返回空串 = 放行；否则是给模型的说明（**不报错**，只是省一次开销）。
    """
    try:
        seen = _delivered_bvids() | _replied_bvids()
    except Exception:
        return ""
    if bvid not in seen:
        return ""
    return json.dumps({
        "skipped": True,
        "reason": f"{bvid} 之前已经推过/评论过了，{tool} 这次不重复调用（省一次开销）",
        "hint": "换没推过的视频看；确实需要重看的话，在报告里说明原因即可。",
    }, ensure_ascii=False)


# ── 投递闸门（2026-11-05）：把「你说过的规矩」从提示词级升级成**代码级** ──────
# 章程里写的排除词只是"建议模型遵守"；这里是在**真正发出去之前**逐条查证，
# 命中就拒发。数据全部来自上面那个 view 接口，零额外请求。
#
# ⚠️ 设计约束：**只拦使用者明确说过的，不拦我猜的**。
#   所以 `maxDurationMin` / `minPlay` 默认都是 0 = 关；/mute /ban 直接复用
#   config.json 的 `excludeWords`（一个数据源，同时进提示词和闸门）。
_COLLECTION = re.compile(r"合集|全集|课程|教程|全套|部曲|连载|系列|\d+\s*[Pp]|\d+\s*集")


def _is_collection(meta: dict) -> bool:
    """合集/课程类豁免时长限制 —— 你给 793P 的东方原曲合集打过分，那玩意儿 2800 分钟"""
    return int(meta.get("pages") or 1) > 1 or bool(_COLLECTION.search(meta.get("title") or ""))


def _prefs() -> dict:
    """闸门规则：词/UP 复用 excludeWords；时长/播放量来自 prefs.json（默认 0 = 关）"""
    words: list = []
    try:
        cfg = json.loads((DUTY_HOME / "config.json").read_text(encoding="utf-8"))
        words = [str(w).strip() for w in (cfg.get("excludeWords") or []) if str(w).strip()]
    except Exception:
        pass
    extra = {}
    try:
        extra = json.loads((DUTY_HOME / "prefs.json").read_text(encoding="utf-8"))
    except Exception:
        extra = {}
    return {
        "words": words,
        "ups": [str(u).strip() for u in (extra.get("banUps") or []) if str(u).strip()],
        "maxDurationMin": int(extra.get("maxDurationMin") or 0),
        "minPlay": int(extra.get("minPlay") or 0),
    }


def _owner_uid() -> int:
    """本号主人（也就是唯一允许收私信、唯一允许被回复的人）。

    ⭐ 2026-12-01 审计：`bili_send_message` 以前直接信模型传的 `receiver_uid`，
       `bili_reply` 直接信模型传的 `rpid` —— 两边都没有「这个人是谁」的校验。
       私信发错人=把别人的浏览口味发给了陌生人；回复错人=拿本号去公开评论陌生人。
       收件人只能来自配置，不能来自模型。
    """
    try:
        cfg = json.loads((DUTY_HOME / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return 0
    for key in ("dmUid", "dmOwnerUid"):
        try:
            v = int(cfg.get(key) or 0)
        except Exception:
            v = 0
        if v > 0:
            return v
    return 0


async def _verify_owner_comment(bvid: str, rpid: int, root: int) -> str:
    """确认「要回复的那条评论」确实是**他本人**在**这个视频**下发的。返回拒绝理由（空串 = 通过）。

    为什么去查 @ 通知而不是直接调评论接口：`x/msgfeed/at` 的每条 item 同时给了
       user.mid / source_id / target_id / root_id / uri(BV)  ——  作者、评论 id、视频三样都在，
    一次请求就能核完，不用翻评论分页。

    ⚠️ 2026-12-01 实测：AT 列表 16 条里 15 条是**别人**（其中一个的昵称跟本号
       只差一个字，名字像得像照镜子）。
       不做作者校验的话，模型完全可能去回一个陌生人的评论。
    ⚠️ 绝不查 `msgfeed/reply`（回复我的）—— 那里面也混着陌生人，且语义是「别人回了我」。
    """
    if not rpid:
        return ("rpid=0 表示**发一条新评论**，不是回复。本号只在「他 @ 了我」时回复，"
                "不发新的顶层评论 ⇒ 这次不发。")
    owner = _owner_uid()
    if not owner:
        return "config.json 里没有 dmUid ⇒ 认不出主人是谁，保险起见不发评论。"
    try:
        r = await session.get_at(credential=get_cred())
    except Exception as e:
        return (f"查 @ 通知失败（{e}）⇒ 无法确认这条评论是谁发的，这次先不发；"
                "这是网络问题，下一轮会自动重试。")
    items = (r or {}).get("items") or []
    want = {str(x) for x in (rpid, root) if x}
    for it in items:
        try:
            mid = int((it.get("user") or {}).get("mid") or 0)
        except Exception:
            mid = 0
        if mid != owner:
            continue
        xx = it.get("item") or {}
        ids = {str(xx.get(k) or 0) for k in ("source_id", "target_id", "root_id")}
        if not (ids & want):
            continue
        uri = str(xx.get("uri") or "")
        if bvid and bvid not in uri:
            continue
        return ""
    return (f"@ 通知里找不到「他本人在 {bvid} 下、rpid={rpid} 的那条评论」⇒ 这次不发。"
            "只能回复他自己 @ 你的评论，且要逐字使用通知里的 source_id / target_id。")


def _gate_one(meta: dict, p: dict) -> str:
    """返回拒绝理由（空串 = 通过）"""
    title, up = meta.get("title") or "", meta.get("up") or ""
    dur, view = float(meta.get("duration") or 0), int(meta.get("view") or 0)
    for w in p["words"]:
        if not w:
            continue
        # ⚠️ 词也要比 UP 名：`/ban 某UP` 就是往 excludeWords 里塞一个词，
        #    只比标题的话闸门根本拦不住它（2026-11-05 自查发现的漏洞）
        if w in title:
            return f"标题含你屏蔽的词「{w}」"
        if w in up:
            return f"UP 是「{up}」（含你屏蔽的词「{w}」）"
    for u in p["ups"]:
        if u and u.lower() in up.lower():
            return f"UP 是「{up}」，你屏蔽了这个 UP"
    if p["maxDurationMin"] and dur > p["maxDurationMin"] * 60 and not _is_collection(meta):
        return f"时长 {round(dur / 60)} 分钟，超过你设的 {p['maxDurationMin']} 分钟上限（合集/课程可豁免）"
    if p["minPlay"] and view < p["minPlay"]:
        return f"播放 {view}，低于你设的下限 {p['minPlay']}"
    return ""


async def _delivery_check(text: str) -> list:
    """发送前的两道闸，返回要模型改的问题清单（空 = 全对）
    ① 链接体检：段落文字 vs 真实标题（BV 大小写敏感，只差一个字母就是另一个视频）
    ② 投递闸门：你设的硬规则（屏蔽词 / 屏蔽UP / 时长上限 / 播放量下限）
    """
    problems = []
    checked = 0
    title_bad = 0
    gate_bad = 0
    unresolved = []        # 元数据查不到的（网络 / BV 打错）—— 可重试，但**绝不**
    p = _prefs()
    for block in _item_blocks(text):
        bvs = _BV_TOKEN.findall(block)
        if not bvs:
            continue
        # 把链接和编号从 block 里剔掉，剩下的才是「标题 + 理由」
        prose = _BV_TOKEN.sub(" ", _ITEM_START.sub(" ", re.sub(r"https?://\S+", " ", block)))
        for bvid in bvs:
            if checked >= 12:      # 一轮最多核 12 条，别把发送拖成慢活
                return problems
            checked += 1
            await _throttle()
            try:
                meta = await _fetch_meta(bvid)
            except Exception as e:
                # ⚠️ 2026-12-01 审计：查不到元数据**绝不能放行**。
                #    以前它被算进 title_bad，再被下面那个「全都不匹配 ⇒ 判定体检自己出问题」
                #    的兜底整批放掉 —— 而且那个兜底只在 checked>=4 时生效，
                #    于是「3 条查不到就拦、4 条查不到全过」，正好把 4 条一批的私信全放过去。
                unresolved.append(f"{bvid}（{type(e).__name__}）")
                continue
            why = _gate_one(meta, p)
            if why:
                problems.append(f"{bvid}《{meta['title'][:26]}》{why} —— 这条别发，换一条")
                gate_bad += 1
                continue
            ratio = _title_match_ratio(prose, meta["title"])
            if ratio < 0.35:
                problems.append(f"{bvid} 实际是《{meta['title'][:40]}》，跟你这段文字对不上（相似度 {ratio:.2f}）")
                title_bad += 1
    # ⚠️ 2026-12-01 审计：**删掉了原来那个 fail-open 兜底**。
    #    旧代码：`if checked >= 4 and gate_bad == 0 and title_bad == checked: return []`
    #    理由是「全都不匹配 ⇒ 多半是体检自己抽风」。问题有三个：
    #      ① 不对称 —— 3 条查不到会拦，4 条查不到全放，而 AUTO_SEND_MSGS=4、每条 2~3 个视频；
    #      ② 它把「网络失败」和「标题写错」混成一个 title_bad，两者后果完全不同；
    #      ③ 一旦接口抽风，模型可以肆无忌惮地推没核过的链接，正是闸门要防的事。
    #    现在的规矩：查不到就是查不到 —— 拦下来，告诉模型「稍后重试」。
    if unresolved:
        problems.insert(0, "；".join(unresolved) + " 查不到元数据 ⇒ 这几条**没核过**，这条私信先不发")
    return problems


# ========== Tool 21: 发私信 ==========

@tool()
async def bili_send_message(receiver_uid: int, text: str) -> str:
    """
    给B站用户发送私信

    Args:
        receiver_uid: 接收者的UID
        text: 私信文本内容

    Returns:
        发送结果
    """
    _deny = _guard("bili_send_message")
    if _deny: return _deny
    cred = get_cred()

    if not text or not text.strip():
        return json.dumps({"success": False, "error": "text 不能为空"}, ensure_ascii=False)

    # ⭐⭐ 2026-12-01 审计：收件人**只能来自配置**，不能信模型传的 receiver_uid。
    #    以前这个参数是模型填的、代码照着发 —— 模型一旦把 uid 写成别人（或者被人诱导），
    #    本号就会把主人的浏览口味私信发给陌生人。现在：对不上就不发。
    owner = _owner_uid()
    if not owner:
        return json.dumps({
            "success": False,
            "error": "config.json 里没有 dmUid ⇒ 认不出该发给谁，这条私信没发。",
            "hint": "先让主人在「刷B站」设置页里填好收件人 UID（dmUid）。",
        }, ensure_ascii=False)
    try:
        _want = int(receiver_uid or 0)
    except Exception:
        _want = 0
    if _want != owner:
        return json.dumps({
            "success": False,
            "error": f"收件人 UID {receiver_uid} 不是本人（本人是 {owner}）⇒ 这条私信没发。",
            "hint": f"这个工具只给本号主人发私信，receiver_uid 一律填 {owner}。"
                    "填别的号码会被直接拒绝，不会发出去。",
        }, ensure_ascii=False)

    # ⭐⭐ 2026-11-05：发出去之前过两道闸 —— 链接体检（BV 大小写）+ 投递闸门（你设的硬规则）
    try:
        bad = await _delivery_check(text.strip())
    except Exception as e:
        # ⚠️ 2026-12-01 审计：以前这里 `bad = []` 直接放行 —— 体检自己崩了等于闸门不存在。
        #    现在改成拒发：没核过的链接一律不出门。
        return json.dumps({
            "success": False,
            "error": f"链接体检本身出错了（{type(e).__name__}: {e}）⇒ 这条私信没发。",
            "hint": "这是临时故障，等一会儿原样重试一次即可。",
        }, ensure_ascii=False)
    if bad:
        return json.dumps({
            "success": False,
            "error": f"有 {len(bad)} 条链接跟标题对不上，**这条私信没发**，先改再发：" + "；".join(bad),
            "hint": "BV 号**大小写敏感** —— BV1Ms411m7Pf 和 BV1ms411m7Pf 是两个完全不同的视频。"
                    "请回到 bili_search / bili_subtitle / bili_frames 的返回里**逐字复制**正确的 BV 再写，"
                    "或者把标题改成链接实际指向的那个视频。改完重新调一次 bili_send_message。",
        }, ensure_ascii=False)

    # ⭐⭐ 2026-11-08：第三道闸 —— 同一个视频不重复推（剔行；剔光了就整条不发）
    try:
        _t2, _dup = _strip_duplicates(text.strip())
        if _dup:
            _uniq = list(dict.fromkeys(_dup))
            if not _BV_RE.search(_t2):
                return json.dumps({
                    "success": False,
                    "error": f"这条私信里的 {len(_uniq)} 个视频**以前都推过了** ⇒ 没发：" + "、".join(_uniq),
                    "hint": "换没推过的视频再发。判重表里标「挑了」的、以及往期日报里出现过 ### 行的，都算推过；"
                            "「跳过」的不算。",
                }, ensure_ascii=False)
            print(f"[bili-duty] 去重：剔掉 {len(_dup)} 行已推过的（{'、'.join(_uniq)}）", file=sys.stderr)
            text = _t2
    except Exception as e:
        print(f"[bili-duty] 去重检查出错（已放行）：{e}", file=sys.stderr)

    # ⭐⭐ 2026-11-20：第四道闸 —— 每条都必须带链接（使用者要能点进去）
    try:
        _missing = _items_missing_link(text.strip())
        _dups = _dup_numbers(text.strip())
        if _dups:
            return json.dumps({
                "success": False,
                "error": f"编号重复：{''.join('[%d] ' % d for d in _dups)}出现了不止一次 ⇒ 这条私信没发。",
                "hint": "一条私信里的 [N] 必须连续且唯一。补链接用 `[3] https://…` 的**续行**写法，"
                        "不要又起一个 [3]；要发更多条就分多条私信、编号接着往下编。",
            }, ensure_ascii=False)
        if _missing:
            return json.dumps({
                "success": False,
                "error": f"第 {'、'.join(map(str, _missing))} 条**没有链接** ⇒ 这条私信没发。",
                "hint": "每条必须写成两行：第一行 `[N] 标题`，第二行 `<链接> · 理由≤20字`；"
                        "**砍理由也绝不能砍链接**（URL 会被 B站 转成卡片，但少了它使用者就点不进去）。"
                        "如果一条私信装不下，就把数量降到 4 条以内重发，别硬塞。",
            }, ensure_ascii=False)
    except Exception as e:
        print(f"[bili-duty] 链接完整性检查出错（已放行）：{e}", file=sys.stderr)

    try:
        result = await session.send_msg(
            credential=cred,
            receiver_id=owner,      # ⭐ 用校验过的配置值，不用模型传的 receiver_uid
            msg_type=session.EventType.TEXT,
            content=text.strip(),
        )
        # ⭐ 2.0.4（issue #35）：**接口没抛异常 ≠ 真的送到了** ——
        #    以前只要不抛就报 success: True，而 B站 可能出现 code=0 却没给投递回执（msg_key）的情况 ✗
        #    回执就在返回值里：有 msg_key 才算发出去；code 非 0 直接算失败 ✓
        data = result if isinstance(result, dict) else {}
        code = data.get("code", 0)
        inner = data.get("data")
        msg_key = data.get("msg_key") or (inner.get("msg_key") if isinstance(inner, dict) else None)
        if code not in (0, None):
            return json.dumps({
                "success": False,
                "error": f"接口拒绝（code={code}）：{data.get('message') or data.get('msg') or '未知原因'}",
                "data": data,
            }, ensure_ascii=False)
        if not msg_key:
            return json.dumps({
                "success": False,
                "error": "接口回了成功，但**没有投递回执（msg_key）** ⇒ 可能没真正送到（常见于：对方不接受陌生人私信 / 被风控）",
                "data": data,
            }, ensure_ascii=False)
        _record_sent(text)          # ⭐ 记进 sent-bvids.txt：以后靠它判断"推过"
        return json.dumps({
            "success": True,
            "message": f"私信已投递（回执 {str(msg_key)[:12]}…）",
            "data": data,
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, ensure_ascii=False)


# ========== Tool 22: 未读消息 ==========

@tool()
async def bili_unread_messages() -> str:
    """
    获取B站未读消息数（私信、@、回复、点赞等）

    Returns:
        各类未读消息数量
    """
    cred = get_cred()
    try:
        result = await session.get_unread_messages(credential=cred)
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


# ========== Tool 23: 最近收到的回复 ==========

@tool()
async def bili_received_replies() -> str:
    """
    获取最近收到的评论回复通知

    Returns:
        回复列表
    """
    cred = get_cred()
    try:
        result = await session.get_replies(credential=cred)
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


# ========== Tool 24: 最近收到的@和点赞 ==========

@tool()
async def bili_received_at_and_likes() -> str:
    """
    获取最近收到的@提及和点赞通知

    Returns:
        包含 at 和 likes 两部分的通知数据
    """
    cred = get_cred()
    result = {}
    try:
        result["at"] = await session.get_at(credential=cred)
    except Exception as e:
        result["at_error"] = str(e)
    try:
        result["likes"] = await session.get_likes(credential=cred)
    except Exception as e:
        result["likes_error"] = str(e)
    return json.dumps(result, ensure_ascii=False)


# ========== 值班轮窄口 IO（2026-10-24 · issue #96 安全加固）==========
# ⭐ 值班轮现在跑在「最小权限 profile」上：**没有文件系统、没有 shell、没有 web**。
#    但它还得写日报 / 判重表 / 归档、还得能转写 —— 所以这几件事做成**固定路径的窄口工具**：
#    · 只写 <家>/out/<日期>.md、<家>/seen.md、<家>/digest/<年-月>.md
#    · **不接受任何路径参数**（想写别处也写不了）✓
#    · 输入里的竖线会被转义，标题带 | 也不会把表格弄坏
import datetime as _dt

DUTY_HOME = Path(os.environ.get("BILI_DUTY_HOME") or (Path.home() / ".dsh" / "bili-duty"))


def _duty_today() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d")


_DUTY_DATE_RE = re.compile(r"^(?:(\d{4})[-/.])?(\d{1,2})[-/.](\d{1,2})(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?$")


def _duty_norm_date(raw: str) -> str:
    """模型给的日期 → YYYY-MM-DD；认不出来就用今天（#133：以前 `10-23` 原样写进判重表，宿主解析不了）。
    没写年份按今年补，补出来比今天晚就算去年 —— 跟宿主 lib/state.mjs 的 seenDay 同一套规则。"""
    today = _dt.date.today()
    m = _DUTY_DATE_RE.match(str(raw or "").strip())
    if not m:
        return today.isoformat()
    y = int(m.group(1)) if m.group(1) else today.year
    try:
        d = _dt.date(y, int(m.group(2)), int(m.group(3)))
        if not m.group(1) and d > today:
            d = d.replace(year=y - 1)
    except ValueError:
        return today.isoformat()
    return d.isoformat()


def _cell(s: str, limit: int = 60) -> str:
    """表格单元格：去换行、转义竖线、截断。"""
    t = " ".join(str(s or "").split())
    return t.replace("|", "\\|")[:limit]


def _append(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return str(path)


@tool()
def duty_paths() -> str:
    """
    这一轮允许写的三个位置（绝对路径）—— 想写东西只能通过这些 duty_* 工具，不要找别的路。

    Returns:
        报告 / 判重表 / 归档 的绝对路径
    """
    out = {
        "home": str(DUTY_HOME),
        "report": str(DUTY_HOME / "out" / (_duty_today() + ".md")),
        "seen": str(DUTY_HOME / "seen.md"),
        "digest": str(DUTY_HOME / "digest" / (_dt.datetime.now().strftime("%Y-%m") + ".md")),
    }
    return json.dumps(out, ensure_ascii=False)


@tool()
def duty_report_append(text: str) -> str:
    """
    往**今天的日报**末尾追加一段（文件不存在会自动建）。

    Args:
        text: 要追加的内容（markdown 纯文本）

    Returns:
        写到了哪个文件
    """
    body = str(text or "").replace("\r\n", "\n").strip()
    if not body:
        return "没写：内容是空的"
    p = DUTY_HOME / "out" / (_duty_today() + ".md")
    fresh = not p.exists()
    payload = body + "\n"
    if fresh:
        payload = "# 刷B站日报 " + _duty_today() + "\n\n" + payload
    return "已追加到 " + _append(p, payload)


@tool()
def duty_seen_append(bvid: str, title: str, up: str, status: str, date: str = "") -> str:
    """
    往判重表追加一行（「挑了」= 进过报告 / 「跳过」= 看过但没进 / 「评论」= 本轮 @ 过）。

    Args:
        bvid: BV 号
        title: 标题
        up: UP 主
        status: 挑了 / 跳过 / 评论
        date: 日期（YYYY-MM-DD，一般留空=今天）

    Returns:
        写到了哪个文件
    """
    bv = str(bvid or "").strip()
    if not bv:
        return "没写：bvid 是空的"
    d = _duty_norm_date(date)
    row = f"| {_cell(d, 10)} | {_cell(bv, 16)} | {_cell(title)} | {_cell(up, 30)} | {_cell(status, 8)} |\n"
    return "已追加到 " + _append(DUTY_HOME / "seen.md", row)


@tool()
def duty_seen_recent(limit: int = 40, bvid: str = "") -> str:
    """
    读判重表的最近若干行（只读，只读插件自己那份 seen.md）。

    Args:
        limit: 取最近多少行（默认 40，上限 200）
        bvid: 只查某个 BV（留空=看全部）

    Returns:
        表格行（日期 | BV | 标题 | UP | 状态）；空 = 这份表还没内容
    """
    f = DUTY_HOME / "seen.md"
    if not f.exists():
        return "（判重表还不存在）"
    try:
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:
        return "读不到判重表：" + str(e)
    rows = [ln for ln in lines if ln.strip().startswith("|") and "---" not in ln and not ln.strip().startswith("| 日期")]
    if bvid:
        bv = str(bvid).strip()
        rows = [ln for ln in rows if bv in ln]
    n = max(1, min(int(limit or 40), 200))
    tail = rows[-n:]
    if not tail:
        return "（最近没有记录）"
    return "共 " + str(len(rows)) + " 行，最近 " + str(len(tail)) + " 行：\n" + "\n".join(tail)


@tool()
def duty_digest_append(text: str) -> str:
    """
    往**本月归档**末尾追加一段（「digest/<年-月>.md」，给"后来翻旧账"用的）。

    Args:
        text: 要追加的内容

    Returns:
        写到了哪个文件
    """
    body = str(text or "").replace("\r\n", "\n").strip()
    if not body:
        return "没写：内容是空的"
    p = DUTY_HOME / "digest" / (_dt.datetime.now().strftime("%Y-%m") + ".md")
    return "已追加到 " + _append(p, body + "\n")


# ========== 转写：非阻塞 + 单条排队 + 可取回的结果 ==========
#
# ⭐⭐ 2026-10-25 修（群友报的真 bug，附了 MCP SDK 源码依据）：
#    原来的 `bili_transcribe` 是**同步 def**，里面 `subprocess.run(timeout=1800)`。
#    mcp 1.30.0 的 func_metadata.py:114 对同步函数是**直接在事件循环里调用**（不是丢线程池），
#    于是整条 stdio 会话被这一句占住 ⇒ 同一轮里其它工具（发私信 / 写判重表）全部 60s 超时，
#    一整轮拖成 20 分钟，最后私信没发出去 ✗
#
#    所以改成两条路：
#      · `bili_transcribe(bvid)`   —— 仍然是"要全文"，但**不再阻塞事件循环**（async + create_subprocess_exec）
#                                    并且用信号量限制"一次只有一条"，避免几路 whisper 互相拖死
#      · `bili_transcribe_start(bvid)` / `bili_transcribe_result(job_id)`
#                                  —— **推荐用法**：立刻返回 job_id，轮次继续干别的；
#                                    下一轮或收尾时再来取结果。慢活不该挂在一个工具调用的超时上。
_TRANSCRIBE_SEM = asyncio.Semaphore(1)
_TRANSCRIBE_JOBS = {}          # job_id -> {"state": running|done|error, "text": str, "bvid": str, "started": ts}
_TRANSCRIBE_TIMEOUT = 900      # 15 分钟硬顶（原来是 1800，太长）
_TRANSCRIBE_WAIT = 25         # 直接调用时最多等这么久（客户端单次调用常见 60s 超时）
_TRANSCRIBE_KEEP = 8           # 只留最近 8 个 job 的结果，避免内存里堆一堆长文本


def _transcribe_paths(bv: str):
    """返回 (python, script, out_path)；缺东西时返回 (None, 原因, None)"""
    py_candidates = [
        DUTY_HOME / ".venv-asr" / "Scripts" / "python.exe",
        DUTY_HOME / ".venv-asr" / "bin" / "python",
    ]
    py = next((str(p) for p in py_candidates if p.exists()), "")
    if not py:
        return None, "转写环境没装好（设置页里有「装转写依赖」）", None
    script = DUTY_HOME / "asr.py"
    if not script.exists():
        return None, "找不到 asr.py（家目录里没有转写脚本）", None
    out = DUTY_HOME / "tmp" / (bv + ".txt")
    out.parent.mkdir(parents=True, exist_ok=True)
    return py, script, out


def _transcribe_read(out) -> str:
    """把产物读成"给模型看的结果"（空的 / 只有署名 ⇒ 当作没有语音）"""
    try:
        if not out.exists():
            return "转写没产出文件 —— 这条按「读不到」处理，跳过它"
        text = out.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            return "（空）—— 这条没有语音，跳过它"
        if len(text) <= 40 and ("字幕by" in text or "字幕BY" in text):
            return "（只有署名「" + text[:40] + "」）—— 当没有语音处理，跳过"
        return text[:12000]
    except Exception as e:
        return "读转写结果失败：" + str(e)


async def _transcribe_run(bv: str) -> str:
    """真正跑转写（非阻塞）。信号量保证同一时间只有一条在跑。"""
    py, script, out = _transcribe_paths(bv)
    if not py:
        return str(script)      # script 位置放的是错误文案
    async with _TRANSCRIBE_SEM:
        try:
            proc = await asyncio.create_subprocess_exec(
                py, str(script), bv, "-o", str(out),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
                creationflags=_NO_WINDOW,          # 别弹黑窗口（见 _NO_WINDOW 的注释）
            )
        except Exception as e:
            return "转写启动失败：" + str(e)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=_TRANSCRIBE_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return f"转写超时（{_TRANSCRIBE_TIMEOUT // 60} 分钟）—— 这条按「读不到」处理，跳过它"
        if not out.exists():
            tail = (err or b"")[-400:].decode("utf-8", "replace")
            return "转写没产出文件（exit " + str(proc.returncode) + "）：" + tail
    return _transcribe_read(out)


def _job_prune():
    if len(_TRANSCRIBE_JOBS) <= _TRANSCRIBE_KEEP:
        return
    for k in list(_TRANSCRIBE_JOBS.keys())[: len(_TRANSCRIBE_JOBS) - _TRANSCRIBE_KEEP]:
        _TRANSCRIBE_JOBS.pop(k, None)


async def _job_run(job_id: str, bv: str):
    try:
        text = await _transcribe_run(bv)
        _TRANSCRIBE_JOBS[job_id] = {"state": "done", "text": text, "bvid": bv, "started": _TRANSCRIBE_JOBS.get(job_id, {}).get("started", 0)}
    except Exception as e:
        _TRANSCRIBE_JOBS[job_id] = {"state": "error", "text": "转写异常：" + str(e), "bvid": bv, "started": 0}


@tool()
async def bili_transcribe(bvid: str) -> str:
    """
    用本地 ASR 把一条**没有字幕**的视频转成文字（慢，几分钟）。

    ⚠️ 这个调用会**等到跑完**才返回（不再阻塞别的工具，但它自己会慢）。
    更好的用法是先 `bili_transcribe_start` 拿 job_id，这一轮先干别的，之后用 `bili_transcribe_result` 取。

    Args:
        bvid: BV 号

    Returns:
        转写出来的文字（截断到 12000 字）；空的 / 只有署名 ⇒ 当作这条没有语音
    """
    denied = _guard("bili_transcribe")
    if denied:
        return denied
    bv = str(bvid or "").strip()
    if not bv.startswith("BV"):
        return "参数不对：要给 BV 号"
    # ⭐ 2026-10-25 二次修（真机实测）：直接 await 整条转写 ⇒ 客户端 60s 超时，
    #    那一轮白等一次、还记了句"转写超时"✗
    #    ⇒ 现在只等 _TRANSCRIBE_WAIT 秒：跑完就回文本，没跑完就**把 job_id 交回去**，
    #      由模型下一轮用 bili_transcribe_result 取（比"超时"有用得多）
    py, why, _out = _transcribe_paths(bv)
    if not py:
        return str(why)
    job_id = "tj" + _dt.datetime.now().strftime("%H%M%S") + "-" + bv[-4:]
    _TRANSCRIBE_JOBS[job_id] = {"state": "running", "text": "", "bvid": bv, "started": _dt.datetime.now().timestamp()}
    _job_prune()
    task = asyncio.create_task(_job_run(job_id, bv))
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=_TRANSCRIBE_WAIT)
    except asyncio.TimeoutError:
        return (f"转写还没跑完（超过 {_TRANSCRIBE_WAIT} 秒），已排进后台：job_id={job_id}。\n"
                "**这一轮别等它** —— 先把报告 / 判重表 / 归档 / 私信做完；"
                "下一轮或收尾前用 bili_transcribe_result(job_id) 取结果（还 running 就记「已排队，下一轮再判」）。")
    job = _TRANSCRIBE_JOBS.get(job_id) or {}
    if job.get("state") == "error":
        return str(job.get("text") or "转写失败")
    return str(job.get("text") or "转写没拿到内容")


@tool()
async def bili_transcribe_start(bvid: str) -> str:
    """
    开始一条转写任务，**立刻返回 job_id**（推荐用这个 —— 慢活不该占住这一轮）。

    Args:
        bvid: BV 号

    Returns:
        JSON：{"ok": true, "job_id": "…", "hint": "…"}
    """
    denied = _guard("bili_transcribe_start")
    if denied:
        return json.dumps({"ok": False, "error": denied}, ensure_ascii=False)
    bv = str(bvid or "").strip()
    if not bv.startswith("BV"):
        return json.dumps({"ok": False, "error": "参数不对：要给 BV 号"}, ensure_ascii=False)
    py, why, _out = _transcribe_paths(bv)
    if not py:
        return json.dumps({"ok": False, "error": why}, ensure_ascii=False)
    job_id = "tj" + _dt.datetime.now().strftime("%H%M%S") + "-" + bv[-4:]
    _TRANSCRIBE_JOBS[job_id] = {"state": "running", "text": "", "bvid": bv, "started": _dt.datetime.now().timestamp()}
    _job_prune()
    asyncio.create_task(_job_run(job_id, bv))
    return json.dumps({
        "ok": True,
        "job_id": job_id,
        "hint": "已排队。这一轮**别等**：先把报告 / 判重表 / 私信做完；下一轮或收尾时用 bili_transcribe_result 取结果。",
    }, ensure_ascii=False)


@tool()
async def bili_transcribe_result(job_id: str) -> str:
    """
    取一条转写任务的结果（没有就返回 running）。

    Args:
        job_id: `bili_transcribe_start` 返回的那个 id

    Returns:
        JSON：{"state": "running|done|error", "text": "…"}
    """
    denied = _guard("bili_transcribe_result")
    if denied:
        return json.dumps({"ok": False, "error": denied}, ensure_ascii=False)
    jid = str(job_id or "").strip()
    job = _TRANSCRIBE_JOBS.get(jid)
    if not job:
        return json.dumps({"ok": False, "state": "unknown", "error": "没有这个 job（可能已经过期，或者 id 打错了）"}, ensure_ascii=False)
    return json.dumps({
        "ok": True,
        "state": job["state"],
        "bvid": job["bvid"],
        "text": job.get("text", "") if job["state"] != "running" else "",
        "hint": "还在跑，这一轮先干别的" if job["state"] == "running" else "",
    }, ensure_ascii=False)

# ========== Tool 25: 看画面（封面） ==========
#
# 图作为 MCP image content 返回，由宿主决定能否进模型上下文。
# 缩图交给 B 站图片 CDN（URL 后缀 @512w.jpg），不引 Pillow、不落临时文件。

_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_COVER_WIDTH = 512
_HTTP_TIMEOUT = 25               # 图床 / 快照下载统一超时（秒）
# 防御性上限：实测封面 23–36KB、帧 2.6–29KB，正常走不到这一行
_MAX_IMAGE_BYTES = 1_500_000


def _https(url: str) -> str:
    """把 B 站的图片/资源地址统一成 https。

    view 接口给的 `pic` 实测 10/10 都是 `http://`，而 http 不会跳转 https；
    图床请求再带上 SESSDATA 就等于把登录凭据明文发出去。
    """
    u = str(url or "")
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http://"):
        return "https://" + u[len("http://"):]
    return u


def _cover_url(pic: str, width: int = _COVER_WIDTH) -> str:
    """封面原图地址 → 带 CDN 缩放后缀（@<宽>w.jpg）的地址，等比不裁切。"""
    base = _https(str(pic).split("@", 1)[0])
    return f"{base}@{width}w.jpg"


def _image_headers() -> dict:
    """图床请求头：只给 UA + Referer，**不带 Cookie**（图床不需要登录态）。"""
    return {"User-Agent": _WEB_UA, "Referer": "https://www.bilibili.com/"}


def _text_only(payload: dict) -> list:
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]


@tool()
async def bili_cover(bvid: str) -> list:
    """
    看这个视频的封面（等比缩到 512px 宽）

    最便宜的一档"看一眼"：能看出风格、标题美术、大致题材，但看不出具体发生了什么。

    Args:
        bvid: 视频BV号，如"BV1uNk1YxEJQ"

    Returns:
        封面图 + 一句说明（标题、时长、图多大）。
        图能不能真被看见取决于当前模型是否支持图片输入；不支持时会被降级成文字。
    """
    _skip = _spend_guard(bvid, "bili_cover")
    if _skip: return _text_only({"skipped": True, "reason": json.loads(_skip)["reason"]})
    import aiohttp

    cred = load_credential()          # 封面是公开的，没登录也取得到
    try:
        v = video.Video(bvid=bvid, credential=cred)   # 格式不对时**构造时就抛**
        info = await v.get_info()
    except Exception as e:
        # ⚠️ 2026-10-23 实测两种失败：`62002 稿件不可见`（BV 不存在）
        #    和 `ArgsException`（格式不对，构造时就抛）。都收成 ok:false。
        return _text_only({"bvid": bvid, "ok": False, "error": f"取视频信息失败：{e}"})

    pic = str(info.get("pic") or "")
    if not pic:
        return _text_only({"bvid": bvid, "ok": False, "error": "这个视频没有封面地址"})

    url = _cover_url(pic)
    try:
        timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get(url, headers=_image_headers()) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                raw = await resp.read()
                mime = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
    except Exception as e:
        return _text_only({"bvid": bvid, "ok": False, "error": f"下载封面失败：{e}"})

    allowed = ("image/jpeg", "image/png", "image/webp", "image/gif")
    if mime not in allowed:
        return _text_only({"bvid": bvid, "ok": False, "error": f"封面不是可用的图片类型：{mime}"})
    if len(raw) > _MAX_IMAGE_BYTES:
        return _text_only({
            "bvid": bvid, "ok": False,
            "error": f"封面太大（{len(raw) // 1024}KB），没放进来",
        })

    return [
        TextContent(type="text", text=json.dumps({
            "bvid": bvid,
            "ok": True,
            "title": info.get("title"),
            "duration": info.get("duration"),
            "cover_kb": round(len(raw) / 1024, 1),
        }, ensure_ascii=False)),
        ImageContent(
            type="image",
            data=base64.b64encode(raw).decode("ascii"),
            mimeType=mime,
        ),
    ]


# ========== Tool 26: 看画面（画面帧） ==========
#
# 画面来自 B 站自带的故事板（x/player/videoshot），不解码视频、不用 ffmpeg。
# Video.get_video_snapshot() 有封装，但 pvideo 默认 True 会走老接口，必须传 False。
# 裁切用 Pillow（requirements 里的 qrcode[pil] 已经带进来）。

_FRAME_MAX = 6
_TILE_W_DEFAULT = 480
_TILE_H_DEFAULT = 270


def _snapshot_entries(data: dict, duration: float = 0.0) -> list:
    """把 videoshot 的 index 归一成 [(秒, 块序号), ...]。

    时间单位实测两种都出现过（秒 / 毫秒），只能靠和时长比较来判断：
    超过时长 1.5 倍才当毫秒。⚠️ 别再加"绝对值大于某个数就当毫秒"这类判据 ——
    6 小时视频的秒数（22163）会被误判成毫秒，三帧全塌到同一块、时间缩小 1000 倍。
    """
    raws = []
    for i, item in enumerate(data.get("index") or []):
        ts = item.get("timestamp") if isinstance(item, dict) else item
        try:
            raws.append((float(ts), i))
        except (TypeError, ValueError):
            continue
    if not raws:
        return []

    biggest = max(v for v, _ in raws)
    looks_ms = duration > 0 and biggest > duration * 1.5
    scale = 1000.0 if looks_ms else 1.0
    return [(v / scale, i) for v, i in raws]


async def _entries_from_pvdata(data: dict) -> list:
    """index 为空时的兜底：pvdata 指向一个大端 uint16 秒数数组，与 index 逐项相同。"""
    url = _https(data.get("pvdata") or "")
    if not url:
        return []
    try:
        raw = await _fetch_bytes(url, _image_headers())
    except Exception:
        return []
    if not raw or len(raw) % 2:
        return []
    count = len(raw) // 2
    if count > 20000:            # 明显不对，别乱解
        return []
    return [(float(sec), i) for i, sec in enumerate(struct.unpack(f">{count}H", raw))]


async def _fetch_bytes(url: str, headers: dict) -> bytes:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(_https(url), headers=headers) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            return await resp.read()


def _crop_tile(sheet: bytes, tile_index: int, tw: int, th: int) -> bytes:
    """从拼图里裁出第 tile_index 块，返回 jpeg 字节。"""
    import io

    from PIL import Image

    img = Image.open(io.BytesIO(sheet))
    cols = max(1, img.width // tw)
    rows = max(1, img.height // th)
    if tile_index >= cols * rows:
        raise RuntimeError(f"第 {tile_index} 块超出拼图（只有 {cols}×{rows}）")
    col, row = tile_index % cols, tile_index // cols
    tile = img.crop((col * tw, row * th, (col + 1) * tw, (row + 1) * th)).convert("RGB")
    buf = io.BytesIO()
    tile.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


@tool()
async def bili_frames(bvid: str, num: int = 3, at: list | None = None) -> list:
    """
    看这个视频里的画面（从 B 站自带的故事板里裁几帧）

    想看"它到底拍了什么"就用它。默认按时长均匀取 3 帧；
    想盯某个时刻（比如字幕里提到的那一段）就传 at（单位：秒），会取**最接近的那一块**。

    Args:
        bvid: 视频BV号，如"BV1uNk1YxEJQ"
        num: 取几帧，1-6，默认 3
        at: 指定时间点（秒）的列表；传了就以它为准，忽略 num

    Returns:
        若干张 480×270 的画面 + 一句说明（时长、实际取到的那一刻、哪几帧失败）。
        失败会写进 failed。**多P 视频的故事板通常只覆盖第 1P**，返回里会用
        covered_sec / pages 标明实际覆盖范围。图能否被看见取决于模型是否支持图片输入。
    """
    _skip = _spend_guard(bvid, "bili_frames")
    if _skip: return _text_only({"skipped": True, "reason": json.loads(_skip)["reason"]})
    cred = load_credential()          # 故事板不登录也能取
    try:
        v = video.Video(bvid=bvid, credential=cred)
        info = await v.get_info()
    except Exception as e:
        return _text_only({"bvid": bvid, "ok": False, "error": f"取视频信息失败：{e}"})
    duration = float(info.get("duration") or 0)
    pages = info.get("pages") or []
    cid = info.get("cid") or ((pages or [{}])[0].get("cid") or 0)
    if not cid:
        return _text_only({"bvid": bvid, "ok": False, "error": "拿不到 cid"})

    # 故事板只覆盖第 1P：目标时间点按"实际覆盖的长度"算，别落到没采样的 P2 上
    covered = float(pages[0].get("duration") or duration) if pages else duration
    covered = covered or duration

    # index 会偶发返回空（实测约 25%）：先用 pvdata 兜底，两个都空才重试
    snap = {}
    entries = []
    last_err = None
    for attempt in range(2):
        try:
            snap = await v.get_video_snapshot(cid=cid, json_index=True, pvideo=False) or {}
            last_err = None
        except Exception as e:
            snap, last_err = {}, e
        entries = _snapshot_entries(snap, covered)
        if not entries:
            entries = await _entries_from_pvdata(snap)
        if entries and (snap.get("image") or []):
            break
        if attempt < 1:
            await asyncio.sleep(1.0)

    sheets = snap.get("image") or []
    if not entries or not sheets:
        err = f"（最后一次错误：{last_err}）" if last_err is not None else ""
        return _text_only({
            "bvid": bvid, "ok": False,
            "error": f"取不到画面快照（试了 2 次）{err}",
        })

    # 覆盖长度以**故事板实测到的那一刻**为准（比 P1 的标称时长保守，通常短 1–10%）
    story_max = max((e[0] for e in entries), default=0.0)
    if story_max > 0:
        covered = min(covered, story_max)

    # 目标时间点：传了 at 就用它；否则按"覆盖长度"均分
    if at:
        targets = [min(max(0.0, float(t)), max(0.0, covered - 0.1)) for t in at][:_FRAME_MAX]
    else:
        n = max(1, min(int(num or 3), _FRAME_MAX))
        targets = [covered * (i + 1) / (n + 1) for i in range(n)]

    picked = []
    for t in targets:
        ts, tile = min(entries, key=lambda e: abs(e[0] - t))
        picked.append((round(t, 1), round(ts, 1), tile))

    tw = int(snap.get("img_x_size") or _TILE_W_DEFAULT)
    th = int(snap.get("img_y_size") or _TILE_H_DEFAULT)
    headers = _image_headers()

    cache = {}

    async def get_sheet(no: int) -> bytes:
        if no not in cache:
            if no >= len(sheets):
                raise RuntimeError(f"拼图 {no} 不存在（共 {len(sheets)} 张）")
            cache[no] = await _fetch_bytes(str(sheets[no]), headers)
        return cache[no]

    # 每张拼图装几块要等第一张下来才知道（列数 = 宽 // 块宽）
    blocks, frames, failed = [], [], []
    cap = None
    for i, (want, got, tile) in enumerate(picked):
        try:
            if cap is None:
                first = await get_sheet(0)
                import io

                from PIL import Image

                im = Image.open(io.BytesIO(first))
                cap = max(1, (im.width // tw) * (im.height // th))
            sheet_no, pos = tile // cap, tile % cap
            raw = _crop_tile(await get_sheet(sheet_no), pos, tw, th)
            if len(raw) > _MAX_IMAGE_BYTES:
                raise RuntimeError(f"这一帧太大（{len(raw) // 1024}KB）")
            blocks.append(ImageContent(
                type="image",
                data=base64.b64encode(raw).decode("ascii"),
                mimeType="image/jpeg",
            ))
            frames.append({"index": i, "want_sec": want, "got_sec": got,
                           "kb": round(len(raw) / 1024, 1)})
        except Exception as e:
            failed.append({"index": i, "want_sec": want, "got_sec": got, "reason": str(e)})

    if not blocks:
        return _text_only({
            "bvid": bvid, "ok": False,
            "error": "一帧都没取到", "failed": failed,
        })

    return [
        TextContent(type="text", text=json.dumps({
            "bvid": bvid,
            "ok": True,
            "title": info.get("title"),
            "duration": duration,
            "covered_sec": round(covered, 1),
            "pages": max(1, len(pages)),
            "tile": f"{tw}x{th}",
            "frames": frames,
            "failed": failed,        # 空列表 = 全成
            "note": "want_sec 是想要的时刻，got_sec 是实际取到的那一块（故事板按固定间隔切）；"
                    "多P 视频只覆盖第 1P，看 covered_sec",
        }, ensure_ascii=False)),
        *blocks,
    ]


# ========== Tool: 首页推荐流（不填关键词时用它，替代固定关键词搜索） ==========
# ⭐ 为什么要它（2026-10-23 主人拍板）：
#    以前不填关键词就用内置那几组（DeepSeek Harness / DSH 插件 …）⇒ **所有装了插件的人刷的是同一批视频**
#    ⇒ 相关视频的评论区必然堆成一片"同款插件在互相报到" ✗
#    推荐流按各自账号画像推，天然散开 ✓ —— 这是结构性解法，比"每轮少发几条"靠谱得多。
#
# ⚠️ 它需要登录凭证（匿名也能拿到一部分，但带凭证才是"这个账号的推荐"），
#    所以这里用 load_credential()；拿不到就退成匿名（仍然能用，只是不那么"散"）。
@tool()
async def bili_recommend(ps: int = 20) -> str:
    """
    获取「首页推荐流」的视频（按当前登录账号的画像）

    Args:
        ps: 返回几条，默认 20，最多 40

    Returns:
        JSON 格式的视频列表，字段与 bili_search 对齐（bvid / title / author / play / danmaku / duration…）
    """
    await _throttle()
    denied = _guard("bili_recommend")
    if denied:
        return json.dumps({"ok": False, "error": denied}, ensure_ascii=False)

    cred = None
    try:
        cred = load_credential()
    except Exception:
        cred = None

    try:
        data = await homepage.get_videos(credential=cred)
    except Exception as e:  # noqa: BLE001 - 统一收成 ok:false，别把原始异常甩给模型
        return json.dumps({"ok": False, "error": f"取推荐流失败：{e}"}, ensure_ascii=False)

    items = []
    if isinstance(data, dict):
        items = data.get("item") or data.get("data") or []
    elif isinstance(data, list):
        items = data

    videos = []
    for it in items[: max(1, min(int(ps), 40))]:
        if not isinstance(it, dict):
            continue
        # 只留视频（推荐流里会混进直播 / 番剧 / 广告卡片）
        if it.get("goto") and it.get("goto") != "av":
            continue
        if not it.get("bvid"):
            continue
        owner = it.get("owner") or {}
        stat = it.get("stat") or {}
        dur = it.get("duration")
        videos.append({
            "bvid": it.get("bvid", ""),
            "title": str(it.get("title", "")).strip(),
            "author": owner.get("name", ""),
            "play": stat.get("view", 0),
            "danmaku": stat.get("danmaku", 0),
            "like": stat.get("like", 0),
            "duration": f"{int(dur) // 60}:{int(dur) % 60:02d}" if isinstance(dur, (int, float)) else str(dur or ""),
            "pubdate": it.get("pubdate", 0),
            "reason": (it.get("rcmd_reason") or {}).get("content", "") if isinstance(it.get("rcmd_reason"), dict) else "",
        })

    return json.dumps({
        "ok": True,
        "source": "recommend",
        "count": len(videos),
        "videos": videos,
    }, ensure_ascii=False)


# ========== 启动 ==========

if __name__ == "__main__":
    mcp.run(transport="stdio")