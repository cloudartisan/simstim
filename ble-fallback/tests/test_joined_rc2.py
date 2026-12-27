"""Join native k151 controls/RC2 to the real Wi-Fi/console PSK handlers.

No daemon listener or device is started: both channels use Unix socketpairs.
ESP TLS is replaced at its byte I/O boundary by Python's TLS 1.2 PSK client.
"""
import ctypes as C
import os
import select
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FW = ROOT / 'k151-standalone' / 'main'
sys.path.insert(0, str(HERE.parent / 'host'))
import dual_transport_daemon as dual

KEY = bytes(range(32))
PIN = 'a' * 64
SPEECH = b'\x01\x00' * 160
MIC = b'\xe8\x03' * (320 * 4) + bytes(320 * 2 * 72)
IO = C.CFUNCTYPE(C.c_int, C.c_int, C.c_void_p, C.c_size_t)
IDLE = C.CFUNCTYPE(None)


def compile_firmware(build):
    # Same extraction convention as k151-standalone/host/test_remote_lease.py.
    speaker = (FW / 'speaker.c').read_text()
    lo = speaker.index('static void controls(')
    hi = speaker.index('static bool speaker_tx_init(')
    (build / 'controls.inc').write_text(speaker[lo:hi])
    lo = speaker.index('static uint8_t *update_pcm;')
    mid = speaker.index('extern const uint8_t fail_clip[]')
    tail = speaker.index('static void tap_done(')
    hi = speaker.index('static void dispatch_look(')
    (build / 'tap.inc').write_text(speaker[lo:mid] + speaker[tail:hi])
    for header in ('esp_heap_caps.h', 'esp_random.h', 'esp_rom_crc.h', 'esp_timer.h',
                   'esp_tls.h', 'freertos/FreeRTOS.h', 'freertos/task.h',
                   'freertos/semphr.h', 'hal/usb_serial_jtag_ll.h',
                   'mbedtls/platform_util.h', 'mbedtls/ssl.h', 'simstim_public_config.h'):
        path = build / header
        path.parent.mkdir(exist_ok=True)
        path.touch()  # Boundary definitions live in the native fixture.
    binary = build / 'joined_rc2.so'
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-shared', '-fPIC',
                    '-Wl,-z,defs', '-I', FW, '-I', build, HERE / 'joined_rc2_harness.c',
                    FW / 'remote_wire.c', FW / 'remote_lease.c', '-lz', '-o', binary],
                   check=True, timeout=20, env={**os.environ, 'TMPDIR': str(build)})
    lib = C.CDLL(str(binary))
    lib.joined_start.argtypes = (IO, IO, IDLE)
    lib.joined_run.argtypes = (C.c_int, C.c_int)
    lib.joined_run.restype = C.c_uint
    for name in ('joined_taps', 'joined_holds', 'joined_faults'):
        func = getattr(lib, name)
        func.argtypes = ()
        func.restype = C.c_uint
    return lib


@unittest.skipUnless(getattr(ssl, 'HAS_PSK', False), 'TLS PSK support required')
class JoinedFirmwareRC2(unittest.TestCase):
    def connect(self, control, secondary):
        server, client = socket.socketpair()
        identity = dual.service.IDENTITY + ('-rc2' if secondary else '')
        target = dual.console_session if secondary else dual.wifi_session
        auth = dual.service.OpenSSLPSK(KEY, identity)
        thread = threading.Thread(target=target, args=(control, auth, server), daemon=True)
        thread.start()
        self.addCleanup(server.close)
        self.addCleanup(self.join_thread, thread)
        self.addCleanup(client.close)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers('PSK-AES128-GCM-SHA256')
        ctx.set_psk_client_callback(lambda _: (identity, KEY))
        client.settimeout(2)
        tls = ctx.wrap_socket(client)
        self.addCleanup(tls.close)
        return tls, thread

    def join_thread(self, thread):
        thread.join(2)
        self.assertFalse(thread.is_alive(), 'daemon handler did not exit')

    def wait_for(self, condition):
        deadline = time.monotonic() + 2
        while not condition() and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(condition())

    def assert_retired(self, peer):
        poll = select.poll()
        poll.register(peer, select.POLLRDHUP)
        self.assertTrue(poll.poll(750), 'RC2 outlived the primary transaction (750 ms)')

    @staticmethod
    def send_fragments(peer, data):
        peer.settimeout(2)
        width = 3 if len(data) < 64 else 113
        for i in range(0, len(data), width):
            peer.sendall(data[i:i + width])

    def test_tap_then_hold(self):
        self.exercise((1, 2))

    def test_hold_then_tap(self):
        self.exercise((2, 1))

    def exercise(self, order):
        build = tempfile.TemporaryDirectory(prefix='.joined-rc2-', dir=ROOT)
        self.addCleanup(build.cleanup)
        scratch = Path(build.name)
        native = compile_firmware(scratch)
        control = dual.SharedControl(state_path=scratch / 'unused.json')
        control.expected = PIN
        control.console_enabled = True
        captured, errors = [], []

        def recognise(pcm):
            captured.append(bytes(pcm))
            return 'synthetic question'

        control.room = dual.service.room_voice.Room(recognise, lambda *_: 'synthetic answer',
                                                    lambda *_: SPEECH)
        primary, primary_thread = self.connect(control, False)
        peers = [primary, None]
        outgoing = [bytearray(), bytearray()]
        incoming_rc2 = bytearray()
        gesture = 0
        saw_retirement = False

        @IO
        def tx(channel, address, length):
            data = C.string_at(address, length)
            try:
                self.send_fragments(peers[channel], data)
                outgoing[channel].extend(data)
                return length
            except (BrokenPipeError, ConnectionResetError) as exc:
                if channel == 1:
                    return -1  # The real worker sees the revoked socket.
                errors.append(exc)
            except Exception as exc:
                errors.append(exc)
            return -1

        @IO
        def rx(channel, address, length):
            nonlocal saw_retirement
            try:
                peer = peers[channel]
                peer.settimeout(.003)
                data = peer.recv(length)
                if not data:
                    return -1
                if channel == 1:
                    incoming_rc2.extend(data)
                elif not saw_retirement:
                    # We're holding the first byte of TAP_AUDIO or ROOM_GRANT
                    # before firmware can send its next record. Check both the
                    # existing lease and a fresh pair attempt while truly busy.
                    self.assert_retired(peers[1])
                    retry, thread = self.connect(control, True)
                    with retry:
                        self.send_fragments(retry, bytes(outgoing[1]).splitlines(keepends=True)[0])
                        self.assert_retired(retry)
                    self.join_thread(thread)
                    saw_retirement = True
                C.memmove(address, data, len(data))
                return len(data)
            except TimeoutError:
                return 0
            except (BrokenPipeError, ConnectionResetError) as exc:
                if channel == 1:
                    return -1
                errors.append(exc)
            except Exception as exc:
                errors.append(exc)
            return -1

        @IDLE
        def idle():
            try:
                self.assertEqual(incoming_rc2, b'RC2 PAIRED\nRC2 IDLE\n')
                if not gesture:
                    primary.close()
                    self.assert_retired(peers[1])
            except Exception as exc:
                errors.append(exc)

        self.assertEqual(native.joined_start(rx, tx, idle), len(b'RC2 OFFER ' + b'0' * 32 + b'\n'))
        self.send_fragments(primary, f'SIMSTIM_STANDALONE sha256={PIN} uptime_s=1 board_ready=1\n'.encode())
        self.wait_for(lambda: control.connected)

        def run_pair(action):
            nonlocal gesture, saw_retirement
            gesture, saw_retirement = action, False
            outgoing[1].clear()
            incoming_rc2.clear()
            peer, handler = self.connect(control, True)
            peers[1] = peer
            with peer:
                idle_count = native.joined_run(peer.fileno(), action)
                if errors:
                    raise errors[0]
                self.assertEqual(idle_count, 1)
                self.assertEqual(incoming_rc2, b'RC2 PAIRED\nRC2 IDLE\n')
                self.assert_retired(peer)
            self.join_thread(handler)
            if action:
                self.assertTrue(saw_retirement, 'primary never reached a fragmented response')
                self.wait_for(lambda: not control._primary_busy)
                self.assertTrue(control.connected)
                self.assertEqual(native.joined_faults(), 0, f'unexpected native operation for gesture {action}')

        with patch.object(dual.service.tap_refresh, 'public_summary', return_value=('test', 'test')), \
             patch.object(dual.look_room, 'load_kokoro_voice', return_value=object()), \
             patch.object(dual.look_room, 'synthesize_observation', return_value=SPEECH):
            for action in order:
                start = len(outgoing[0])
                run_pair(action)
                trace = bytes(outgoing[0][start:])
                if action == 1:
                    self.assertRegex(trace, rb'^TAP_EVENT \d+ \d+\nTAP_FETCH ([0-9a-f]{8})\n'
                                            rb'TAP_HEADER \1\nTAP_READY \1\nTAP_DONE \1 played\n$')
                    self.assertEqual(control.last_event['count'], int(trace.split()[1]))
                    self.assertEqual(native.joined_taps(), 1)
                else:
                    self.assertRegex(trace, rb'^ROOM_BEGIN ([0-9a-f]{8})\nROOM_PCM \1 48640 [0-9a-f]{8}\n')
                    ident = trace.split()[1]
                    self.assertRegex(trace[-120:], rb'ROOM_READY ' + ident + rb'\nROOM_PLAYED ' + ident
                                     + rb'\nROOM_BEGIN ([0-9a-f]{8})\nROOM_ABORT \1\n$')
                    self.assertEqual(captured, [MIC])
                    self.assertEqual(native.joined_holds(), 1)
                    self.assertEqual(list(control.room.history), [('synthetic question', 'synthetic answer')])
            # Fresh pair after both transactions. Close only the primary to
            # prove retirement of an idle console before its normal timeout.
            run_pair(0)
        self.join_thread(primary_thread)
        self.assertFalse(control.connected)
