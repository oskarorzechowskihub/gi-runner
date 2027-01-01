"""V51-RUN-12: eksport dziennika ma te same bajty na każdym systemie.

Przyczyna: plik był otwierany bez `newline`, więc na Windows każdy wiersz kończył się CRLF, a suma tego samego dziennika różniła
się od sumy z Linuksa. Wykrył to przebieg CI aplikacji GI na Windows (test_astra_r18). Tu Windows udaje plik, który przy braku
`newline` zapisuje CRLF, dlatego próba działa też na Linuksie.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gi_sources.audit_export import write_jsonl  # noqa: E402


class LineEndings(unittest.TestCase):
    def test_the_log_has_the_same_bytes_where_text_files_end_lines_with_crlf(self) -> None:
        original = tempfile.NamedTemporaryFile

        def windows(**options):
            options.setdefault("newline", "\r\n")
            return original(**options)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "out.jsonl"
            with patch.object(tempfile, "NamedTemporaryFile", windows):
                self.assertEqual(write_jsonl([{"event": "ą"}, {"event": "b\n"}], path), 2)
            self.assertEqual(path.read_bytes(), '{"event":"ą"}\n{"event":"b\\n"}\n'.encode())


if __name__ == "__main__":
    unittest.main()
