"""联动本机行情终端（同花顺 / 通达信 / 大智慧 / 东方财富）。

思路：这几家 PC 端都有一个全局「代码输入」行为——前台窗口收到数字键就会在
输入框里累积代码，回车即跳到该股。所以这里只做四件事：

1. 用 Win32 枚举顶层窗口，按进程可执行文件名识别已运行的终端；
2. 没找到时按「常见安装路径 + 注册表」尝试拉起终端，再轮询等待窗口出现；
3. 把目标窗口调到前台（SwitchToThisWindow 无视前台锁），并核对是否真的到了前台；
4. 用 SendInput 逐位发送数字键 + 回车（必须带扫描码，keybd_event 的 scan=0 同花顺不认）。

不注入进程、不读写对方内存，也不依赖任何私有协议；对方没装就返回明确文案，
由前端提示用户。非 Windows 平台直接返回 not_supported。
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

# 终端进程名 -> 展示名。顺序即优先级（同花顺在前，用户主用）
_TERMINALS: tuple[tuple[str, str], ...] = (
    ("hexin.exe", "同花顺"),
    ("ths.exe", "同花顺"),
    ("hevo.exe", "同花顺"),
    ("tdxw.exe", "通达信"),
    ("tdxw9.exe", "通达信"),
    ("zd_zsone.exe", "通达信"),
    ("dzh2.exe", "大智慧"),
    ("dzh.exe", "大智慧"),
    ("emmain.exe", "东方财富"),
)

# 没运行时的自动拉起候选（按优先级）。同花顺的 hexin.exe 才是行情主程序，
# hexinlauncher.exe 只是更新器，所以直接起 hexin.exe。
_LAUNCH_CANDIDATES: tuple[str, ...] = (
    r"C:\同花顺软件\同花顺\hexin.exe",
    r"D:\同花顺软件\同花顺\hexin.exe",
    r"C:\Program Files\同花顺\hexin.exe",
    r"C:\Program Files (x86)\同花顺\hexin.exe",
    r"C:\Program Files\ths\hexin.exe",
    r"C:\Program Files (x86)\ths\hexin.exe",
    r"C:\Program Files\通达信\tdxw.exe",
    r"C:\new_tdx\tdxw.exe",
    r"D:\new_tdx\tdxw.exe",
)

# 注册表里登记的安装目录（同花顺/通达信卸载项 + App Paths）
_REG_UNINSTALL = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
_REG_UNINSTALL_WOW = r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"
_REG_APP_PATHS = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
_APP_PATH_KEYS: tuple[str, ...] = ("hexin.exe", "tdxw.exe", "dzh2.exe", "emmain.exe")
_LAUNCH_WAIT_SECONDS = 25.0

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SW_RESTORE = 9
_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_VK_RETURN = 0x0D

_ULONG_PTR = ctypes.c_size_t


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = (
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint),
        ("time", ctypes.c_uint),
        ("dwExtraInfo", _ULONG_PTR),
    )


class _INPUT(ctypes.Structure):
    _fields_ = (
        ("type", ctypes.c_uint),
        ("ki", _KEYBDINPUT),
        ("padding", ctypes.c_ubyte * 8),
    )


def _vk_of(ch: str) -> int:
    return 0x30 + int(ch)


def _exe_name(pid: int) -> str:
    """取进程可执行文件名（小写）。失败返回空串。"""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        size = ctypes.c_ulong(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1].lower()
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _window_title(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def find_terminal() -> tuple[int, str] | None:
    """返回 (hwnd, 展示名)；未找到返回 None。"""
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    found: list[tuple[int, str, int]] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = _exe_name(pid.value)
        if not exe:
            return True
        for name, label in _TERMINALS:
            if exe == name:
                # 只统计有标题的主窗口，过滤掉隐藏的辅助窗口
                found.append((hwnd, label, user32.GetWindowTextLengthW(hwnd)))
                break
        return True

    user32.EnumWindows(_enum, 0)
    if not found:
        return None
    titled = [item for item in found if item[2] > 0] or found
    # 同花顺优先，其次按窗口标题长度取最大的主窗口
    titled.sort(key=lambda item: (item[1] != "同花顺", -item[2]))
    return titled[0][0], titled[0][1]


def _registry_candidates() -> list[str]:
    """从注册表捞安装目录（卸载项 DisplayName/InstallLocation + App Paths）。"""
    out: list[str] = []
    try:
        import winreg
    except ImportError:  # pragma: no cover - 非 Windows
        return out
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for sub in (_REG_APP_PATHS,):
            for key_name in _APP_PATH_KEYS:
                try:
                    with winreg.OpenKey(root, f"{sub}\\{key_name}") as key:
                        value, _ = winreg.QueryValueEx(key, "")
                except OSError:
                    continue
                if isinstance(value, str) and value.lower().endswith(".exe"):
                    out.append(value)
        for sub in (_REG_UNINSTALL, _REG_UNINSTALL_WOW):
            try:
                with winreg.OpenKey(root, sub) as parent:
                    count = winreg.QueryInfoKey(parent)[0]
                    names = [winreg.EnumKey(parent, i) for i in range(count)]
            except OSError:
                continue
            for name in names:
                try:
                    with winreg.OpenKey(root, f"{sub}\\{name}") as key:
                        display, _ = winreg.QueryValueEx(key, "DisplayName")
                except OSError:
                    continue
                if not isinstance(display, str) or "同花顺" not in display:
                    continue
                try:
                    with winreg.OpenKey(root, f"{sub}\\{name}") as key:
                        location, _ = winreg.QueryValueEx(key, "InstallLocation")
                except OSError:
                    continue
                if isinstance(location, str) and location:
                    for rel in ("hexin.exe", r"同花顺\hexin.exe"):
                        out.append(os.path.join(location, rel))
    return out


def launch_candidates() -> list[str]:
    """可尝试拉起的终端可执行文件（已存在才返回，去重保序）。"""
    seen: set[str] = set()
    result: list[str] = []
    for raw in (*_LAUNCH_CANDIDATES, *_registry_candidates()):
        path = os.path.normpath(raw)
        lowered = path.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        if os.path.isfile(path):
            result.append(path)
    return result


def launch_terminal(*, wait: float = _LAUNCH_WAIT_SECONDS) -> tuple[int, str] | None:
    """尝试拉起终端并等待主窗口出现；成功返回 (hwnd, 展示名)。

    拉不起来就返回 None（调用方给用户提示），不会抛异常。
    """
    if sys.platform != "win32":
        return None
    for path in launch_candidates():
        try:
            subprocess.Popen(
                [path],
                cwd=os.path.dirname(path) or None,
                close_fds=True,
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        except OSError:
            continue
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            time.sleep(1.0)
            hit = find_terminal()
            if hit is not None:
                return hit
    return None


def _focus(hwnd: int) -> bool:
    """把窗口拉到前台；返回是否确认在前台。"""
    user32 = ctypes.windll.user32
    user32.ShowWindow(hwnd, _SW_RESTORE)
    with contextlib.suppress(AttributeError):  # pragma: no cover - 极旧系统
        user32.SwitchToThisWindow(hwnd, True)
    user32.SetForegroundWindow(hwnd)
    for _ in range(10):
        if int(user32.GetForegroundWindow() or 0) == int(hwnd):
            return True
        time.sleep(0.05)
        user32.SetForegroundWindow(hwnd)
    return False


def _send_code(hwnd: int, digits: str) -> None:
    """逐位输入代码并回车。

    必须用 SendInput 且带扫描码：同花顺对 keybd_event(scan=0) 的按键不响应，
    这也是「点了终端没反应」的根因之一。
    """
    user32 = ctypes.windll.user32
    send_input = user32.SendInput
    send_input.argtypes = (ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int)
    send_input.restype = ctypes.c_uint

    def tap(vk: int) -> None:
        scan = user32.MapVirtualKeyW(vk, 0)
        down = _INPUT(type=_INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=0))
        up = _INPUT(
            type=_INPUT_KEYBOARD,
            ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=_KEYEVENTF_KEYUP),
        )
        send_input(1, ctypes.byref(down), ctypes.sizeof(_INPUT))
        time.sleep(0.06)
        send_input(1, ctypes.byref(up), ctypes.sizeof(_INPUT))
        time.sleep(0.06)

    _focus(hwnd)
    time.sleep(0.2)
    for ch in digits:
        if ch.isdigit():
            tap(_vk_of(ch))
    time.sleep(0.15)
    tap(_VK_RETURN)


def open_symbol(
    symbol: str,
    *,
    sender: Callable[[int, str], None] | None = None,
    launcher: Callable[[], tuple[int, str] | None] | None = None,
    auto_launch: bool = True,
) -> dict[str, Any]:
    """把 6 位代码送给本机终端。返回 {ok, target?, hint}。"""
    code = "".join(ch for ch in symbol if ch.isdigit())
    if len(code) < 6:
        return {"ok": False, "hint": f"代码不合法：{symbol}"}
    if sys.platform != "win32":
        return {"ok": False, "hint": "联动功能只在 Windows 上可用"}

    # 延迟解析默认实现，方便测试 monkeypatch 模块级函数
    send = sender or _send_code
    launch = launcher or launch_terminal
    hit = find_terminal()
    launched = False
    if hit is None and auto_launch:
        hit = launch()
        launched = hit is not None
    if hit is None:
        installed = launch_candidates()
        if installed:
            return {
                "ok": False,
                "hint": f"终端没在运行，尝试启动 {os.path.basename(installed[0])} 失败或超时。"
                "手动打开同花顺后再点「终端」即可。",
            }
        return {
            "ok": False,
            "hint": "没检测到同花顺/通达信/大智慧/东方财富。装好后打开即可联动；"
            "也可以先用本地「日K / 分时」看图。",
        }

    hwnd, label = hit
    try:
        send(hwnd, code[:6])
    except Exception as exc:  # noqa: BLE001 - 键盘注入失败不该 500
        return {"ok": False, "target": label, "hint": f"{label} 已找到但发送失败：{exc}"}
    title = _window_title(hwnd)
    prefix = "已启动并发送" if launched else "已发送"
    suffix = f"（窗口：{title}）" if title else ""
    return {"ok": True, "target": label, "hint": f"{prefix} {code[:6]} 到 {label}{suffix}"}
