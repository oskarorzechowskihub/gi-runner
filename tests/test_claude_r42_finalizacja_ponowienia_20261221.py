"""GI-I31: finalizacja projekcji ponawia odczyt wskaźnika, który chwilowo jest jeszcze stanem sprzed projekcji.

Przyczyna (audyt Codexa A–D, 21 XII 2026): `Project-GiDrive.py finalize` ma sześć odczytów (READBACK_DELAYS 0, 2, 5, 10,
20, 35 s), ale pętla kończyła się po pierwszym powrocie `recover`, także gdy wskaźnik był jeszcze `before_pointer`
(recover → None). Ponawiana była tylko `ProjectionReadPending` (publiczny odczyt). Chwilowo stary odczyt wskaźnika kończył
zadanie odmową „GI pointer has not advanced” po jednym odczycie, bez przewidzianego czekania.

Oczekiwanie (zapisane przed poprawką; atrapa ledgera, inspekcji, snu; bez sieci):
- wskaźnik stary dwa razy, potem nowy → pokwitowanie z pełnej weryfikacji po trzecim odczycie, przerwy 2 i 5 s;
- wskaźnik stale stary → wszystkie sześć odczytów i przerwy 2, 5, 10, 20, 35 s, potem ta sama odmowa (trwała intencja
  zachowana: brak zapisu do ledgera);
- trwała niezgodność (obca generacja: recover zgłasza ValueError) nadal kończy od razu, bez kolejnych odczytów;
- dotychczasowe ponawianie ProjectionReadPending bez zmian.
"""
from __future__ import annotations

import io
import json
import runpy
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
job = runpy.run_path(str(TOOLS / "Project-GiDrive.py"))
MAIN = job["main"]
REAL_RECOVER = job["recover"]
PENDING = {"generation": "2", "edition_date": "2026-12-20", "before_pointer": "old"}


class FinalizeRetries(unittest.TestCase):
    def finalize(self, pointers, *, foreign=(), pending_reads=0):
        """Uruchamia `finalize` z kolejnymi odczytami wskaźnika `pointers` (ostatni się powtarza)."""
        reads = list(pointers)
        self.pointer_calls = 0
        self.sleeps: list[float] = []
        self.verified: list[str] = []
        pending_left = [pending_reads]

        def pointer():
            self.pointer_calls += 1
            return reads.pop(0) if len(reads) > 1 else reads[0]

        def recover(ledger, inspection, pending, current, now):
            if current == pending["before_pointer"]:
                return REAL_RECOVER(ledger, inspection, pending, current, now)       # rzeczywista gałąź: None
            if current in foreign:
                raise ValueError("Pointer names a foreign generation")
            if pending_left[0]:
                pending_left[0] -= 1
                raise job["ProjectionReadPending"]("Public endpoint has not adopted the intended GI generation")
            self.verified.append(current)                                           # pełna weryfikacja (atrapa)
            return {"status": "PROMOTED", "pointer": current}

        self.ledger = MagicMock()
        self.ledger.pending.return_value = dict(PENDING)
        inspection = MagicMock()
        inspection.pointer.side_effect = pointer
        out = io.StringIO()
        patches = {"serialized_job": lambda: None, "drive_ledger": lambda: (self.ledger, None, None),
                   "Inspection": lambda: inspection, "recover": recover, "sleep": self.sleeps.append}
        with patch.dict(MAIN.__globals__, patches), patch.object(sys, "argv", ["Project-GiDrive.py", "finalize", "--date", "2026-12-20"]), \
                redirect_stdout(out):
            MAIN()
        return out.getvalue()

    def ledger_writes(self) -> list[str]:
        return [name for name, _args, _kwargs in self.ledger.method_calls if name != "pending"]

    def test_a_stale_pointer_is_read_again_until_it_advances(self) -> None:
        printed = self.finalize(["old", "old", "new"])
        self.assertEqual(json.loads(printed), {"status": "PROMOTED", "pointer": "new"})
        self.assertEqual(self.pointer_calls, 3)
        self.assertEqual(self.sleeps, [2, 5])
        self.assertEqual(self.verified, ["new"])

    def test_a_pointer_that_never_advances_uses_every_planned_read_then_holds(self) -> None:
        with self.assertRaisesRegex(SystemExit, "GI pointer has not advanced; retain the durable intent"):
            self.finalize(["old"])
        self.assertEqual(self.pointer_calls, 6)
        self.assertEqual(self.sleeps, [2, 5, 10, 20, 35])
        self.assertEqual(self.verified, [])
        self.assertEqual(self.ledger_writes(), [])

    def test_a_foreign_generation_still_stops_at_once(self) -> None:
        with self.assertRaisesRegex(SystemExit, "foreign generation"):
            self.finalize(["old", "other"], foreign=("other",))
        self.assertEqual(self.pointer_calls, 2)
        self.assertEqual(self.sleeps, [2])
        self.assertEqual(self.verified, [])

    def test_a_pending_public_read_is_still_retried(self) -> None:
        printed = self.finalize(["new"], pending_reads=2)
        self.assertEqual(json.loads(printed)["pointer"], "new")
        self.assertEqual(self.pointer_calls, 3)
        self.assertEqual(self.sleeps, [2, 5])

    def test_the_first_read_that_advances_needs_no_wait(self) -> None:
        printed = self.finalize(["new"])
        self.assertEqual(json.loads(printed)["pointer"], "new")
        self.assertEqual((self.pointer_calls, self.sleeps), (1, []))


if __name__ == "__main__":
    unittest.main()
