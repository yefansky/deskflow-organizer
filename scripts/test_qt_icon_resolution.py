"""Shortcut icon source resolution and indexed Windows resource extraction."""
import os
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtGui import QImage

from qt_desktop import QtOrganizerUI


class ShortcutIconResolutionTests(unittest.TestCase):
    def test_parse_icon_location_expands_environment_and_preserves_index(self):
        source, index = QtOrganizerUI.parse_icon_location(
            r"%SystemRoot%\System32\SHELL32.dll,161"
        )
        self.assertEqual(Path(source), Path(os.environ["SystemRoot"]) / "System32" / "SHELL32.dll")
        self.assertEqual(index, 161)

    def test_parse_icon_location_supports_negative_resource_id_and_commas(self):
        source, index = QtOrganizerUI.parse_icon_location(r'"G:\icons,archive\app.dll",-42')
        self.assertEqual(source, r"G:\icons,archive\app.dll")
        self.assertEqual(index, -42)

    def test_parse_empty_or_unindexed_location(self):
        self.assertEqual(QtOrganizerUI.parse_icon_location(None), (None, 0))
        self.assertEqual(QtOrganizerUI.parse_icon_location(r'"G:\icons\app.ico"'), (r"G:\icons\app.ico", 0))

    def test_reads_lnk_icon_location_without_launching_target(self):
        from win32com.client import Dispatch

        with tempfile.TemporaryDirectory() as temp_dir:
            path = str(Path(temp_dir) / "indexed-icon.lnk")
            shortcut = Dispatch("WScript.Shell").CreateShortcut(path)
            shortcut.TargetPath = os.environ.get("ComSpec", r"C:\Windows\System32\cmd.exe")
            shortcut.IconLocation = r"%SystemRoot%\System32\SHELL32.dll,161"
            shortcut.Save()

            source, index = QtOrganizerUI.shortcut_icon_source(path)

        self.assertEqual(Path(source), Path(os.environ["SystemRoot"]) / "System32" / "SHELL32.dll")
        self.assertEqual(index, 161)

    def test_loads_project_ico_and_indexed_system_dll_icons(self):
        project_ico = Path(__file__).resolve().parents[1] / "assets" / "deskflow-icon-v1.ico"
        shell_dll = Path(os.environ["SystemRoot"]) / "System32" / "SHELL32.dll"

        ico_image = QtOrganizerUI.icon_image_from_source(str(project_ico), 0)
        system_image = QtOrganizerUI.icon_image_from_source(str(shell_dll), 161)

        self.assertFalse(ico_image.isNull())
        self.assertGreater(ico_image.width(), 0)
        self.assertFalse(system_image.isNull())
        self.assertGreater(system_image.width(), 0)

    def test_ico_uses_requested_size(self):
        project_ico = Path(__file__).resolve().parents[1] / "assets" / "deskflow-icon-v1.ico"
        image = QtOrganizerUI.icon_image_from_source(str(project_ico), 0, 48)
        self.assertEqual((image.width(), image.height()), (48, 48))

    def test_worker_scales_small_images_and_preserves_aspect_ratio(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = str(Path(temp_dir) / "wide.png")
            image = QImage(16, 8, QImage.Format.Format_ARGB32)
            image.fill(0xff336699)
            self.assertTrue(image.save(source))
            worker = SimpleNamespace(
                _icon_stop=threading.Event(), _icon_requests=queue.Queue(),
                _icon_results=queue.Queue(),
                shortcut_icon_source=lambda path: (source, 0),
                icon_image_from_source=QtOrganizerUI.icon_image_from_source,
            )
            thread = threading.Thread(target=QtOrganizerUI._load_icons, args=(worker,))
            thread.start()
            try:
                worker._icon_requests.put((("sample.lnk", 40), 0, time.perf_counter()))
                key, version, result, _ = worker._icon_results.get(timeout=5)
                self.assertEqual(key, ("sample.lnk", 40))
                self.assertEqual((result.width(), result.height()), (40, 20))
                self.assertEqual(result.pixelColor(0, 0).name(), "#336699")
            finally:
                worker._icon_stop.set()
                thread.join(timeout=5)
            self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
