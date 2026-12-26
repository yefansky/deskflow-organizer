"""Windows z-order regression using an invisible desktop and a synthetic shell."""
import os
from pathlib import Path
import subprocess
import sys
import unittest


@unittest.skipUnless(sys.platform == "win32", "requires Windows")
class DesktopOrderTests(unittest.TestCase):
    def test_hover_and_reshow_stay_below_normal_window(self):
        import ctypes
        import win32event
        import win32process

        user = ctypes.windll.user32
        user.CreateDesktopW.restype = ctypes.c_void_p
        name = f"DeskflowTest{os.getpid()}"
        desktop = user.CreateDesktopW(name, None, None, 0, 0x1ff, None)
        if not desktop:
            self.skipTest("cannot isolate a Windows desktop")
        try:
            startup = win32process.STARTUPINFO()
            startup.lpDesktop = "winsta0\\" + name
            cmd = subprocess.list2cmdline([sys.executable, str(Path(__file__).resolve()), "--probe"])
            process, thread, *_ = win32process.CreateProcess(
                None, cmd, None, None, False, 0, None, None, startup)
            thread.Close()
            try:
                if win32event.WaitForSingleObject(process, 15000) != 0:
                    win32process.TerminateProcess(process, 1)
                    self.fail("isolated Qt window test timed out")
                self.assertEqual(win32process.GetExitCodeProcess(process), 0)
            finally:
                process.Close()
        finally:
            user.CloseDesktop(ctypes.c_void_p(desktop))


def probe():
    os.environ["QT_QPA_PLATFORM"] = "windows"
    import win32gui as gui
    import win32con
    from qt_desktop import QApplication, PanelWindow, QWidget, Qt, TipBubble

    class Panel(QWidget):
        nativeEvent = PanelWindow.nativeEvent

        def font_size(self):
            return 10

    app = QApplication([])
    desktop = QWidget()
    desktop.show()
    panel = Panel(None, Qt.WindowType.Tool | Qt.WindowType.WindowDoesNotAcceptFocus
                  | Qt.WindowType.FramelessWindowHint)
    panel.controller = panel
    panel.setGeometry(30, 30, 180, 200)
    panel.show()
    hwnd = int(panel.winId())
    gui.SetWindowLong(hwnd, win32con.GWL_HWNDPARENT, int(desktop.winId()))
    normal = QWidget()
    normal.show()
    app.processEvents()
    bubble = TipBubble(panel)
    front = int(normal.winId())
    gui.SetWindowPos(front, win32con.HWND_TOP, 0, 0, 0, 0, win32con.SWP_NOSIZE | win32con.SWP_NOMOVE)

    def order():
        app.processEvents()
        handles = []
        gui.EnumWindows(lambda h, _: handles.append(h) if gui.IsWindowVisible(h) else None, None)
        return handles

    for _ in range(3):
        bubble.show_for(panel, "Example")
        z = order()
        assert z.index(front) < z.index(int(bubble.winId())) < z.index(hwnd)
        bubble.hide()
        panel.hide()
        panel.show()
        gui.SetWindowLong(hwnd, win32con.GWL_HWNDPARENT, int(desktop.winId()))
        panel.raise_()
        z = order()
        assert z.index(front) < z.index(hwnd)


if __name__ == "__main__":
    if "--probe" in sys.argv:
        probe()
    else:
        unittest.main()
