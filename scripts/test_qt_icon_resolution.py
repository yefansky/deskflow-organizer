"""Shortcut icon source resolution and indexed Windows resource extraction."""
import os
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
