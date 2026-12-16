# -*- coding: utf-8 -*-
"""开机（登录）自启动 —— 让托盘控制台在登录后自己起来。

    python bili-profile/自启动.py --status      # 看现在装没装、托盘在不在跑
    python bili-profile/自启动.py --install     # 装（默认登录后 30 秒）
    python bili-profile/自启动.py --install --delay 0
    python bili-profile/自启动.py --uninstall   # 卸

为什么只管**托盘**：
    私信扫描那条链（`console-launch.vbs` ← 计划任务 `DSH-BiliScoring`）是「每分钟重复」
    的触发器，重启之后 Windows 会自己续上，本来就不用管。
    缺的是托盘 —— 它是唯一能看到状态、能重启宿主、能点按钮的那个界面。
    没有它，重启之后系统照跑，但你眼前什么都没有。

两种装法（先试第一种，失败自动退第二种）：
  ① 计划任务 `DSH-BiliTray`：登录时触发 + 可延迟，能 `schtasks /query` 查，和现有的
     `DSH-BiliScoring` 是同一套东西。
  ② 启动文件夹快捷方式：不需要任何权限，用户自己能看见、能删。
     `schtasks` 被策略挡住（公司机常见）时走这条。

⚠️ 都指向 `启动控制台.vbs`，不是直接指 python —— 这个 venv 的 pythonw.exe 也是
   console 子系统，直接起必带黑框（见 patches/launcher/启动控制台.vbs.tpl 的注释）。
"""
import ctypes
import json
import os
import pathlib
import subprocess
import sys

TASK = "DSH-BiliTray"
REPO = pathlib.Path(__file__).resolve().parent.parent
PROFILE = REPO / "bili-profile"
VBS = PROFILE / "启动控制台.vbs"
TPL = REPO / "patches" / "launcher" / "启动控制台.vbs.tpl"
DUTY = pathlib.Path(os.environ.get("BILI_DUTY_HOME") or (pathlib.Path.home() / ".dsh" / "bili-duty"))
PYW = DUTY / ".venv" / "Scripts" / "pythonw.exe"
SCRIPT = PROFILE / "托盘控制台.py"
TRAY_PID = DUTY / "tray.pid"


def startup_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get("APPDATA") or (pathlib.Path.home() / "AppData" / "Roaming")) \
        / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def shortcut_path() -> pathlib.Path:
    return startup_dir() / "刷B站控制台.lnk"


# ── 小工具 ────────────────────────────────────────────────────────────────
def _pid_alive(pid: int) -> bool:
    """Windows 上判断进程活着。

    ⚠️ 别用 `os.kill(pid, 0)` —— 在 Windows 上它是 TerminateProcess，会把进程**杀掉**。
       这里用 OpenProcess + GetExitCodeProcess（项目里反复踩过这个坑）。
    """
    if pid <= 0:
        return False
    PROCESS_QUERY_LIMITED = 0x1000
    STILL_ACTIVE = 259
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED, False, pid)
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def tray_pid() -> int:
    """读托盘记下的 pid。

    ⚠️ `托盘控制台.py` 的 `mark_instance()` 写的是**裸 pid 字符串**（`write_text(str(os.getpid()))`），
       不是 JSON —— 第一版按 JSON 解析，结果永远读成 0，状态里就误报「托盘不在跑」。
    """
    try:
        raw = TRAY_PID.read_text(encoding="utf-8").strip()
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


def task_exists() -> bool:
    r = subprocess.run(["schtasks", "/query", "/tn", TASK],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.returncode == 0


def ensure_launcher() -> bool:
    """没有启动器就从模板生成一份（和 patches/应用补丁.py 的 write_launcher 同一套格式）。"""
    if VBS.exists():
        return True
    if not TPL.exists():
        print(f"  ✗ 找不到模板 {TPL}")
        return False
    if not PYW.exists():
        print(f"  ✗ 找不到 {PYW} —— 先在插件设置里跑一次 bili_setup 建 venv")
        return False
    text = (TPL.read_text(encoding="utf-8")
            .replace("@PYTHONW@", str(PYW))
            .replace("@SCRIPT@", str(SCRIPT)))
    VBS.write_bytes(b"\xff\xfe" + text.replace("\n", "\r\n").encode("utf-16-le"))
    print(f"  ✓ 已生成启动器 {VBS.name}（UTF-16 LE）")
    return True


# ── 装 / 卸 ───────────────────────────────────────────────────────────────
def install(delay_sec: int) -> int:
    print("=== 装开机自启动 ===")
    if not ensure_launcher():
        return 1
    if not SCRIPT.exists():
        print(f"  ✗ 找不到 {SCRIPT}")
        return 1

    action = f'wscript.exe "{VBS}"'
    # ⚠️ schtasks 的 /delay 是 **mmmm:ss**（分钟:秒），不是 hh:mm:ss。
    #    写成三段会被拒：ERROR: Invalid /DELAY value。
    delay = f"{delay_sec // 60:04d}:{delay_sec % 60:02d}"
    r = subprocess.run(
        ["schtasks", "/create", "/tn", TASK, "/tr", action,
         "/sc", "ONLOGON", "/delay", delay, "/f"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")

    if r.returncode == 0 and task_exists():
        print(f"  ✓ 已建计划任务 {TASK}（登录后延迟 {delay_sec} 秒）")
        print(f"    动作：{action}")
        # 顺手把启动文件夹里的旧快捷方式清掉，免得两份一起起（单实例会挡住，但没必要）
        if shortcut_path().exists():
            shortcut_path().unlink(missing_ok=True)
            print("  · 已移除启动文件夹里的旧快捷方式（避免重复）")
        print("\n  查看： schtasks /query /tn %s /fo LIST /v" % TASK)
        return 0

    print(f"  ! schtasks 没成（退出码 {r.returncode}）")
    detail = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()
    if detail:
        print("    " + detail[0][:160])
    print("  → 退回启动文件夹快捷方式")

    if not make_shortcut():
        return 1
    print(f"  ✓ 已放快捷方式：{shortcut_path()}")
    print("    （在「启动」文件夹里，用户自己就能看见、能删）")
    return 0


def make_shortcut() -> bool:
    """用 WScript.Shell COM 建 .lnk（pywin32 在这个 venv 里，但尽量不依赖它）。"""
    startup_dir().mkdir(parents=True, exist_ok=True)
    target = shortcut_path()
    try:
        import win32com.client  # noqa: F401  —— venv 里有 pywin32
        shell = win32com.client.Dispatch("WScript.Shell")
        lnk = shell.CreateShortCut(str(target))
        lnk.TargetPath = str(pathlib.Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "wscript.exe")
        lnk.Arguments = f'"{VBS}"'
        lnk.WorkingDirectory = str(PROFILE)
        lnk.WindowStyle = 7          # 最小化；真正隐藏靠 vbs 里的 Run(...,0,...)
        lnk.Description = "刷B站控制台（开机自启动）"
        lnk.Save()
        return target.exists()
    except Exception as e:
        print(f"  ✗ 建快捷方式失败：{e}")
        return False


def uninstall() -> int:
    print("=== 卸开机自启动 ===")
    n = 0
    if task_exists():
        r = subprocess.run(["schtasks", "/delete", "/tn", TASK, "/f"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode == 0:
            print(f"  ✓ 已删除计划任务 {TASK}")
            n += 1
        else:
            print(f"  ✗ 删任务失败：{(r.stderr or r.stdout or '').strip()[:160]}")
    if shortcut_path().exists():
        shortcut_path().unlink(missing_ok=True)
        print(f"  ✓ 已删除启动快捷方式")
        n += 1
    if not n:
        print("  本来就没装，什么都没做")
    print("\n  注意：这只关掉「自动起」；正在跑的托盘没动 —— 要关请右键托盘图标退出。")
    return 0


# ── 状态 ─────────────────────────────────────────────────────────────────
def status() -> int:
    print("=== 开机自启动状态 ===")
    has_task = task_exists()
    print(f"  计划任务 {TASK}：{'已装' if has_task else '没装'}")
    if has_task:
        r = subprocess.run(["schtasks", "/query", "/tn", TASK, "/fo", "LIST"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        for ln in (r.stdout or "").splitlines():
            s = ln.strip()
            if s.startswith(("Task To Run", "Status", "Next Run Time", "下次运行时间")):
                print(f"    {s}")
    print(f"  启动文件夹快捷方式：{'有' if shortcut_path().exists() else '没有'}")
    print(f"  启动器 {VBS.name}：{'在' if VBS.exists() else '不在'}")
    if not VBS.exists():
        print(f"    → 跑一次 --install 会从模板生成")

    pid = tray_pid()
    alive = _pid_alive(pid)
    print(f"  托盘进程：{'在跑 pid ' + str(pid) if alive else ('不在跑（tray.pid 记着 ' + str(pid) + '，进程已退出）' if pid else '不在跑（没有 tray.pid）')}")

    r = subprocess.run(["schtasks", "/query", "/tn", "DSH-BiliScoring"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    print(f"  私信扫描任务 DSH-BiliScoring：{'在（每分钟）' if r.returncode == 0 else '没有！私信不会自己扫'}")

    if not (has_task or shortcut_path().exists()):
        print("\n  结论：重启之后托盘**不会**自己起来 —— 跑 --install 装上。")
        return 1
    print("\n  结论：重启之后托盘会自己起来。")
    return 0


def main() -> int:
    a = sys.argv[1:]
    if "--uninstall" in a:
        return uninstall()
    if "--install" in a:
        delay = 30
        if "--delay" in a:
            i = a.index("--delay")
            if i + 1 < len(a):
                try:
                    delay = max(0, min(600, int(a[i + 1])))
                except ValueError:
                    pass
        return install(delay)
    return status()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"出错：{e}")
        sys.exit(1)
