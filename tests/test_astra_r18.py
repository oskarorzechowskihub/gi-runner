"""An interrupted export may still fail to flush buffered data on close."""
import errno
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gi_sources.audit_export import write_jsonl


class InterruptedExport(unittest.TestCase):
    def test_close_error_during_cancellation(self):
        original = tempfile.NamedTemporaryFile

        def full_disk(**options):
            stream = original(**options)
            close = stream.close

            def fail_close():
                close()
                raise OSError(errno.ENOSPC, "buffered flush failed")

            stream.close = fail_close
            return stream

        def interrupted():
            yield {"event": "partial"}
            raise InterruptedError("cancel")

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "out.jsonl"
            path.write_bytes(b"previous\n")
            with patch.object(tempfile, "NamedTemporaryFile", full_disk), self.assertRaises(OSError) as error:
                write_jsonl(interrupted(), path)
            self.assertEqual(error.exception.errno, errno.ENOSPC)
            self.assertIsInstance(error.exception.__context__, InterruptedError)
            self.assertEqual(path.read_bytes(), b"previous\n")
            self.assertEqual(list(path.parent.glob("*.tmp")), [])
            self.assertEqual(write_jsonl([{"event": "complete"}], path), 1)
            self.assertEqual(path.read_bytes(), b'{"event":"complete"}\n')
