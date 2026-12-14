"""Every ``cmds`` name and flag mayatk writes is one Maya has.

Runs ``check_cmds_syntax.py`` (names by ``whatIs``, each flag by Maya's own
parser) over ``mayatk/mayatk`` in a mayapy of its own, once for the module.
The check executes every command it probes, so it works in an app folder of
its own: nothing it saves, renders or playblasts may reach the folder of the
person whose machine this is.
"""
import os
import subprocess
import unittest
from pathlib import Path

import pythontk as ptk

from base_test import QuickTestCase, child_python

TEST_DIR = Path(__file__).resolve().parent
CHECKER = TEST_DIR / "check_cmds_syntax.py"


class TestEveryCmdsNameAndFlagIsMayas(QuickTestCase):
    """One run of the check, shared by the tests below."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.store = ptk.TempArtifacts.scoped("mtk_cmds_syntax_test")
        # Stands in for the person's Maya folder: the check must leave it alone.
        cls.app_dir = Path(cls.store.dir_path("persons_maya"))
        env = dict(os.environ, MAYA_APP_DIR=str(cls.app_dir))
        cls.proc = subprocess.run(
            [child_python(), str(CHECKER), "mayatk/mayatk"],
            capture_output=True,
            text=True,
            timeout=600,
            cwd=cls.store.dir_path("cwd"),
            env=env,
        )

    @classmethod
    def tearDownClass(cls):
        cls.store.cleanup()
        super().tearDownClass()

    def test_mayatk_writes_only_names_and_flags_maya_has(self):
        self.assertEqual(self.proc.returncode, 0, self.proc.stdout[-3000:])
        self.assertIn("PASS - all commands and flags accepted by Maya", self.proc.stdout)

    def test_the_probes_write_nothing_into_the_maya_folder_they_start_in(self):
        """A probe is a real call: ``workspace(saveWorkspace=True)``, a
        playblast and a render each write a file. Measured before the check
        took a folder of its own: ``True.avi``, ``scenes/True``,
        ``images/True.png`` and a rewritten ``workspace.mel`` in the default
        project of whoever ran it."""
        project = self.app_dir / "projects"
        written = sorted(str(p.relative_to(self.app_dir)) for p in project.rglob("*") if p.is_file())
        self.assertEqual(written, [])


if __name__ == "__main__":
    unittest.main()
