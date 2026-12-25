"""Independent acceptance of Astra R18: the system itself refuses the write, nothing is patched."""
import tempfile
import unittest
from pathlib import Path

from gi_sources.audit_export import write_jsonl

try:
    import resource
except ImportError:                      # Windows
    resource = None


@unittest.skipIf(resource is None, "RLIMIT_FSIZE is not available on Windows")
class NoRoomLeft(unittest.TestCase):
    LIMIT = 4096                         # less than one stream buffer, so the refusal comes when the buffer is flushed

    def export(self, count, stop=None):
        def events():
            for number in range(count):
                yield {"number": number, "text": "x" * 250}
            if stop is not None:
                raise stop("stopped")

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "out.jsonl"
            path.write_bytes(b"previous\n")
            soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
            resource.setrlimit(resource.RLIMIT_FSIZE, (self.LIMIT, hard))
            try:
                with self.assertRaises(BaseException) as caught:
                    write_jsonl(events(), path)
            finally:
                resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
            self.assertEqual(path.read_bytes(), b"previous\n")
            self.assertEqual([item.name for item in Path(folder).iterdir()], ["out.jsonl"])
            return caught.exception

    def test_full_disk_at_the_end_of_an_ordinary_export(self):
        self.assertIsInstance(self.export(20), OSError)

    def test_full_disk_while_an_interrupted_export_closes(self):
        for stop in (InterruptedError, KeyboardInterrupt):
            with self.subTest(stop=stop.__name__):
                self.assertIsInstance(self.export(20, stop), OSError)

    def test_interruption_with_room_left_keeps_its_own_error(self):
        self.assertIsInstance(self.export(2, KeyboardInterrupt), KeyboardInterrupt)


if __name__ == "__main__":
    unittest.main()
