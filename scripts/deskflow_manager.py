"""Human-friendly lifecycle manager for the local DESKFLOW organizer."""
from __future__ import annotations
import ctypes
import json, os, subprocess, sys, time, winreg, argparse, queue, threading
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, colorchooser, ttk
from urllib.request import Request, urlopen
import pystray
from pystray._util import win32 as tray_win32
from PIL import Image, ImageDraw, ImageTk
from win32com.client import Dispatch
import win32api, win32con, win32gui, win32event
from release_updater import current_version, download_and_verify, is_newer_version, latest_release, spawn_update
from app_runtime import APP_ROOT, RESOURCE_ROOT, FROZEN, command, watch_update
from diagnostics import configure_logging, get_logger, logging_arguments, timed_operation, traced

logger = get_logger(__name__)

ROOT = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "DeskflowOrganizer"
STATE = STATE_DIR / "manager.json"
STARTUP = Path(os.environ.get("APPDATA", Path.home())) / "Microsoft/Windows/Start Menu/Programs/Startup/DESKFLOW 启动器.bat"
ASSET_DIR = RESOURCE_ROOT / "assets"
ICON_PNG = ASSET_DIR / "deskflow-icon-v1.png"
ICON_ICO = ASSET_DIR / "deskflow-icon-v1.ico"

def gui_python() -> str:
    """Use pythonw when available so desktop entry points never open a console."""
    candidate = Path(sys.executable).with_name("pythonw.exe")
    return str(candidate if candidate.exists() else sys.executable)


# Windows 会把「强制重定向信任」策略继承给子进程；带该策略的实例启动的
# Bambu Studio 等程序读取跨盘 junction 时会报「不受信任的装入点」[system:448]。
# 复位只能由不继承该策略的父上下文完成，所以这里用 WMI（父进程 WmiPrvSE）重建实例。
PROCESS_REDIRECTION_TRUST_POLICY = 16
REDIRECTION_TRUST_ENFORCE = 0x1
CLEAN_RESTART_SCRIPT = """$ErrorActionPreference = 'Stop'
$planPath = Join-Path $PSScriptRoot 'clean-restart-plan.json'
$plan = Get-Content -Raw -Encoding UTF8 $planPath | ConvertFrom-Json
$deadline = (Get-Date).AddSeconds(30)
while ((Get-Process -Id $plan.wait_pid -ErrorAction SilentlyContinue) -and ((Get-Date) -lt $deadline)) {
    Start-Sleep -Milliseconds 250
}
Start-Sleep -Milliseconds 500
$commandLine = '"' + $plan.executable + '"'
foreach ($argument in $plan.arguments) { $commandLine += ' "' + $argument + '"' }
$result = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $commandLine; CurrentDirectory = $plan.cwd }
if ($result.ReturnValue -ne 0) { exit 1 }
"""


def process_redirection_flags(pid: int) -> int | None:
    """Return PROCESS_MITIGATION_REDIRECTION_TRUST_POLICY flags, or None when unreadable."""
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.GetProcessMitigationPolicy.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
        kernel.GetProcessMitigationPolicy.restype = ctypes.c_bool
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle: return None
        try:
            value = ctypes.c_uint32(0)
            if not kernel.GetProcessMitigationPolicy(handle, PROCESS_REDIRECTION_TRUST_POLICY, ctypes.byref(value), ctypes.sizeof(value)):
                return None
            return int(value.value)
        finally:
            kernel.CloseHandle(handle)
    except (AttributeError, OSError):
        return None

def windows_desktop() -> Path:
    """Return the user's actual Desktop, including redirected Desktop folders."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            value, _ = winreg.QueryValueEx(key, "Desktop")
            return Path(os.path.expandvars(value))
    except OSError:
        return Path(os.environ.get("USERPROFILE", Path.home())) / "Desktop"

DESKTOP_SHORTCUT = windows_desktop() / "DESKFLOW 管理器.lnk"

def load():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try: return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError): return {"installed": False, "pid": None, "autostart": False, "minimize_to_tray": True}
def save(data):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(STATE)

def notify_tray(code, data):
    """Keep the BOOL and thread-local error from this exact Shell call."""
    api = ctypes.WinDLL("shell32", use_last_error=True).Shell_NotifyIconW
    api.argtypes = (ctypes.wintypes.DWORD, ctypes.POINTER(tray_win32.NOTIFYICONDATAW))
    api.restype = ctypes.wintypes.BOOL
    ctypes.set_last_error(0)
    result = bool(api(code, ctypes.byref(data)))
    error = ctypes.get_last_error()
    return result, error


class RegisteredTrayIcon(pystray.Icon):
    """Small Windows adapter: preserve pystray's loop/menu, audit registration.

    Uses the installed pystray Windows backend's private message/ready hooks.
    No process-global patch and no third-party files are modified.
    """
    RETRY_MESSAGE = tray_win32.WM_USER + 43

    def __init__(self, *args, report, **kwargs):
        self.registered = False
        self._report = report
        self._worker = None
        self._loop_entered = False
        super().__init__(*args, **kwargs)
        self._message_handlers[self.RETRY_MESSAGE] = self._retry_message

    def _message(self, code, flags, **kwargs):
        data = tray_win32.NOTIFYICONDATAW(
            cbSize=ctypes.sizeof(tray_win32.NOTIFYICONDATAW),
            hWnd=self._hwnd, uID=0, uFlags=flags, **kwargs)
        result, error = notify_tray(code, data)
        logger.info("tray.notify code=%s hwnd=%s uid=0 ok=%s error=%s",
                    code, self._hwnd, result, error)
        if code == tray_win32.NIM_ADD:
            self.registered = result
        elif code == tray_win32.NIM_DELETE or not result:
            self.registered = False
        # Shell can recreate the tray with DELETE followed immediately by ADD.
        # The removal is intentional; only the outcome of ADD matters then.
        if code != tray_win32.NIM_DELETE:
            self._report(self, self.registered, f"Shell code={code}, ok={result}, error={error}")
        return result

    def _mark_ready(self):
        super()._mark_ready()
        # No default setup thread: a pre-ready window failure must not leave
        # an invisible setup thread waiting forever on pystray's ready queue.
        self.visible = True

    def _create_window(self, atom):
        # The backend assigns _hwnd only after this method returns.  Preserve
        # its top-level popup/filter contract, but own the half-created window
        # if the filter fails before that assignment can happen.
        hwnd = tray_win32.CreateWindowEx(
            0, atom, None, tray_win32.WS_POPUP, 0, 0, 0, 0,
            0, None, tray_win32.GetModuleHandle(None), None)
        try:
            tray_win32.ChangeWindowMessageFilterEx(
                hwnd, tray_win32.WM_TASKBARCREATED, tray_win32.MSGFLT_ALLOW, None)
        except Exception:
            try: tray_win32.DestroyWindow(hwnd)
            except Exception: logger.exception("tray.partial_window_cleanup failed")
            raise
        return hwnd

    def run_detached(self, setup=None):
        if setup is not None:
            raise ValueError("RegisteredTrayIcon manages its own readiness")
        if self.worker_alive():
            return
        def run():
            try:
                super(RegisteredTrayIcon, self)._run()
            except Exception as exc:
                logger.exception("tray.thread failed")
                self._report(self, False, f"托盘线程启动失败：{exc}")
            finally:
                if not self._loop_entered:
                    # _run can fail while creating its first/second window,
                    # before pystray's normal mainloop cleanup takes ownership.
                    self._HWND_TO_ICON.pop(self._hwnd, None)
                    for hwnd in (self._hwnd, self._menu_hwnd):
                        if hwnd:
                            try: tray_win32.DestroyWindow(hwnd)
                            except Exception: logger.exception("tray.window_cleanup failed")
                    try: self._unregister_class(self._atom)
                    except Exception: logger.exception("tray.class_cleanup failed")
                self.registered = False
                self._running = False
                self._report(self, False, "托盘线程已停止")
        self._worker = threading.Thread(target=run, name="deskflow-tray", daemon=True)
        self._worker.start()

    def _mainloop(self):
        self._loop_entered = True
        return super()._mainloop()

    def worker_alive(self):
        return self._worker is not None and self._worker.is_alive()

    def retry_registration(self):
        if not self.worker_alive() or not self._hwnd:
            return False
        # Execute on the existing tray message thread, never spawn another.
        tray_win32.PostMessage(self._hwnd, self.RETRY_MESSAGE, 0, 0)
        return True

    def _retry_message(self, _wparam, _lparam):
        self._hide()
        self._show()

    def stop(self):
        # pystray's base stop assumes its optional setup thread was created.
        if self.worker_alive() and self._hwnd:
            self._stop()


class Manager:
    TRAY_RECOVERY_MS = 750

    def __init__(self):
        self.data=load(); self.root=tk.Tk(); self.root.title("DESKFLOW · 智能桌面整理管理器")
        self.root.withdraw()
        # Only --show or a tray command opens the manager in a new session.
        self.set_window_visibility(False)
        if self.data.get("autostart"): self.write_autostart_entry()
        try: self.root.iconbitmap(default=str(ICON_ICO))
        except tk.TclError: pass
        self.root.geometry("660x500"); self.root.configure(bg="#f6f8f8"); self.root.resizable(False,False)
        self.brand_icon = self.load_brand_icon(52)
        self.configure_theme()
        # The tray window is also used through small RDP desktops.  Keep the
        # controls in a scrollable body so a newly added setting can never be
        # pushed below the bottom edge of the current work area.
        self.canvas=tk.Canvas(self.root,bg="#f6f8f8",highlightthickness=0,bd=0)
        self.scrollbar=ttk.Scrollbar(self.root,orient="vertical",command=self.canvas.yview,style="Deskflow.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.body=tk.Frame(self.canvas,bg="#f6f8f8")
        self.body_window=self.canvas.create_window((0,0),window=self.body,anchor="nw")
        self.body.bind("<Configure>",self.update_scroll_region)
        self.canvas.bind("<Configure>",lambda event: self.canvas.itemconfigure(self.body_window,width=event.width))
        self.root.bind_all("<MouseWheel>", lambda event: self.canvas.yview_scroll(-1 * (event.delta // 120), "units"), add="+")
        self.canvas.pack(side="left",fill="both",expand=True)
        self.scrollbar.pack(side="right",fill="y")
        self.status=tk.StringVar(); self.update_status=tk.StringVar()
        self.update_busy=False; self.tray_icon=None; self.tray_actions=queue.Queue(); self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self._tray_ready = False
        self._tray_fallback_job = None
        self._tray_attempt = 0
        self._display_recovery_job = None
        self._window_placement_hwnd = None
        self.root.bind("<Map>", self.ensure_window_placement_hook, add="+")
        self.tray_status=tk.StringVar(value="正在连接通知区域…")
        self.root.bind("<Unmap>", self.on_minimize, add="+")
        self.draw(); self.refresh()
        self.ensure_tray()
        self.schedule_tray_fallback()
        self.root.after(80, self.process_tray_actions)
        self.root.after_idle(self.initialize_window)
        self.update_silent = False
        watch_update(lambda: self.tray_actions.put(("exit", None)))
        if FROZEN:
            self.root.after(12000, lambda: self.check_for_updates(silent=True))
    @staticmethod
    def load_brand_icon(size: int):
        try:
            image = Image.open(ICON_PNG).convert("RGBA")
            image.thumbnail((size, size), Image.Resampling.LANCZOS)
            mask = Image.new("L", (size * 4, size * 4))
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, size * 4 - 1, size * 4 - 1), radius=size, fill=255)
            image = Image.composite(image, Image.new("RGBA", image.size), mask.resize(image.size, Image.Resampling.LANCZOS))
            return ImageTk.PhotoImage(image)
        except (OSError, tk.TclError):
            return None
    def configure_theme(self):
        style = ttk.Style(self.root)
        try: style.theme_use("clam")
        except tk.TclError: pass
        style.configure("Deskflow.TCombobox", bordercolor="#d0dfdc", lightcolor="#ffffff", darkcolor="#ffffff", fieldbackground="#ffffff", background="#e3ecea", foreground="#1a3434", arrowcolor="#17695f", padding=5)
        style.map("Deskflow.TCombobox", fieldbackground=[("readonly", "#ffffff")], foreground=[("readonly", "#1a3434")], selectbackground=[("readonly", "#cce9e2")])
        style.configure("Deskflow.Vertical.TScrollbar", background="#d2dfdc", troughcolor="#f6f8f8", bordercolor="#f6f8f8", arrowcolor="#17695f")
        self._button_images = []
        for tone, (fill, hover, pressed, ink) in {
            "primary": ("#17695f", "#125c53", "#11473f", "#ffffff"),
            "secondary": ("#e2ecea", "#d4e5e2", "#c0dad6", "#214f49"),
            "danger": ("#f9e9e7", "#f6d9d6", "#efc6c4", "#973e38"),
        }.items():
            # Stretch the solid centre only. Native ttk retains keyboard,
            # focus, disabled and pointer behaviour at every button width.
            images = []
            for color in (fill, hover, pressed, "#edf0f2"):
                tile = Image.new("RGBA", (96, 96))
                ImageDraw.Draw(tile).rounded_rectangle((0, 0, 95, 95), radius=33, fill=color)
                images.append(ImageTk.PhotoImage(tile.resize((24, 24), Image.Resampling.LANCZOS)))
            self._button_images.extend(images)
            name = "Deskflow." + tone
            style.element_create(name, "image", images[0], ("disabled", images[3]),
                                 ("pressed", images[2]), ("active", images[1]), border=10, sticky="nsew")
            key = name + ".TButton"
            style.layout(key, [(name, {"sticky": "nsew", "children": [
                ("Button.focus", {"sticky": "nsew", "children": [
                    ("Button.padding", {"sticky": "nsew", "children": [
                        ("Button.label", {"sticky": "nsew"})]})]})]})])
            style.configure(key, foreground=ink, background="#f6f8f8", anchor="center",
                            padding=(6, 1), font=("Microsoft YaHei UI", 10))
            style.map(key, background=[("disabled", "#f6f8f8"), ("active", "#f6f8f8")], foreground=[("disabled", "#77848a"), ("active", ink)])
        style.configure("Deskflow.Horizontal.TScale", background="#247c70", troughcolor="#dce9e6",
                        bordercolor="#dce9e6", lightcolor="#247c70", darkcolor="#247c70", slidersize=14)
        style.map("Deskflow.Horizontal.TScale", background=[("active", "#125c53")])

    @staticmethod
    def slider(parent, label, var, low, high, row, column, suffix=""):
        cell = tk.Frame(parent, bg=parent["bg"])
        cell.grid(row=row, column=column, sticky="ew", padx=10, pady=4)
        tk.Label(cell, text=label, bg=cell["bg"], fg="#284747", font=("Microsoft YaHei UI", 10)).pack(side="left")
        value = tk.StringVar(value=f"{var.get()}{suffix}")
        tk.Label(cell, textvariable=value, width=4, anchor="e", bg=cell["bg"], fg="#17695f",
                 font=("Segoe UI", 10, "bold")).pack(side="right")
        def change(raw):
            var.set(round(float(raw)))
            value.set(f"{var.get()}{suffix}")
        scale = ttk.Scale(cell, from_=low, to=high, value=var.get(), orient="horizontal", length=114,
                          command=change, style="Deskflow.Horizontal.TScale")
        scale.pack(side="right", fill="x", expand=True, padx=(6, 0))

    def action_button(self, parent, text, command, *, tone="secondary", width=None):
        return ttk.Button(parent, text=text, command=command, width=width or -1,
                          cursor="hand2", style=f"Deskflow.{tone}.TButton")

    def update_scroll_region(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
    def fit_to_work_area(self):
        self.root.update_idletasks()
        requested_width=self.body.winfo_reqwidth(); requested_height=self.body.winfo_reqheight()
        available_width=max(420,self.root.winfo_screenwidth()-40)
        available_height=max(320,self.root.winfo_screenheight()-70)
        width=min(max(640,requested_width + self.scrollbar.winfo_reqwidth()),available_width)
        height=min(requested_height,available_height)
        self.root.geometry(f"{width}x{height}")
        self.root.update_idletasks()
        self.update_scroll_region()

    def initialize_window(self):
        self.fit_to_work_area()
        self.ensure_window_placement_hook()
        self.restore_window_position()


    def on_minimize(self, event):
        if event.widget is self.root and self.tray.get() and self.root.state() == "iconic":
            self.hide_to_tray()

    def ensure_window_placement_hook(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        child = self.root.winfo_id()
        hwnd = win32gui.GetAncestor(child, win32con.GA_ROOT)
        # Tk may create its native top-level wrapper only on the first map.
        if hwnd and hwnd != child and hwnd != self._window_placement_hwnd:
            if self.watch_window_placement(hwnd):
                self._window_placement_hwnd = hwnd

    def watch_window_placement(self, hwnd):
        """Record user moves, excluding automatic moves during screen changes."""
        controls = ctypes.WinDLL("comctl32", use_last_error=True)
        subclass_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.wintypes.HWND,
                                           ctypes.wintypes.UINT, ctypes.wintypes.WPARAM,
                                           ctypes.wintypes.LPARAM, ctypes.c_size_t, ctypes.c_size_t)
        controls.SetWindowSubclass.argtypes = (ctypes.wintypes.HWND, subclass_type, ctypes.c_size_t, ctypes.c_size_t)
        controls.SetWindowSubclass.restype = ctypes.wintypes.BOOL
        controls.RemoveWindowSubclass.argtypes = controls.SetWindowSubclass.argtypes[:-1]
        controls.RemoveWindowSubclass.restype = ctypes.wintypes.BOOL
        controls.DefSubclassProc.argtypes = subclass_type._argtypes_[:4]
        controls.DefSubclassProc.restype = ctypes.c_ssize_t
        move_start = None

        @subclass_type
        def window_proc(window, message, wparam, lparam, subclass_id, _ref):
            nonlocal move_start
            try:
                if message == win32con.WM_ENTERSIZEMOVE:
                    move_start = win32gui.GetWindowRect(window)[:2]
                elif message == win32con.WM_EXITSIZEMOVE:
                    position = win32gui.GetWindowRect(window)[:2]
                    if move_start is not None and position != move_start:
                        self.tray_actions.put(("window-moved", position))
                    move_start = None
                elif message == win32con.WM_DISPLAYCHANGE:
                    self.tray_actions.put(("display-change", None))
                elif message == win32con.WM_NCDESTROY:
                    controls.RemoveWindowSubclass(window, window_proc, subclass_id)
            except Exception:
                logger.exception("manager.window_placement_message failed")
            return controls.DefSubclassProc(window, message, wparam, lparam)

        if controls.SetWindowSubclass(hwnd, window_proc, 1, 0):
            self._window_placement_hook = window_proc
            return True
        logger.warning("manager.window_placement_hook unavailable error=%s", ctypes.get_last_error())
        return False

    def restore_window_position(self):
        position = self.data.get("window_position")
        if not (isinstance(position, (list, tuple)) and len(position) == 2 and
                all(type(value) is int and -(2**31) <= value < 2**31 for value in position)):
            return
        x, y = position
        try:
            monitors = [win32api.GetMonitorInfo(handle) for handle, _, _ in win32api.EnumDisplayMonitors()]
        except win32api.error:
            logger.warning("manager.window_work_areas unavailable", exc_info=True)
            return
        if not monitors:
            return
        width = self.root.winfo_width()
        for monitor in monitors:
            left, top, right, bottom = monitor["Work"]
            # A reachable portion of the title bar is enough to move the window.
            overlap = min(x + width, right) - max(x, left)
            if overlap >= min(120, width) and top - 8 <= y <= bottom - 32:
                break
        else:
            primary = next((monitor for monitor in monitors if monitor["Flags"] & 1), monitors[0])
            left, top, right, bottom = primary["Work"]
            x = left + max(0, (right - left - width) // 2)
            y = top + max(0, (bottom - top - self.root.winfo_height()) // 2)
        # An explicit '+' lets Tk interpret negative numbers as absolute coords.
        self.root.geometry(f"+{x}+{y}")

    def recover_window_position(self):
        self._display_recovery_job = None
        self.fit_to_work_area()
        self.restore_window_position()

    def remember_initial_window_position(self):
        # Keep the first actual placement even if the user never drags it.
        if self.data.get("window_visible") is not True or self.data.get("window_position") is not None:
            return
        hwnd = self._window_placement_hwnd
        if hwnd and self.root.state() == "normal":
            try:
                self.record_window_position(win32gui.GetWindowRect(hwnd)[:2])
            except win32api.error:
                logger.warning("manager.window_initial_position unavailable", exc_info=True)

    def record_window_position(self, position):
        if self.data.get("window_position") != list(position):
            self.data["window_position"] = list(position)
            self.save_window_state()

    def set_window_visibility(self, visible):
        if self.data.get("window_visible") is not visible:
            self.data["window_visible"] = visible
            self.save_window_state()

    def save_window_state(self):
        try:
            save(self.data)
        except OSError:
            logger.warning("manager.window_state_save failed", exc_info=True)

    def reveal_window(self):
        self.set_window_visibility(True)
        self.root.deiconify()
        self.root.lift()
        self.root.after_idle(self.remember_initial_window_position)

    def schedule_tray_fallback(self):
        if self._tray_fallback_job is None and not self._tray_ready:
            delay = min(30000, self.TRAY_RECOVERY_MS * 2 ** getattr(self, "_tray_attempt", 0))
            self._tray_fallback_job = self.root.after(delay, self.show_tray_fallback)

    def show_tray_fallback(self):
        self._tray_fallback_job = None
        if self._tray_ready:
            return
        self._tray_attempt = min(6, getattr(self, "_tray_attempt", 0) + 1)
        icon = self.tray_icon
        if not icon or not icon.worker_alive():
            self.ensure_tray()
        elif not icon.registered:
            try:
                icon.retry_registration()
            except win32api.error:
                logger.warning("manager.tray_retry failed", exc_info=True)
        if hasattr(self, "retry_button"):
            self.retry_button.pack(side="right")
        self.tray_status.set("托盘正在自动重连…")
        self.schedule_tray_fallback()

    def draw(self):
        bg="#f6f8f8"; fg="#1a3434"; accent="#17695f"; body=self.body
        header=tk.Frame(body,bg=bg); header.pack(fill="x",padx=28,pady=(18,2))
        if self.brand_icon: tk.Label(header,image=self.brand_icon,bg=bg).pack(side="left",padx=(0,12))
        heading=tk.Frame(header,bg=bg); heading.pack(side="left")
        tk.Label(heading,text="Deskflow",font=("Segoe UI",24,"bold"),fg=accent,bg=bg).pack(anchor="w")
        tk.Label(heading,text=f"桌面整理    /    v{current_version()}",font=("Microsoft YaHei UI",10),fg="#5c7171",bg=bg).pack(anchor="w")
        box=tk.Frame(body,bg="#ffffff",highlightbackground="#dce6e3",highlightthickness=1); box.pack(fill="x",padx=28,pady=12)
        tk.Label(box,text="运行状态",anchor="w",font=("Microsoft YaHei UI",9,"bold"),fg="#17695f",bg="#ffffff").pack(fill="x",padx=16,pady=(10,0))
        tk.Label(box,textvariable=self.status,justify="left",anchor="w",font=("Microsoft YaHei UI",11),fg=fg,bg="#ffffff").pack(fill="x",padx=16,pady=(3,11))
        actions=tk.Frame(body,bg=bg); actions.pack(fill="x",padx=24)
        actions.columnconfigure((0, 1, 2, 3), weight=1, uniform="actions")
        self.install=self.action_button(actions,"安装",self.install_app,tone="secondary",width=10); self.install.grid(row=0,column=0,padx=4,pady=4,sticky="ew")
        self.enable=self.action_button(actions,"启用整理",self.enable_app,tone="primary",width=10); self.enable.grid(row=0,column=1,padx=4,pady=4,sticky="ew")
        self.stop=self.action_button(actions,"暂停整理",self.stop_app,tone="secondary",width=10); self.stop.grid(row=0,column=2,padx=4,pady=4,sticky="ew")
        self.remove=self.action_button(actions,"卸载",self.uninstall,tone="danger",width=10); self.remove.grid(row=0,column=3,padx=4,pady=4,sticky="ew")
        prefs=tk.LabelFrame(body,text="外观偏好",fg="#1e504b",bg=bg,highlightbackground="#dae5e2",bd=0,highlightthickness=1,padx=12,pady=5,font=("Microsoft YaHei UI",9,"bold"))
        prefs.pack(fill="x",padx=28,pady=(3,6))
        # Before the overlay starts /layout cannot respond. Read its last
        # persisted values without blocking startup on a localhost timeout.
        try:
            layout = Path(os.environ["APPDATA"]) / "SmartDesktopOrganizer" / "layout.json"
            current_ui = json.loads(layout.read_text(encoding="utf-8")).get("ui", {})
        except (OSError, ValueError, KeyError):
            current_ui = {}
        # People adjust the space each desktop item occupies, not a separate
        # font and icon recipe.  Keep legacy values only for MCP compatibility.
        self.cell_size=tk.IntVar(value=max(44, min(72, int(current_ui.get("cell_size", int(current_ui.get("icon_size", 28)) + 30)))))
        self.font_size=tk.IntVar(value=max(8, min(14, int(current_ui.get("font_size", 9)))))
        self.layout_footprint=tk.IntVar(value=round(max(.45, min(.95, float(current_ui.get("layout_footprint", .82)))) * 100))
        self.alpha=tk.IntVar(value=round(float(current_ui.get("alpha", .22)) * 100))
        prefs.columnconfigure((0, 1), weight=1, uniform="pref")
        self.slider(prefs, "单元格大小", self.cell_size, 44, 72, 0, 0)
        self.slider(prefs, "背景不透明度", self.alpha, 8, 70, 0, 1, "%")
        self.slider(prefs, "桌面占用", self.layout_footprint, 45, 95, 1, 0, "%")
        self.slider(prefs, "文字大小", self.font_size, 8, 14, 1, 1)
        self.action_button(prefs,"选背景色",self.choose_background,tone="secondary").grid(row=2,column=0,padx=10,pady=(5,0),sticky="w")
        self.action_button(prefs,"应用偏好",self.apply_preferences,tone="primary").grid(row=2,column=1,padx=10,pady=(5,0),sticky="e")
        tk.Label(prefs,text="透明度只影响背景，图标和文字保持清晰。",fg="#486665",bg=bg).grid(row=3,column=0,columnspan=2,padx=10,pady=(4,0),sticky="w")
        lower=tk.Frame(body,bg=bg); lower.pack(fill="x",padx=28,pady=3)
        self.auto=tk.BooleanVar(value=self.data.get("autostart",False))
        tk.Checkbutton(lower,text="登录后自动启用",variable=self.auto,command=self.set_autostart,fg=fg,bg=bg,selectcolor="#ffffff",activebackground=bg,activeforeground=fg).pack(side="left")
        self.tray=tk.BooleanVar(value=self.data.get("minimize_to_tray",True)); tk.Checkbutton(lower,text="关闭时收进托盘",variable=self.tray,command=self.set_tray,fg=fg,bg=bg,selectcolor="#ffffff",activebackground=bg,activeforeground=fg).pack(side="left",padx=16)
        self.action_button(lower,"打开整理器设置",self.open_settings,tone="secondary").pack(side="right")
        self.update_button=self.action_button(lower,"检查更新",self.check_for_updates,tone="secondary")
        self.update_button.pack(side="right",padx=(0,8))
        tray_row=tk.Frame(body,bg=bg); tray_row.pack(fill="x",padx=28,pady=3)
        tk.Label(tray_row,textvariable=self.tray_status,fg="#486665",bg=bg,anchor="w",wraplength=450).pack(side="left",fill="x",expand=True)
        self.retry_button = self.action_button(tray_row,"重试托盘",self.retry_tray)
        tk.Label(tray_row,textvariable=self.update_status,fg="#17695f",bg=bg,wraplength=310).pack(side="right")
        recovery=tk.LabelFrame(body,text="屏幕恢复与排版",fg="#1e504b",bg=bg,highlightbackground="#dae5e2",bd=0,highlightthickness=1,padx=12,pady=5,font=("Microsoft YaHei UI",9,"bold"))
        recovery.pack(fill="x",padx=28,pady=(0,4))
        self.monitor_choices = self.monitor_choices_for_manager()
        self.monitor_label = tk.StringVar(value=next(iter(self.monitor_choices)))
        self.monitor_picker = ttk.Combobox(recovery,textvariable=self.monitor_label,values=list(self.monitor_choices),state="readonly",width=28,style="Deskflow.TCombobox")
        self.monitor_picker.pack(side="left")
        self.action_button(recovery,"移到此屏并排版",self.move_all_and_arrange,tone="secondary").pack(side="right")
        tk.Label(body,text="退出整理会恢复桌面图标。卸载时保留桌面文件。",wraplength=590,justify="left",fg="#617373",bg=bg).pack(anchor="w",padx=28,pady=(4,8))
    @traced("manager.health_request")
    def online(self):
        try: urlopen("http://127.0.0.1:8765/health",timeout=0.8).read(); return True
        except Exception:
            logger.debug("manager.health_unavailable", exc_info=True)
            return False
    @traced("manager.api_post")
    def api_post(self, path: str):
        request = Request(f"http://127.0.0.1:8765{path}", data=b"{}", method="POST", headers={"Content-Type": "application/json"})
        return urlopen(request, timeout=1).read()
    def settings_data(self):
        try: return json.loads(urlopen("http://127.0.0.1:8765/layout",timeout=.8).read()).get("config", {}).get("ui", {})
        except Exception: return {}
    @staticmethod
    def monitor_choices_for_manager():
        choices = {"主屏幕": "primary"}
        for screen_number, (handle, _dc, _rect) in enumerate(win32api.EnumDisplayMonitors(), start=1):
            info = win32api.GetMonitorInfo(handle); left, top, right, bottom = info["Monitor"]
            if info["Flags"] & 1:
                continue
            label = f"屏幕 {screen_number} · {right-left}×{bottom-top}"
            choices[label] = f"monitor:{int(handle)}"
        return choices
    def apply_monitor_and_arrange(self, target=None):
        self.run_overlay_action("arrange", target)

    def arrange_overlay(self, target):
        if target is None:
            target = self.settings_data().get("target_monitor", "primary")
        req = Request("http://127.0.0.1:8765/settings", data=json.dumps({"target_monitor": target}).encode(),
                      method="POST", headers={"Content-Type": "application/json"})
        applied = json.loads(urlopen(req, timeout=2).read()).get("ui", {}).get("target_monitor")
        if applied != target:
            raise RuntimeError(f"目标屏幕未被接受 {applied!r}")
        self.api_post("/arrange-top-right")

    def selected_monitor_target(self) -> tuple[str | None, str]:
        """Resolve the picker against a fresh monitor enumeration.

        HMONITOR values can change after an RDP reconnect.  A combobox may
        still contain its old display label, so resolve its screen-number
        prefix against the current enumeration instead of falling back to the
        primary display.
        """
        selection = self.monitor_picker.get().strip()
        fresh = self.monitor_choices_for_manager()
        self.monitor_choices = fresh
        self.monitor_picker.configure(values=list(fresh))
        target = fresh.get(selection)
        if target is None:
            prefix = selection.split("·", 1)[0].strip()
            target = next((value for label, value in fresh.items() if label.split("·", 1)[0].strip() == prefix), None)
        return target, selection
    def move_all_and_arrange(self):
        target, selection = self.selected_monitor_target()
        if target is None:
            messagebox.showerror("DESKFLOW", f"找不到“{selection}”。远程桌面屏幕列表已变化，请重新选择后再试。",parent=self.root)
            return
        self.apply_monitor_and_arrange(target)

    def refresh(self):
        # Localhost can still time out. Never make the Tk input thread wait for
        # an HTTP request, and keep only one probe / scheduled refresh active.
        if not getattr(self, "_health_pending", False):
            self._health_pending = True
            def probe():
                try:
                    live = self.online()
                except Exception:
                    logger.exception("manager.health_probe.failed")
                    live = False
                self.tray_actions.put(("health-result", live))
            threading.Thread(target=probe, name="deskflow-health", daemon=True).start()
        self.update_status_controls(getattr(self, "_online_cached", False))
        previous = getattr(self, "_refresh_scheduled", None)
        if previous:
            self.root.after_cancel(previous)
        self._refresh_scheduled = self.root.after(1500,self.refresh)

    def update_status_controls(self, live):
        installed=self.data.get("installed",False)
        state = "正在整理" if live else ("整理已暂停" if installed else "尚未安装")
        auto = "登录后自动启用" if self.data.get("autostart") else "手动启用"
        summary = f"{state}    ·    {auto}"
        if self.status.get() != summary:
            self.status.set(summary)
        # Reconfiguring ttk image buttons forces a full geometry pass even
        # when the health probe returned exactly the same value.
        for button, enabled in ((self.install, not installed), (self.enable, installed),
                                (self.stop, live), (self.remove, installed)):
            if button.instate(["disabled"]) == bool(enabled):
                button.state(["!disabled" if enabled else "disabled"])

    def check_for_updates(self, silent=False):
        if not FROZEN:
            self.update_status.set("源码版请使用 Git 同步更新，不安装 Release")
            return
        if self.update_busy: return
        self.update_silent = silent
        self.update_busy=True; self.update_button.configure(state="disabled"); self.update_status.set("正在检查 GitHub Release…")
        def worker():
            try: self.tray_actions.put(("update-result", latest_release()))
            except Exception as exc: self.tray_actions.put(("update-error", str(exc)))
        threading.Thread(target=worker, name="deskflow-update-check", daemon=True).start()
    def handle_update_result(self, release):
        if not FROZEN:
            self.update_busy=False; self.update_button.configure(state="normal")
            self.update_status.set("源码版请使用 Git 同步更新，不安装 Release")
            return
        tag=str(release.get("tag_name", ""))
        try: available=is_newer_version(tag)
        except Exception as exc:
            self.handle_update_error(str(exc)); return
        if not available:
            self.update_busy=False; self.update_button.configure(state="normal")
            self.update_status.set(f"当前版本 {current_version()}，已经是最新版")
            return
        if not messagebox.askyesno("发现 DESKFLOW 更新",f"当前版本：{current_version()}\n最新版本：{tag}\n\n是否下载、校验并安装更新？",parent=self.root):
            self.update_busy=False; self.update_button.configure(state="normal"); self.update_status.set(f"发现 {tag}，尚未安装")
            return
        self.update_status.set(f"正在下载并校验 {tag}…")
        def worker():
            try: self.tray_actions.put(("update-ready", str(download_and_verify(release))))
            except Exception as exc: self.tray_actions.put(("update-error", str(exc)))
        threading.Thread(target=worker, name="deskflow-update-download", daemon=True).start()
    def handle_update_error(self, detail: str):
        self.update_busy=False; self.update_button.configure(state="normal"); self.update_status.set("更新检查失败")
        if not getattr(self, "update_silent", False):
            messagebox.showerror("DESKFLOW 更新失败",detail,parent=self.root)
    def apply_downloaded_update(self, package: str):
        if not FROZEN:
            self.update_busy=False; self.update_button.configure(state="normal")
            self.update_status.set("源码版请使用 Git 同步更新，不安装 Release")
            return
        try:
            spawn_update(Path(package), os.getpid())
        except Exception as exc:
            self.handle_update_error(str(exc)); return
        self.update_status.set("更新已校验，正在重启安装…")
        self.exit_desktopflow()
    def install_app(self):
        self.data["installed"]=True
        # Inno owns frozen shortcuts and registry entries (including uninstall).
        # Rewriting them through WScript during every startup can block on a
        # modal COM warning before the overlay has even been launched.
        if not FROZEN:
            self.register_context_menu()
            self.create_desktop_shortcut()
        save(self.data)
        self.refresh()

    def create_desktop_shortcut(self):
        """Create a discoverable desktop entry without exposing a cmd window."""
        try:
            DESKTOP_SHORTCUT.parent.mkdir(parents=True, exist_ok=True)
            shortcut = Dispatch("WScript.Shell").CreateShortcut(str(DESKTOP_SHORTCUT))
            launch = command("manager", "--start", "--show")
            shortcut.TargetPath = launch[0]
            shortcut.Arguments = subprocess.list2cmdline(launch[1:])
            shortcut.WorkingDirectory = str(APP_ROOT)
            shortcut.IconLocation = f"{ICON_ICO},0" if ICON_ICO.exists() else f"{gui_python()},0"
            shortcut.Description = "打开 DESKFLOW 智能桌面整理管理器"
            shortcut.Save()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            messagebox.showwarning("DESKFLOW", f"已完成安装，但未能创建桌面快捷方式：{exc}", parent=self.root)

    def register_context_menu(self):
        key = r"Software\Classes\DesktopBackground\Shell\DESKFLOW"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as menu:
            winreg.SetValueEx(menu, None, 0, winreg.REG_SZ, "DESKFLOW 图标整理管理器")
            winreg.SetValueEx(menu, "Icon", 0, winreg.REG_SZ, str(ICON_ICO if ICON_ICO.exists() else Path(sys.executable)))
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key + r"\command") as command:
            from app_runtime import command as launch_command
            winreg.SetValueEx(command, None, 0, winreg.REG_SZ, subprocess.list2cmdline(launch_command("manager", "--start", "--show")))

    def remove_context_menu(self):
        key = r"Software\Classes\DesktopBackground\Shell\DESKFLOW"
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key + r"\command"); winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except FileNotFoundError: pass
    @traced("manager.enable_app")
    def enable_app(self):
        self.run_overlay_action("enable")

    @traced("manager.open_settings")
    def open_settings(self):
        self.run_overlay_action("settings")

    def run_overlay_action(self, action, payload=None):
        # Serialize lifecycle changes with settings writes. The next worker
        # must see the PID committed by the previous completion on Tk.
        pending = getattr(self, "_pending_action", None)
        if pending:
            if action != pending or action in ("arrange", "preferences") or self._queued_actions:
                self._queued_actions.pop(action, None)
                self._queued_actions[action] = payload
            return
        if action != "stop" and not self.data.get("installed"):
            self.install_app()
        if not hasattr(self, "_queued_actions"):
            self._queued_actions = {}
        self._pending_action = action
        self._settings_pending = action == "settings"
        self._preferences_pending = action == "preferences"
        pid = self.data.get("pid")
        labels = {"settings": "正在打开设置", "enable": "正在启用整理",
                  "preferences": "正在应用外观", "stop": "正在恢复桌面图标", "arrange": "正在排版"}
        if hasattr(self, "update_status"):
            self.update_status.set(labels[action] + "…")

        def work():
            started = None
            error = None
            try:
                if action == "stop":
                    self.stop_overlay(pid)
                else:
                    if not self.online():
                        started = subprocess.Popen(command("overlay", *logging_arguments()), cwd=APP_ROOT,
                                                   creationflags=subprocess.CREATE_NO_WINDOW).pid
                        for _ in range(15):
                            if self.online():
                                break
                            time.sleep(.1)
                        else:
                            raise TimeoutError("整理服务尚未就绪")
                    if action == "settings":
                        self.api_post("/open-settings")
                    elif action == "arrange":
                        self.arrange_overlay(payload)
                    elif action == "preferences":
                        with timed_operation("manager.preferences_request"):
                            req = Request("http://127.0.0.1:8765/settings", data=json.dumps(payload).encode(),
                                          method="POST", headers={"Content-Type": "application/json"})
                            with urlopen(req, timeout=2) as response:
                                response.read()
            except Exception as exc:
                logger.exception("manager.%s.failed", action)
                error = str(exc)
            self.tray_actions.put((action + "-result", (started, error)))

        threading.Thread(target=work, name="deskflow-" + action, daemon=True).start()

    def finish_overlay_action(self, action, result):
        pid, error = result
        self._pending_action = None
        self._settings_pending = self._preferences_pending = False
        if pid or (action == "stop" and not error):
            self.data["pid"] = pid
            self.save_window_state()
        if hasattr(self, "update_status"):
            completed = {"preferences": "外观已应用", "settings": "设置已打开", "enable": "整理已启用",
                         "arrange": "已发送排版请求", "stop": "已暂停整理"}
            self.update_status.set("操作未完成 · " + error if error else completed[action])
        if error and (self.data.get("window_visible", True) or getattr(self, "_after_stop", None)):
            messagebox.showinfo("DESKFLOW", f"操作未完成，请重试。\n{error}", parent=self.root)
        if getattr(self, "_after_stop", None):
            if action == "stop":
                self._queued_actions.clear()
                callback, self._after_stop = self._after_stop, None
                if not error:
                    callback()
            else:
                self.stop_app()
            return
        if self._queued_actions:
            next_action = next(iter(self._queued_actions))
            self.run_overlay_action(next_action, self._queued_actions.pop(next_action))

    @traced("manager.apply_preferences")
    def apply_preferences(self):
        payload={"cell_size":self.cell_size.get(),"font_size":self.font_size.get(),"layout_footprint":self.layout_footprint.get()/100,"alpha":self.alpha.get()/100}
        if self.data.get("background"): payload["background"]=self.data["background"]
        self.run_overlay_action("preferences", payload)

    def choose_background(self):
        color=colorchooser.askcolor(color=self.data.get("background","#101827"),parent=self.root)[1]
        if color: self.data["background"]=color; save(self.data)
    def stop_app(self):
        self.run_overlay_action("stop")

    def stop_overlay(self, pid):
        # The overlay launches user applications. Never kill its process
        # tree, or trust a saved PID as authority to terminate a process.
        handle = None
        if pid:
            try:
                handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
            except win32api.error:
                pass
        try:
            try:
                self.api_post("/show-native-icons")
            except OSError:
                if self.online():
                    raise
            if handle and win32event.WaitForSingleObject(handle, 5000) == win32event.WAIT_TIMEOUT:
                raise TimeoutError("整理器尚未退出，请稍后重试")
            if self.online():
                raise RuntimeError("整理服务仍在运行")
        finally:
            if handle:
                handle.Close()

    def clean_restart_paths(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        return STATE_DIR / "clean-restart.ps1", STATE_DIR / "clean-restart-plan.json"
    def write_clean_restart_launcher(self) -> Path:
        """Write a detached launcher that rebuilds the manager from a clean parent."""
        script, plan = self.clean_restart_paths()
        launch = command("manager", "--start")
        payload = {"wait_pid": os.getpid(), "executable": launch[0], "arguments": list(launch[1:]), "cwd": str(APP_ROOT)}
        plan.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        script.write_text(CLEAN_RESTART_SCRIPT, encoding="utf-8-sig", newline="\r\n")
        return script
    def spawn_clean_restart(self) -> None:
        script = self.write_clean_restart_launcher()
        powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        subprocess.Popen(
            [str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", str(script)],
            close_fds=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    def restart_clean(self):
        """Restart through a clean parent so an inherited RedirectionTrust policy is dropped."""
        flags = process_redirection_flags(os.getpid())
        if flags is None:
            state = "未能读取当前实例的启动策略。"
        elif flags & REDIRECTION_TRUST_ENFORCE:
            state = "当前实例带有「重定向信任」策略，这是第三方程序报 system:448 的根因，重启后会清除。"
        else:
            state = "当前实例的启动策略正常，重启只用于刷新。"
        prompt = (
            "将先恢复原生桌面图标，再用干净上下文重启 DESKFLOW。\n"
            "分类与布局不会改变，重启期间整理块会短暂消失。\n\n"
            + state + "\n\n是否继续？"
        )
        if not messagebox.askyesno("修复启动上下文并重启", prompt, parent=self.root):
            return
        try:
            self.spawn_clean_restart()
        except OSError as error:
            logger.exception("manager.restart_clean.launch_failed")
            messagebox.showerror("修复启动上下文", f"无法启动清理器：{error}", parent=self.root)
            return
        logger.info("manager.restart_clean requested flags=%s", flags)
        self.exit_desktopflow()

    def set_autostart(self):
        self.data["autostart"]=bool(self.auto.get())
        if self.auto.get():
            self.write_autostart_entry()
        elif STARTUP.exists(): STARTUP.unlink()
        save(self.data); self.refresh()
    @staticmethod
    def write_autostart_entry():
        """Login must enter through the manager so the tray is always alive."""
        STARTUP.parent.mkdir(parents=True,exist_ok=True)
        STARTUP.write_bytes(('@echo off\r\nchcp 65001 >nul\r\nstart "" ' + subprocess.list2cmdline(command("manager", "--start")) + '\r\n').encode("utf-8"))
    def set_tray(self):
        self.data["minimize_to_tray"]=bool(self.tray.get()); save(self.data)
    @staticmethod
    def tray_image():
        try:
            image = Image.open(ICON_PNG).convert("RGBA")
            image.thumbnail((64, 64), Image.Resampling.LANCZOS)
            return image
        except OSError:
            pass
        image=Image.new("RGBA",(64,64),(0,0,0,0)); draw=ImageDraw.Draw(image)
        draw.rounded_rectangle((5,5,59,59),radius=15,fill="#101827",outline="#7ee6ff",width=3)
        draw.rectangle((17,18,47,23),fill="#7ee6ff"); draw.rectangle((17,29,41,34),fill="#a98bff"); draw.rectangle((17,40,35,45),fill="#68d8a7")
        return image
    def show_manager(self, *_args):
        self.tray_actions.put(("show", None))
    def tray_arrange_current(self, *_args):
        self.tray_actions.put(("arrange-current", None))
    def tray_move_and_arrange(self, target: str):
        return lambda *_args: self.tray_actions.put(("move-and-arrange", target))
    def enqueue_tray_action(self, action: str):
        return lambda *_args: self.tray_actions.put((action, None))
    def process_tray_actions(self):
        """Run all tray commands on Tk's main thread, never pystray's thread."""
        while True:
            try: action, target = self.tray_actions.get_nowait()
            except queue.Empty: break
            if action == "show":
                self.reveal_window()
                self.root.focus_force()
            elif action == "window-moved":
                self.record_window_position(target)
            elif action == "display-change":
                if self._display_recovery_job is not None:
                    self.root.after_cancel(self._display_recovery_job)
                self._display_recovery_job = self.root.after(250, self.recover_window_position)
            elif action == "tray-result":
                icon, registered, detail = target
                if icon is not self.tray_icon:
                    continue
                self._tray_ready = bool(registered and icon.registered and icon.worker_alive())
                if self._tray_ready:
                    self._tray_attempt = 0
                    if self._tray_fallback_job is not None:
                        self.root.after_cancel(self._tray_fallback_job)
                        self._tray_fallback_job = None
                    self.tray_status.set("已连接系统托盘")
                    if hasattr(self, "retry_button"):
                        self.retry_button.pack_forget()
                else:
                    logger.warning("tray.unavailable detail=%s", detail)
                    self.tray_status.set("通知区域暂不可用，正在自动重连…")
                    self.schedule_tray_fallback()
            elif action == "enable":
                self.enable_app()
            elif action == "arrange-current":
                self.apply_monitor_and_arrange()
            elif action == "move-and-arrange":
                self.apply_monitor_and_arrange(target or "primary")
            elif action == "stop":
                self.stop_app()
            elif action == "check-update":
                self.reveal_window()
                self.check_for_updates()
            elif action == "repair-public-icons":
                try:
                    from public_desktop_icons import launch_elevated
                    launch_elevated()
                except Exception as exc:
                    messagebox.showerror("公共桌面权限", str(exc), parent=self.root)
            elif action == "update-result":
                self.handle_update_result(target)
            elif action == "health-result":
                self._health_pending = False
                self._online_cached = bool(target)
                self.update_status_controls(bool(target))
            elif action in ("settings-result", "preferences-result", "enable-result", "stop-result", "arrange-result"):
                self.finish_overlay_action(action.removesuffix("-result"), target)
                if getattr(self, "_closed", False):
                    return
            elif action == "update-error":
                self.handle_update_error(str(target))
            elif action == "update-ready":
                self.apply_downloaded_update(str(target)); return
            elif action == "restart-clean":
                self.restart_clean(); return
            elif action == "exit":
                self.exit_desktopflow(); return
        if self.root.winfo_exists(): self.root.after(80, self.process_tray_actions)
    def tray_menu_items(self):
        monitors = self.monitor_choices_for_manager()
        monitor_menu = pystray.Menu(*(
            pystray.MenuItem(label, self.tray_move_and_arrange(target))
            for label, target in monitors.items()
        ))
        return (
            pystray.MenuItem("打开 DESKFLOW 管理器",self.show_manager,default=True),
            pystray.MenuItem("启用桌面整理",self.enqueue_tray_action("enable")),
            pystray.MenuItem("当前屏幕弹性重排",self.tray_arrange_current),
            pystray.MenuItem("移动全部到指定屏幕并弹性排版",monitor_menu),
            pystray.MenuItem("暂停并显示原生图标",self.enqueue_tray_action("stop")),
            pystray.MenuItem("修复启动上下文并重启（system:448 时用）",self.enqueue_tray_action("restart-clean")),
            pystray.MenuItem("修复公共桌面重复图标（需要管理员确认）",self.enqueue_tray_action("repair-public-icons")),
            pystray.MenuItem("检查 GitHub Release 更新",self.enqueue_tray_action("check-update")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出 DESKFLOW",self.enqueue_tray_action("exit")),
        )
    def ensure_tray(self):
        if self.tray_icon and self.tray_icon.worker_alive():
            return self._tray_ready and self.tray_icon.registered
        # Rebuild on every open, so monitors added during an RDP session are
        # available immediately without restarting the tray manager.
        menu=pystray.Menu(self.tray_menu_items)
        self._tray_ready = False
        try:
            self.tray_icon=RegisteredTrayIcon("DESKFLOW",self.tray_image(),"DESKFLOW 智能桌面整理",menu,
                report=lambda icon, ready, detail: self.tray_actions.put(("tray-result", (icon, ready, detail))))
            self.tray_icon.run_detached()
        except Exception as exc:
            logger.exception("tray.create failed")
            self.tray_icon = None
            self.tray_status.set(f"托盘创建失败，正在重连：{exc}")
        return False

    def retry_tray(self):
        """Explicit user retry; reuse a living thread, replace only a dead one."""
        self.tray_status.set("正在重试通知区域图标…")
        if self.tray_icon and self.tray_icon.worker_alive():
            if not self.tray_icon.retry_registration():
                self.tray_status.set("托盘线程尚未就绪，请稍后重试")
            return
        self.ensure_tray()

    def hide_to_tray(self):
        if self.tray.get():
            self.set_window_visibility(False)
            self.root.withdraw()
            if not self.ensure_tray():
                self.schedule_tray_fallback()
        else: self.exit_desktopflow()
    def exit_desktopflow(self):
        self._after_stop = self.close_manager
        self.stop_app()

    def close_manager(self):
        if self.tray_icon: self.tray_icon.stop(); self.tray_icon=None
        self._closed = True
        self.root.destroy()
    def uninstall(self):
        if FROZEN:
            subprocess.Popen([str(APP_ROOT / "unins000.exe")])
            self.exit_desktopflow()
            return
        if not messagebox.askyesno("确认卸载","将关闭整理器并删除它的本机配置和自动启动入口；不会删除桌面文件。是否继续？",parent=self.root): return
        self._after_stop = self.remove_entries
        self.stop_app()

    def remove_entries(self):
        if STARTUP.exists(): STARTUP.unlink()
        if DESKTOP_SHORTCUT.exists(): DESKTOP_SHORTCUT.unlink()
        self.remove_context_menu()
        if STATE.exists(): STATE.unlink()
        self.data={"installed":False,"pid":None,"autostart":False}; save(self.data); self.auto.set(False); self.refresh()
def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--install",action="store_true")
    parser.add_argument("--start",action="store_true",help="start the manager and desktop blocks")
    parser.add_argument("--show", action="store_true", help="show the manager window")
    parser.add_argument("--log-level", choices=("debug", "info", "warn", "error"), help="enable local 200 KiB rotating diagnostics beside the program")
    args,_unknown=parser.parse_known_args()
    configure_logging(args.log_level, role="manager")
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateEventW.restype = ctypes.c_void_p
    kernel32.SetEvent.argtypes = [ctypes.c_void_p]
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    show_event = kernel32.CreateEventW(None, False, False, "Local\\DeskflowOrganizer.ShowManager")
    if not show_event:
        raise ctypes.WinError()
    kernel32.SetLastError(0)
    instance_mutex = kernel32.CreateMutexW(None, False, "Local\\DeskflowOrganizer.Manager")
    if not instance_mutex or kernel32.GetLastError() == 183:
        # A tray manager already owns the lifecycle.  The organizer itself has
        # a second mutex, so a double click can never create duplicate blocks.
        if instance_mutex and args.show:
            kernel32.SetEvent(show_event)
        if instance_mutex:
            kernel32.CloseHandle(instance_mutex)
        kernel32.CloseHandle(show_event)
        raise SystemExit(0)
    try:
        manager=Manager()
        def poll_show_request():
            if kernel32.WaitForSingleObject(show_event, 0) == 0:
                manager.show_manager()
            if manager.root.winfo_exists():
                manager.root.after(80, poll_show_request)
        manager.root.after(80, poll_show_request)
        if args.show:
            manager.root.after_idle(manager.show_manager)
        if FROZEN: print('Manager initialized.', flush=True)
        if args.install or (args.start and not manager.data.get("installed")):
            manager.install_app()
            if FROZEN: print('Manager installation entries registered.', flush=True)
        if args.install or args.start:
            manager.enable_app()
            if FROZEN: print('Overlay start requested.', flush=True)
        manager.root.mainloop()
    finally:
        kernel32.CloseHandle(instance_mutex)
        kernel32.CloseHandle(show_event)

if __name__ == "__main__":
    main()
