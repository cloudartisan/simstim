"""Exercise the R5 overlay, not the original room adapter."""
import importlib.util
from pathlib import Path
import unittest
import zlib


path = (Path(__file__).resolve().parents[2] / 'pilots/december-2026/r5/bridge'
        / 'wireless-control/room_voice.py')
spec = importlib.util.spec_from_file_location('r5_room_voice', path)
assert spec is not None and spec.loader is not None
room = importlib.util.module_from_spec(spec)
spec.loader.exec_module(room)


class Wire:
    def __init__(self):
        self.pcm = bytes(320)
        self.output = []
        self.lines = iter((f'ROOM_PCM 00000001 320 {zlib.crc32(self.pcm):08x}',
                           'ROOM_READY 00000001', 'ROOM_PLAYED 00000001'))

    def write(self, data):
        self.output.append(data)

    def readline(self, **kwargs):
        return next(self.lines).encode()

    def read_exact(self, length, **kwargs):
        assert length == len(self.pcm)
        return self.pcm


class RoomDiagnosticTests(unittest.TestCase):
    def test_spoken_switch_to_flatline_uses_specialist_profile(self):
        adapter = room.Room(None, None, None)
        self.assertEqual(adapter.intent('Switch to Flatline'), ('again', ''))
        self.assertEqual(adapter.intent('what is two plus two?'), ('flatline', 'what is two plus two'))
        self.assertEqual(adapter.intent('Switch to Flatline, what is two plus two?'),
                         ('flatline', 'what is two plus two'))

    def test_failure_reports_only_fixed_stage_and_keeps_existing_failure(self):
        failure = TimeoutError('test-private-content')

        def fail(*args):
            raise failure

        for stage in ('recognise', 'answer', 'render'):
            with self.subTest(stage=stage):
                wire = Wire()
                adapter = room.Room(fail if stage == 'recognise' else lambda pcm: 'what is ice',
                                    fail if stage == 'answer' else lambda *args: 'Frozen water.',
                                    fail if stage == 'render' else lambda *args: bytes(320))
                with self.assertLogs('simstim.room', level='WARNING') as captured:
                    with self.assertRaises(TimeoutError) as raised:
                        adapter.exchange(wire, '00000001', 'wifi')
                self.assertIs(raised.exception, failure)
                self.assertEqual(captured.output, [f'WARNING:simstim.room:room turn failed: {stage}'])
                self.assertFalse(any(frame.startswith(b'ROOM_SAY') for frame in wire.output))
                self.assertIsNone(adapter.foreground)

    def test_success_has_no_failure_log(self):
        adapter = room.Room(lambda pcm: 'what is ice', lambda *args: 'Frozen water.',
                            lambda *args: bytes(320))
        with self.assertNoLogs('simstim.room', level='WARNING'):
            self.assertEqual(adapter.exchange(Wire(), '00000001', 'wifi'), 'played')
