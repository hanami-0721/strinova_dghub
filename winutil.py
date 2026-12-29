"""Windows 平台相关的小工具：DPI 感知、虚拟屏幕原点、前台窗口标题。"""

from __future__ import annotations

import ctypes
import sys


def enable_dpi_awareness() -> None:
    """让截图坐标与系统提供的是物理像素坐标，避免 125%/150% 缩放错位。"""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def virtual_screen_origin() -> tuple[int, int]:
    """返回所有显示器组成的虚拟屏幕左上角坐标。"""
    if sys.platform != "win32":
        return 0, 0
    user32 = ctypes.windll.user32
    return int(user32.GetSystemMetrics(76)), int(user32.GetSystemMetrics(77))


def foreground_window_title() -> str:
    """返回当前前台窗口的标题；非 Windows 返回空字符串。"""
    if sys.platform != "win32":
        return ""
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""

    user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    length = int(user32.GetWindowTextLengthW(hwnd))
    if length <= 0:
        return ""

    user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


def title_matches(title: str, keywords: list[str]) -> bool:
    """标题中是否包含任一关键字（忽略大小写）。"""
    lowered = (title or "").casefold()
    return any(keyword and keyword.casefold() in lowered for keyword in keywords)
