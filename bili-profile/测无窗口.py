# -*- coding: utf-8 -*-
"""「任何时候都不要弹出控制台窗口」—— 静态检查。

使用者的硬要求（2026-12-17）。这件事**不能靠自觉**：少写一个 `creationflags`，
控制台窗口就会在某个角落闪一下 —— 而且只在「父进程自己没有控制台」时才会闪
（pythonw / CREATE_NO_WINDOW 起的进程），平时在终端里跑根本看不出来。

所以这里用 AST 把四个常驻脚本扫一遍：

  · `subprocess.run / Popen / call / check_output / check_call` —— 必须带 creationflags
  · `asyncio.create_subprocess_exec / shell` —— 也必须带
  · `os.system` / `os.popen` —— 根本没有关窗的办法 ⇒ 一律不许出现

唯一豁免：托盘里那个「打开命令行窗口」按钮（`open_terminal`）——
它是**使用者自己点**的，CREATE_NEW_CONSOLE 正是他想要的。

另外检查 `.vbs` 启动器：wscript 出错会弹**模态对话框**，所以每个都得有
`On Error Resume Next`，并且 `Run` 的窗口样式必须是 0（隐藏）。
"""
import ast
import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
TARGETS = [
    REPO / "bili-profile" / "私信控制台.py",
    REPO / "bili-profile" / "托盘控制台.py",
    REPO / "bili-profile" / "自启动.py",
    REPO / "patches" / "mcp_server" / "patched.py",
]

# (文件名, 函数名) —— 允许不带 creationflags 的地方，并说明为什么
ALLOW = {
    ("托盘控制台.py", "open_terminal"),      # 「打开命令行窗口」按钮：用户主动点的
}

SPAWN_FUNCS = {"run", "Popen", "call", "check_output", "check_call"}
ASYNC_SPAWN = {"create_subprocess_exec", "create_subprocess_shell"}
FORBIDDEN = {"system", "popen"}             # os.system / os.popen：没法关窗

ok = fail = 0


def eq(name, got, want):
    global ok, fail
    good = got == want
    ok, fail = (ok + 1, fail) if good else (ok, fail + 1)
    print(("✓ " if good else "✗ ") + name + ("" if good else f"\n    got  {got!r}\n    want {want!r}"))


class Scanner(ast.NodeVisitor):
    def __init__(self, path):
        self.path = path
        self.stack = []          # 当前所处的函数名
        self.bare = []           # 缺 creationflags 的
        self.bad_os = []         # os.system / os.popen

    def visit_FunctionDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def _fn(self):
        return self.stack[-1] if self.stack else "<module>"

    def visit_Call(self, node):
        f = node.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            obj, name = f.value.id, f.attr
            if obj == "subprocess" and name in SPAWN_FUNCS:
                self._check(node, "subprocess." + name)
            elif obj == "asyncio" and name in ASYNC_SPAWN:
                self._check(node, "asyncio." + name)
            elif obj == "os" and name in FORBIDDEN:
                self.bad_os.append((node.lineno, f"os.{name}", self._fn()))
        self.generic_visit(node)

    def _check(self, node, label):
        has = any(k.arg == "creationflags" for k in node.keywords)
        if not has and (self.path.name, self._fn()) not in ALLOW:
            self.bare.append((node.lineno, label, self._fn()))


print("=== 1. 常驻脚本里每一处起进程都要关窗 ===")
total_bare = 0
total_bad_os = 0
total_checked = 0
for p in TARGETS:
    if not p.exists():
        eq(f"{p.name} 存在", False, True)
        continue
    tree = ast.parse(p.read_text(encoding="utf-8"))
    sc = Scanner(p)
    sc.visit(tree)
    total_bare += len(sc.bare)
    total_bad_os += len(sc.bad_os)
    total_checked += sum(
        1 for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and isinstance(n.func.value, ast.Name)
        and ((n.func.value.id == "subprocess" and n.func.attr in SPAWN_FUNCS)
             or (n.func.value.id == "asyncio" and n.func.attr in ASYNC_SPAWN)))
    for lineno, label, fn in sc.bare:
        print(f"    ✗ {p.name}:{lineno}  {label}() 在 {fn}() 里没带 creationflags")
    for lineno, label, fn in sc.bad_os:
        print(f"    ✗ {p.name}:{lineno}  {label}() 在 {fn}() 里 —— 这个没法关窗，必须换掉")

eq("四处脚本都没有裸 spawn", total_bare, 0)
eq("没有 os.system / os.popen", total_bad_os, 0)
eq("确实扫到了要看的调用（不是空文件）", total_checked >= 10, True)

print("\n=== 2. .vbs 启动器：不弹错误框 + 真隐藏 ===")
VBS = [
    (REPO / "patches" / "launcher" / "启动控制台.vbs.tpl", "utf-8"),
    (REPO / "bili-profile" / "console-launch.example.vbs", "utf-8"),
    (REPO / "bili-profile" / "console-launch.vbs", "utf-16-le"),
]
for p, enc in VBS:
    if not p.exists():
        print(f"    · {p.name} 不存在（本机没生成过，跳过）")
        continue
    raw = p.read_bytes()
    text = raw[2:].decode(enc) if raw.startswith(b"\xff\xfe") else raw.decode(enc)
    body = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("'")]
    eq(f"{p.name} 有 On Error Resume Next", any("On Error Resume Next" in ln for ln in body), True)
    runs = [ln for ln in body if "sh.Run" in ln]
    eq(f"{p.name} 确实调了 sh.Run", bool(runs), True)
    eq(f"{p.name} Run 的窗口样式是 0（隐藏）", all(", 0," in r for r in runs), True)

print(f"\n通过 {ok} · 失败 {fail}")
sys.exit(1 if fail else 0)
