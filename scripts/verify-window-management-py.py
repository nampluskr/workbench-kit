"""Check native snap prerequisites on the actual packaged pywebview window."""

import ctypes
from ctypes import wintypes
import os
import subprocess
import time


class MonitorInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


def check_maximized_bounds(user32, hwnd):
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HANDLE
    user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
    time.sleep(0.3)
    info = MonitorInfo(cbSize=ctypes.sizeof(MonitorInfo))
    monitor = user32.MonitorFromWindow(hwnd, 2)
    if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    rect = wintypes.RECT()
    origin = wintypes.POINT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)) or not user32.ClientToScreen(hwnd, ctypes.byref(origin)):
        raise ctypes.WinError(ctypes.get_last_error())
    actual = (origin.x, origin.y, origin.x + rect.right, origin.y + rect.bottom)
    expected = (info.rcWork.left, info.rcWork.top, info.rcWork.right, info.rcWork.bottom)
    if actual != expected:
        raise AssertionError(f"Maximized client bounds {actual} differ from monitor work area {expected}")
    print(f"PASS: maximized client fills monitor work area {actual}")


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    executable = os.path.join(root, "dist-py", "workbench-kit", "workbench-kit.exe")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SetProcessDPIAware()
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    required = 0x00040000 | 0x00010000  # WS_THICKFRAME | WS_MAXIMIZEBOX
    style = None
    process = subprocess.Popen([executable], cwd=os.path.dirname(executable))
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Packaged host exited early: {process.returncode}")
            windows = []

            @callback_type
            def collect(hwnd, _):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == process.pid and user32.IsWindowVisible(hwnd):
                    windows.append(hwnd)
                return True

            user32.EnumWindows(collect, 0)
            for hwnd in windows:
                style = user32.GetWindowLongPtrW(hwnd, -16) & 0xFFFFFFFF
                if style & required == required:
                    if style & 0x00C00000:
                        raise AssertionError("Native caption unexpectedly restored")
                    print(f"PASS: packaged window style={style:#010x}; snap styles present, caption hidden")
                    check_maximized_bounds(user32, hwnd)
                    return
            time.sleep(0.1)
        raise AssertionError(f"Packaged window did not restore snap styles: {style!r}")
    finally:
        # Only stop the disposable process started by this check.
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=10)


if __name__ == "__main__":
    main()
