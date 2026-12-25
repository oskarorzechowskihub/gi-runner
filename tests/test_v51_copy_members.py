"""IND-009. Pliki kopii mają należeć do katalogu kopii."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from test_claude_v51_kopie_lokalne_20261222 import Store
from runner.local_copies import FILES, MANIFEST, CopyError, restore, verdict


@unittest.skipUnless(sys.platform == "linux", "symlinks without elevated privileges, named pipes")
class Members(Store):
    def test_link_outside_is_not_a_backup_member(self):
        for name in (MANIFEST, *FILES):
            with self.subTest(name=name):
                self.slot()
                copy = self.folder / self.make()["name"]
                outside = self.base / name
                member = copy / name
                member.rename(outside)
                member.symlink_to(outside)
                self.assertEqual(verdict(copy), "DAMAGED")
                with self.assertRaisesRegex(CopyError, "NONE_USABLE"):
                    restore(self.folder, self.base / "new")
                self.assertFalse((self.base / "new").exists())
                self.assertTrue(outside.is_file())

    def test_pipe_in_a_copy_stops_neither_recovery_nor_the_next_copy(self):
        """Potok bez piszącego zawiesza otwarcie na zawsze, więc program działa w osobnym procesie z limitem czasu."""
        for name in (MANIFEST, *FILES):
            with self.subTest(name=name):
                self.slot()
                first = self.make()["name"]
                self.slot()
                broken = self.folder / self.make()["name"]
                member, aside = broken / name, self.base / name
                member.rename(aside)
                os.mkfifo(member)
                self.assertEqual(self.apart(f"restore(folder, data.with_name('nowa-{name}'))"), {"name": first, "damaged": [broken.name]})
                self.slot()
                self.assertEqual(self.apart("make(data, folder, hours=0, keep=8)")["damaged"], [broken.name])
                member.unlink()
                aside.rename(member)

    def apart(self, call):
        code = ("import json, sys; from pathlib import Path; from runner.local_copies import make, restore; data, folder = map(Path, sys.argv[1:]); "
                f"said = {call}; print(json.dumps({{key: said[key] for key in ('name', 'damaged')}}))")
        done = subprocess.run([sys.executable, "-B", "-c", code, str(self.data), str(self.folder)], cwd=Path(__file__).parents[1],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)
