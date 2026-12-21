"""IND-010: transfer private dated packages without the Drive client."""
from datetime import date
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_claude_previous_package_20261219 as fixture
import gi_local_handoff as handoff


class PrivateTransfer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.source = root / 'source'
        self.archive = root / 'archive'
        self.owner = root / 'owner'
        self.source.mkdir()
        self.day = date(2026, 12, 10)
        self.write()

    def write(self):
        self.parts = fixture.delivered(self.day, [fixture.case('x', 'Próba')])
        self.digest = sha256(self.parts['MANIFEST.json']).hexdigest()
        for name, value in self.parts.items():
            (self.source / name).write_bytes(value)

    def test_roundtrip(self):
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            for status in ('COPIED_PRIVATE', 'IDENTICAL'):
                self.assertEqual(handoff.transfer(self.source, self.archive, self.day, self.digest), status)
            stored = self.archive / self.day.isoformat()
            self.assertEqual(handoff.transfer(stored, self.owner, self.day, self.digest), 'COPIED_PRIVATE')
            copied = self.owner / self.day.isoformat()
            self.assertEqual({p.name: p.read_bytes() for p in copied.iterdir()}, self.parts)

    def test_preserve_conflict(self):
        handoff.transfer(self.source, self.archive, self.day, self.digest)
        dest = self.archive / self.day.isoformat() / 'GI_PAKIET.md'
        dest.write_bytes(b'other')
        with self.assertRaises(ValueError):
            handoff.transfer(self.source, self.archive, self.day, self.digest)
        self.assertEqual(dest.read_bytes(), b'other')

    def test_incomplete_or_wrong_receipt(self):
        with self.assertRaisesRegex(ValueError, 'Unexpected manifest'):
            handoff.transfer(self.source, self.archive, self.day, '0'*64)
        ticket = self.source / 'REDAKCJA_READY.json'
        ticket.write_bytes(b'{}')
        with self.assertRaisesRegex(ValueError, 'Incomplete handoff'):
            handoff.transfer(self.source, self.archive, self.day, self.digest)
        ticket.unlink()
        with self.assertRaises(FileNotFoundError):
            handoff.transfer(self.source, self.archive, self.day, self.digest)
        self.assertFalse(self.archive.exists())

    def test_unpinned_during_approved_window(self):
        self.day = date(2026, 12, 18)
        self.write()
        with self.assertRaises(SystemExit):
            handoff.transfer(self.source, self.archive, self.day, self.digest)
        self.assertFalse(self.archive.exists())

    def test_same_target_and_interrupted_copy(self):
        self.source = self.source.rename(self.source.parent / self.day.isoformat())
        with self.assertRaisesRegex(ValueError, 'separate'):
            handoff.transfer(self.source, self.source.parent, self.day, self.digest)
        with patch.object(Path, 'rename', side_effect=OSError('interrupted')), self.assertRaises(OSError):
            handoff.transfer(self.source, self.archive, self.day, self.digest)
        self.assertEqual(list(self.archive.iterdir()), [])
