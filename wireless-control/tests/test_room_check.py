import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from service import Control, WirelessError


class Peer:
    def __init__(self, reply):
        self.reply = reply
        self.writes = []

    def write(self, data):
        self.writes.append(data)

    def readline(self, **kwargs):
        reply, self.reply = self.reply, b''
        return reply


class RoomCheck(unittest.TestCase):
    def test_one_fresh_sensor_request_preserves_zero_as_a_reading(self):
        peer = Peer(b'AMBIENT OK 0 0\n')
        result = Control().execute(peer, 'room-check')
        self.assertEqual(peer.writes, [b'AMBIENT_LIGHT\n'])
        self.assertEqual(result, {'source': 'ltr553', 'ch0_counts': 0, 'ch1_counts': 0})

    def test_unavailable_and_malformed_are_not_darkness(self):
        for reply in (b'AMBIENT ERROR\n', b'AMBIENT OK 65536 1\n', b'AMBIENT OK 1 -1\n'):
            with self.subTest(reply=reply), self.assertRaisesRegex(WirelessError, 'ambient light'):
                Control().execute(Peer(reply), 'room-check')