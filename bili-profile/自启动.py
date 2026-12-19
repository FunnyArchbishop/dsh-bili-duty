# -*- coding: utf-8 -*-
"""开机（登录）自启动 —— 让**托盘**和**私信扫描守护进程**在登录后自己起来。

    python bili-profile/自启动.py --status      # 看两样都装没装、在不在跑
    python bili-profile/自启动.py --install     # 装
    python bili-profile/自启动.py --start       # 现在就起（不用等重启）
    python bili-profile/自启动.py --stop        # 停掉守护进程（托盘请右键退出）
    python bili-profile/自启动.py --uninstall   # 卸

两样东西（2026-12-16 起）：

  托盘控制台        状态窗口 + 启停 DSH 宿主 + 立刻扫一次。
                    它是唯一能看到状态、能点按钮的界面。

  私信扫描守护进程  常驻后台，每 15 秒扫一次私信，**和托盘在不在无关**
                    （`私信控制台.py --daemon`）。
                    以前扫描靠「托盘里每 15 秒调一次」+「计划任务每分钟起一个新进程」，
                    托盘一关就只剩 1 分钟一跳，而且每分钟都要重新 import、重新抢锁。
                    现在守护进程活着时：
                      · 计划任务 DSH-BiliScoring 那一跳**立刻退出**（自动退化成看门狗）
                      · 托盘的 Poller 也跳过自己的进程内扫描
                    守护进程一死，两处自动回到老行为，不会留空档。

两种装法：先试计划任务（登录触发 + 30 秒延迟，能 `schtasks /query` 查），
被拒就退回**启动文件夹快捷方式**。这台机器上 `schtasks /create /sc ONLOGON` 回
`Access is denied`（建登录任务要提权），所以实际走的是快捷方式 —— 两种都在
`--status` 里如实显示。

⚠️ 两个快捷方式都指向 `wscript "…vbs"`，不是直接指 python ——
   这个 venv 的 pythonw.exe 也是 console 子系统，直接起必带黑框
   （见 patches/launcher/启动控制台.vbs.tpl 的注释）。
"""
import ctypes
import json
import os
import pathlib
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
PROFILE = REPO / "bili-profile"
TPL = REPO / "patches" / "launcher" / "启动控制台.vbs.tpl"
DUTY = pathlib.Path(os.environ.get("BILI_DUTY_HOME") or (pathlib.Path.home() / ".dsh" / "bili-duty"))
PYW = DUTY / ".venv" / "Scripts" / "pythonw.exe"

# ⚠️ 2026-12-17：使用者的硬要求 —— **任何时候都不要弹出控制台窗口**。
#    这个脚本通常是在终端里跑的（子进程继承那个控制台，不会开新窗口），
#    但它也可能被 pythonw / 计划任务调起（那时没有控制台可继承）⇒ 一律显式关窗。
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
WSCRIPT = pathlib.Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "wscript.exe"

# 两样东西的清单。`pid_file` 是各自记自己 pid 的位置（内容都是**裸 pid 字符串**）
ITEMS = [
    {
        "key": "tray",
        "title": "托盘控制台（状态窗口 / 启停宿主）",
        "vbs": PROFILE / "启动控制台.vbs",
        "tpl": TPL,                       # 有模板就用模板（和 patches/应用补丁.py 一致）
        "script": PROFILE / "托盘控制台.py",
        "args": [],
        "lnk": "刷B站控制台.lnk",
        "task": "DSH-BiliTray",
        "pid_file": DUTY / "tray.pid",
    },
    {
        "key": "daemon",
        "title": "私信扫描守护进程（常驻后台，每 15 秒一扫）",
        "vbs": PROFILE / "控制台守护.vbs",
        "tpl": None,                      # 没有模板 ⇒ 现场生成
        "script": PROFILE / "私信控制台.py",
        "args": ["--daemon"],
        "lnk": "刷B站扫描守护.lnk",
        "task": "DSH-BiliConsole",
        "pid_file": DUTY / "console-daemon.pid",
    },
]


def startup_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get("APPDATA") or (pathlib.Path.home() / "AppData" / "Roaming")) \
        / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def lnk_path(item) -> pathlib.Path:
    return startup_dir() / item["lnk"]


# ── 小工具 ────────────────────────────────────────────────────────────────
def _pid_alive(pid: int) -> bool:
    """⚠️ 别用 os.kill(pid, 0) —— 在 Windows 上它是 TerminateProcess，会把进程杀掉。"""
    if pid <= 0:
        return False
    try:
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def item_pid(item) -> int:
    """读它记下的 pid。

    ⚠️ 两个 pid 文件里都是**裸 pid 字符串**（`write_text(str(os.getpid()))`），
       不是 JSON —— 第一版按 JSON 解析，结果永远读成 0，状态里误报「不在跑」。
    """
    p = pathlib.Path(item["pid_file"])
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except Exception:
        return 0
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        pass
    try:                                  # 兼容写成 JSON 的版本
        d = json.loads(raw)
        for k in ("pid", "Pid", "PID"):
            v = int(d.get(k) or 0)
            if v:
                return v
    except Exception:
        pass
    return 0


def item_alive(item) -> bool:
    return _pid_alive(item_pid(item))


def _run_out(cmd):
    """跑一条命令，返回 (退出码, 输出文本)；一律关窗。

    ⚠️ schtasks / taskkill 的中文报错是**系统代码页（GBK）**，按 utf-8 解会变成
       `����: �ܾ����ʡ�` 这种乱码 —— 所以先试 utf-8 再退 GBK。
    """
    r = subprocess.run(cmd, capture_output=True, creationflags=CREATE_NO_WINDOW)

    def dec(b: bytes) -> str:
        for enc in ("utf-8", "gbk"):
            try:
                return b.decode(enc)
            except Exception:
                continue
        return b.decode("utf-8", "replace")

    return r.returncode, (dec(r.stdout or b"") + dec(r.stderr or b""))


def task_exists(name: str) -> bool:
    if not name:
        return False
    rc, _ = _run_out(["schtasks", "/query", "/tn", name])
    return rc == 0


# ── 启动器 .vbs ───────────────────────────────────────────────────────────
def _write_vbs(path: pathlib.Path, text: str) -> None:
    """UTF-16 LE + BOM：wscript 按 ANSI 读 UTF-8 会把中文路径弄坏。"""
    path.write_bytes(b"\xff\xfe" + text.replace("\n", "\r\n").encode("utf-16-le"))


def _inline_vbs(item) -> str:
    args = "".join(" " + a for a in item["args"])
    return (
        f"' 刷B站 · {item['title']}（静默启动器）\n"
        "' 由 bili-profile/自启动.py 生成，和 启动控制台.vbs 同一个路子：\n"
        "' 这个 venv 的 pythonw.exe 也是 console 子系统，直接起必带黑框 ⇒\n"
        "' 只有 wscript 的 Run(cmd, 0, False) 才真不给窗口。\n"
        "' On Error Resume Next：wscript 出错会弹模态对话框，这里一律吞掉 ——\n"
        "' 宁可不启动，也绝不弹窗（起没起来用 自启动.py --status 看）。\n"
        "Option Explicit\n"
        "On Error Resume Next\n"
        "Dim sh\n"
        'Set sh = CreateObject("WScript.Shell")\n'
        f'sh.Run """" & "{PYW}" & """ """ & "{item["script"]}" & """{args}", 0, False\n'
    )


def ensure_vbs(item) -> bool:
    """没有启动器就生成一份。"""
    p = pathlib.Path(item["vbs"])
    if p.exists():
        return True
    if not pathlib.Path(item["script"]).exists():
        print(f"  ✗ 找不到脚本 {item['script']}")
        return False
    if not PYW.exists():
        print(f"  ✗ 找不到 {PYW} —— 先在插件设置里跑一次 bili_setup 建 venv")
        return False
    tpl = item.get("tpl")
    if tpl and pathlib.Path(tpl).exists():
        text = (pathlib.Path(tpl).read_text(encoding="utf-8")
                .replace("@PYTHONW@", str(PYW))
                .replace("@SCRIPT@", str(item["script"])))
    else:
        text = _inline_vbs(item)
    _write_vbs(p, text)
    print(f"  ✓ 已生成启动器 {p.name}（UTF-16 LE）")
    return True


def make_shortcut(item) -> bool:
    """用 WScript.Shell COM 建 .lnk（pywin32 在这个 venv 里）。"""
    startup_dir().mkdir(parents=True, exist_ok=True)
    target = lnk_path(item)
    try:
        import win32com.client
        shell = win32com.client.Dispatch("WScript.Shell")
        lnk = shell.CreateShortCut(str(target))
        lnk.TargetPath = str(WSCRIPT)
        lnk.Arguments = f'"{item["vbs"]}"'
        lnk.WorkingDirectory = str(PROFILE)
        lnk.WindowStyle = 7          # 最小化；真正隐藏靠 vbs 里的 Run(...,0,...)
        lnk.Description = f"{item['title']}（开机自启动）"
        lnk.Save()
        return target.exists()
    except Exception as e:
        print(f"  ✗ 建快捷方式失败：{e}")
        return False


# ── 装 / 卸 ───────────────────────────────────────────────────────────────
def install() -> int:
    print("=== 装开机自启动 ===")
    bad = 0
    for item in ITEMS:
        print(f"\n[{item['key']}] {item['title']}")
        if not ensure_vbs(item):
            bad += 1
            continue
        # 先试计划任务（登录触发）；被拒就退回启动文件夹快捷方式
        rc, out = _run_out(
            ["schtasks", "/create", "/tn", item["task"], "/tr",
             f'wscript.exe "{item["vbs"]}"', "/sc", "ONLOGON", "/delay", "0000:30", "/f"])
        if rc == 0 and task_exists(item["task"]):
            print(f"  ✓ 已建计划任务 {item['task']}（登录后延迟 30 秒）")
            if lnk_path(item).exists():          # 别两份一起起
                lnk_path(item).unlink(missing_ok=True)
                print("  · 已移除启动文件夹里的旧快捷方式（避免重复）")
            continue
        detail = [ln.strip() for ln in out.strip().splitlines() if ln.strip()]
        why = detail[0][:80] if detail else f"退出码 {rc}"
        print(f"  ! schtasks 没成（{why}）→ 退回启动文件夹快捷方式")
        if make_shortcut(item):
            print(f"  ✓ 已放快捷方式：{lnk_path(item)}")
        else:
            bad += 1

    print("\n" + ("全部就绪。" if not bad else f"有 {bad} 项没装成，看上面。"))
    print("想让它们现在就起来（不用等重启）： python bili-profile/自启动.py --start")
    return 0 if not bad else 1


def uninstall() -> int:
    print("=== 卸开机自启动 ===")
    n = 0
    for item in ITEMS:
        if task_exists(item["task"]):
            rc, out = _run_out(["schtasks", "/delete", "/tn", item["task"], "/f"])
            if rc == 0:
                print(f"  ✓ 已删计划任务 {item['task']}")
                n += 1
            else:
                print(f"  ✗ 删任务 {item['task']} 失败：{out.strip()[:120]}")
        if lnk_path(item).exists():
            lnk_path(item).unlink(missing_ok=True)
            print(f"  ✓ 已删快捷方式 {item['lnk']}")
            n += 1
    if not n:
        print("  本来就没装，什么都没做")
    print("\n  注意：这只关掉「自动起」；正在跑的进程没动 ——"
          "\n  守护进程用 --stop 停，托盘请右键图标退出。")
    return 0


# ── 立即起停 ─────────────────────────────────────────────────────────────
def start() -> int:
    print("=== 现在就起 ===")
    for item in ITEMS:
        if item_alive(item):
            print(f"  · {item['key']} 已经在跑（pid {item_pid(item)}）")
            continue
        if not ensure_vbs(item):
            continue
        subprocess.Popen([str(WSCRIPT), str(item["vbs"])],
                         creationflags=0x00000008 | CREATE_NO_WINDOW)   # DETACHED | 别弹窗
        print(f"  ✓ 已拉起 {item['key']}（{item['vbs'].name}）")
    import time as _t
    _t.sleep(5)
    for item in ITEMS:
        print(f"    {item['key']}: "
              f"{'在跑 pid ' + str(item_pid(item)) if item_alive(item) else '没起来（看 console.log）'}")
    return 0


def stop() -> int:
    print("=== 停掉守护进程 ===")
    item = ITEMS[1]
    pid = item_pid(item)
    if not _pid_alive(pid):
        print("  守护进程本来就没在跑")
        return 0
    subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace",
                   creationflags=CREATE_NO_WINDOW)
    import time as _t
    _t.sleep(1)
    print(f"  {'✓ 已停 pid ' + str(pid) if not _pid_alive(pid) else '✗ 没停掉（手动 taskkill）'}")
    print("  托盘不在 --stop 范围里 —— 请右键托盘图标退出。")
    return 0


# ── 状态 ─────────────────────────────────────────────────────────────────
def status() -> int:
    print("=== 开机自启动状态 ===")
    ok_count = 0
    for item in ITEMS:
        has_task = task_exists(item["task"])
        has_lnk = lnk_path(item).exists()
        vbs_ok = pathlib.Path(item["vbs"]).exists()
        pid = item_pid(item)
        alive = _pid_alive(pid)
        print(f"\n[{item['key']}] {item['title']}")
        where = (f"计划任务 {item['task']}" if has_task
                 else ("启动文件夹快捷方式" if has_lnk else "没装"))
        print(f"  开机自启：{where}")
        print(f"  启动器 {pathlib.Path(item['vbs']).name}：{'在' if vbs_ok else '不在（--install 会生成）'}")
        if alive:
            print(f"  进程：在跑 pid {pid}")
        elif pid:
            print(f"  进程：不在跑（pid 文件记着 {pid}，进程已退出）")
        else:
            print("  进程：不在跑")
        if has_task or has_lnk:
            ok_count += 1

    wd = task_exists("DSH-BiliScoring")
    print(f"\n[看门狗] 计划任务 DSH-BiliScoring："
          f"{'在（每分钟）—— 守护进程活着时它会自动跳过' if wd else '没有'}")

    if ok_count == len(ITEMS):
        print("\n结论：重启之后托盘和守护进程都会自己起来。")
        if not item_alive(ITEMS[1]):
            print("      现在守护进程没在跑 —— 跑 --start 马上起，不用等重启。")
        return 0
    print(f"\n结论：{len(ITEMS) - ok_count} 项没装 —— 跑 --install 装上。")
    return 1


def main() -> int:
    a = sys.argv[1:]
    if "--uninstall" in a:
        return uninstall()
    if "--install" in a:
        return install()
    if "--start" in a:
        return start()
    if "--stop" in a:
        return stop()
    return status()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"出错：{e}")
        sys.exit(1)
