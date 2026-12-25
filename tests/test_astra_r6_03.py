"""IND-009. Zgodność zapisu kolejnego kwadransa po restore."""
from runner.local_runtime import LocalRuntime
from test_astra_r6_02 import Copies, c, changed


class Ledger(Copies):
    def test_incompatible_slots(self):
        self.slot()
        self.save()
        self.slot()
        new = self.folder / self.save()["name"]
        changed(new, c.LEDGER, "ALTER TABLE slots ADD COLUMN extra TEXT")
        target = self.root / "test"
        with self.assertRaisesRegex(c.CopyError, "^LOCAL_COPY_SCHEMA_UNSUPPORTED$"):
            c.restore(self.folder, target)
        self.assertFalse(target.exists())
        self.assertEqual(c.states(self.source, self.folder)[new.name], "SCHEMA_UNSUPPORTED")
        changed(new, c.LEDGER, "ALTER TABLE slots DROP COLUMN extra")
        self.assertEqual(self.restart()["name"], new.name)
        self.slot()
        with self.runtime(self.root / "restored") as run:
            self.assertEqual(run.run_slot()["status"], "IDLE")
        self.assertEqual(LocalRuntime.status(self.source), LocalRuntime.status(self.root / "restored"))
