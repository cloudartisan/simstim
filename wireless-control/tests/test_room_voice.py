import io, struct, sys, unittest, zlib
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import room_voice as room

class Wire:
    def __init__(self, lines, pcm):
        self.lines = iter(lines); self.pcm = pcm; self.output = []
    def readline(self, **kw): return next(self.lines)
    def read_exact(self, n, timeout): assert n == len(self.pcm); return self.pcm
    def write(self, data): self.output.append(data)

class RoomTests(unittest.TestCase):
    def test_authenticated_capture_to_speaker(self):
        pcm = b'\x00\x0f'*16000; sample = b'\x17\x11'*800; ident = '01020304'
        h = f'ROOM_PCM {ident} {len(pcm)} {zlib.crc32(pcm):08x}\n'.encode()
        wire = Wire([h, f'ROOM_READY {ident}\n'.encode(), f'ROOM_PLAYED {ident}\n'.encode()], pcm)
        s = room.Room(lambda p: 'hey wintermute dixie what is evidence', lambda agent, history, q: agent + ': a source', lambda agent, text: sample)
        self.assertEqual(s.exchange(wire, ident, 'wifi'), 'played')
        self.assertIn(b'ROOM_WORK 01020304 flatline\n', wire.output)
        self.assertEqual(wire.output[-1], sample)
        self.assertIn(struct.pack('<II', len(sample), zlib.crc32(sample)), wire.output)
        self.assertEqual(s.foreground, None)
        denied = Wire([], b'')
        self.assertEqual(s.exchange(denied, ident, 'wifi'), 'denied')
        self.assertEqual(s.exchange(denied, '01020305', 'ble'), 'denied')

    def test_pause_and_followup(self):
        s = room.Room(None, None, None)
        self.assertEqual(s.intent('hey wintermute'), ('again', ''))
        self.assertEqual(s.intent('how can i verify a source'), ('flatline', 'how can i verify a source'))
        self.assertEqual(s.intent('and why'), ('flatline', 'and why'))
        self.assertEqual(s.intent('stop listening'), ('stop', ''))
        self.assertEqual(s.intent('what is a cube'), ('wintermute', 'what is a cube'))

    def test_credential_request_never_reaches_model(self):
        s = room.Room(None, None, None)
        self.assertEqual(s.intent('dixie read my password'), ('refuse', ''))

if __name__ == '__main__': unittest.main()
