"""Loopback-only integration of the real dual daemon connection handlers."""
import select
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ble-fallback' / 'host'))
import dual_transport_daemon as dual

service = dual.service
KEY = bytes(range(32))
PIN = 'a' * 64
OFFER = b'1234567890abcdef' * 2


class ConsoleChannelTest(unittest.TestCase):
    def test_compiled_worker_honours_fragmentation_generation_and_start_failure(self):
        source = ROOT / 'k151-standalone' / 'main'
        with tempfile.TemporaryDirectory() as temp:
            include = Path(temp)
            for relative in ('esp_timer.h', 'esp_tls.h', 'freertos/FreeRTOS.h', 'freertos/task.h',
                             'mbedtls/platform_util.h', 'mbedtls/ssl.h', 'simstim_public_config.h'):
                stub = include / relative
                stub.parent.mkdir(parents=True, exist_ok=True)
                stub.touch()  # Driver boundary is defined in the harness.
            binary = include / 'worker'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', source,
                            '-I', include, source.parent / 'host' / 'remote_channel_worker_harness.c',
                            '-o', binary], check=True)
            subprocess.run([binary], check=True, timeout=3)

    def test_compiled_firmware_builds_exact_pair_offer(self):
        source = ROOT / 'k151-standalone' / 'main'
        with tempfile.TemporaryDirectory() as temp:
            binary = Path(temp) / 'offer'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', source,
                            source.parent / 'host' / 'remote_channel_harness.c', '-o', binary], check=True)
            offer = subprocess.check_output([binary])
        self.assertEqual(offer, b'RC2 OFFER ' + OFFER + b'\nRC2 PAIR ' + OFFER + b'\n')

    def setUp(self):
        self.control = dual.SharedControl()
        self.control.expected = PIN
        self.control.console_enabled = True
        self.threads = []

    def tearDown(self):
        for thread in self.threads:
            thread.join(4)
            self.assertFalse(thread.is_alive())

    def connect(self, primary, identity=None, transport='wifi'):
        server, client = socket.socketpair()
        self.addCleanup(client.close)
        identity = identity or (service.IDENTITY if primary else service.IDENTITY + '-rc2')
        expected_identity = service.IDENTITY if primary else service.IDENTITY + '-rc2'
        tls = service.OpenSSLPSK(KEY, expected_identity)
        target = dual.wifi_session if primary else getattr(dual, 'console_session', None)
        if primary and transport == 'ble':
            def target(control, auth, raw):
                # Replace only the GATT byte relay; exercise the owner check on
                # the real shared daemon after successful synthetic TLS.
                with raw:
                    stream = auth.wrap(raw)
                    control.set_transport('ble')
                    try:
                        control.session(stream)
                    except (OSError, service.WirelessError):
                        pass
                    finally:
                        stream.close()
        self.assertIsNotNone(target, 'dual daemon does not host an isolated console channel')
        thread = threading.Thread(target=target, args=(self.control, tls, server), daemon=True)
        self.threads.append(thread)
        thread.start()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers('PSK-AES128-GCM-SHA256')
        ctx.set_psk_client_callback(lambda _: (identity, KEY))
        client.settimeout(3)
        peer = ctx.wrap_socket(client)
        self.addCleanup(peer.close)
        return peer

    def send(self, peer, data):
        for i in range(0, len(data), 3):
            peer.sendall(data[i:i+3])

    def assert_disconnected(self, read):
        try:
            self.assertEqual(read(1), b'')
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ssl.SSLError as exc:
            self.assertEqual(exc.reason, 'UNEXPECTED_EOF_WHILE_READING')

    def assert_retired(self, peer):
        # Check the kernel close directly. Keep SSL reads for the primary on
        # this thread; an abrupt secondary EOF can leave OpenSSL error state.
        poll = select.poll()
        poll.register(peer, select.POLLRDHUP)
        self.assertTrue(poll.poll(750), 'secondary stayed open past 750 ms')

    def primary(self, nonce=OFFER, pin=PIN, transport='wifi', accepted=True):
        peer = self.connect(True, transport=transport)
        self.send(peer, b'RC2 OFFER ' + nonce + b'\n' +
                  f'SIMSTIM_STANDALONE sha256={pin} uptime_s=1 board_ready=1\n'.encode())
        if accepted:
            until = time.monotonic() + 2
            while not self.control.connected and time.monotonic() < until:
                time.sleep(.005)
            self.assertTrue(self.control.connected)
        return peer

    def secondary(self, nonce=OFFER):
        peer = self.connect(False)
        self.send(peer, b'RC2 PAIR ' + nonce + b'\n')
        return peer

    def test_second_channel_is_generation_bound_and_carries_no_actions(self):
        with self.primary() as primary, self.secondary() as peer, peer.makefile('rb') as reader:
            self.assertEqual(reader.readline(32), b'RC2 PAIRED\n')
            self.send(peer, b'RC2 POLL\n')
            self.assertEqual(reader.readline(32), b'RC2 IDLE\n')
            # The primary gets no command, reply, or probe from this transaction.
            primary.settimeout(.1)
            with self.assertRaises(TimeoutError):
                primary.recv(1)
            self.send(peer, b'RC1 START\n')
            self.assert_disconnected(reader.read)

    def test_stale_pair_and_primary_first_disconnect(self):
        with self.primary() as primary, self.secondary() as peer, peer.makefile('rb') as reader:
            self.assertEqual(reader.readline(32), b'RC2 PAIRED\n')
            peer.settimeout(.75)  # Must not pass via the normal three-second idle expiry.
            primary.close()
            self.assert_disconnected(reader.read)
        self.threads[0].join(3)
        with self.primary(b'0' * 32), self.secondary() as peer:
            self.assert_disconnected(peer.recv)

    def test_blocked_local_turn_retires_console_even_if_primary_stays_open(self):
        for disconnect in (True, False):
            with self.subTest(disconnect=disconnect):
                entered, release = threading.Event(), threading.Event()
                pcm = b'\x01\x00' * 160

                def answer(*_):
                    entered.set()
                    if not release.wait(3):
                        raise RuntimeError('test did not release local turn')
                    return 'synthetic answer'

                self.control.room = service.room_voice.Room(lambda _: 'synthetic question', answer, lambda *_: pcm)
                first_thread = len(self.threads)
                try:
                    with self.primary() as primary, self.secondary() as peer, peer.makefile('rb') as reader:
                        legacy = service.TLSStream(primary)
                        self.assertEqual(reader.readline(32), b'RC2 PAIRED\n')
                        self.send(primary, b'ROOM_BEGIN 00000001\n')
                        self.assertEqual(legacy.readline(timeout=2), b'ROOM_GRANT 00000001\n')
                        self.send(primary, f'ROOM_PCM 00000001 {len(pcm)} {zlib.crc32(pcm):08x}\n'.encode() + pcm)
                        self.assertEqual(legacy.readline(timeout=2), b'ROOM_WORK 00000001 wintermute\n')
                        self.assertTrue(entered.wait(1))
                        if disconnect:
                            primary.close()
                        self.assert_retired(peer)
                        self.threads[first_thread + 1].join(1)
                        self.assertFalse(self.threads[first_thread + 1].is_alive())
                        with self.secondary() as retry:
                            self.assert_retired(retry)
                        release.set()
                        if not disconnect:
                            self.assertEqual(legacy.readline(timeout=2), b'ROOM_SAY 00000001 wintermute\n')
                            self.send(primary, b'ROOM_READY 00000001\n')
                            header = struct.pack('<II', len(pcm), zlib.crc32(pcm))
                            self.assertEqual(legacy.read_exact(8 + len(pcm), 2), header + pcm)
                            self.send(primary, b'ROOM_PLAYED 00000001\n')
                            self.send(primary, b'TAP_EVENT 7 1000\n')
                            until = time.monotonic() + 1
                            while self.control.last_event is None and time.monotonic() < until:
                                time.sleep(.005)
                            self.assertIsNotNone(self.control.last_event)
                            with self.secondary() as fresh:
                                rc = service.TLSStream(fresh)
                                self.assertEqual(rc.readline(timeout=.75), b'RC2 PAIRED\n')
                                self.send(fresh, b'RC2 POLL\n')
                                self.assertEqual(rc.readline(timeout=.75), b'RC2 IDLE\n')
                finally:
                    release.set()
                self.threads[first_thread].join(2)
                self.assertFalse(self.threads[first_thread].is_alive())

    def test_denied_local_hold_also_retires_console(self):
        with self.primary() as primary, self.secondary() as peer:
            legacy, rc = service.TLSStream(primary), service.TLSStream(peer)
            self.assertEqual(rc.readline(timeout=.75), b'RC2 PAIRED\n')
            self.send(primary, b'ROOM_BEGIN 00000001\n')
            self.assertEqual(legacy.readline(timeout=.75), b'ROOM_DENY 00000001\n')
            self.assert_retired(peer)
            self.threads[1].join(1)
            self.assertFalse(self.threads[1].is_alive())
            with self.secondary() as fresh:
                self.assertEqual(service.TLSStream(fresh).readline(timeout=.75), b'RC2 PAIRED\n')

    def test_secondary_first_disconnect_allows_polling_again(self):
        with self.primary():
            with self.secondary() as peer, peer.makefile('rb') as reader:
                self.assertEqual(reader.readline(32), b'RC2 PAIRED\n')
            self.threads[1].join(3)
            with self.secondary() as peer, peer.makefile('rb') as reader:
                self.assertEqual(reader.readline(32), b'RC2 PAIRED\n')

    def test_no_primary_or_wrong_tls_identity(self):
        with self.secondary() as peer:
            self.assert_disconnected(peer.recv)
        with self.assertRaises(ssl.SSLError):
            self.connect(False, service.IDENTITY)

    def test_no_pair_on_ble_disabled_or_unpinned_primary(self):
        with self.primary(transport='ble'), self.secondary() as peer:
            self.assert_disconnected(peer.recv)
        self.threads[0].join(3)
        self.control.expected = None
        with self.primary(), self.secondary() as peer:
            self.assert_disconnected(peer.recv)
        self.threads[2].join(3)
        self.control.console_enabled = False
        self.control.expected = PIN
        with self.primary(), self.secondary() as peer:
            self.assert_disconnected(peer.recv)

    def test_offer_from_wrong_release_cannot_pair(self):
        with self.primary(pin='b' * 64, accepted=False) as primary:
            self.assert_disconnected(primary.recv)
            with self.secondary() as peer:
                self.assert_disconnected(peer.recv)

    def test_malformed_offer_disables_rc2_without_retiring_primary(self):
        for malformed in (b'bad-record', b'1' * 31 + b'\xff'):
            with self.subTest(malformed=malformed), self.primary(nonce=malformed) as primary:
                legacy = service.TLSStream(primary)
                primary.sendall(b'ROOM_BEGIN 00000001\n')
                self.assertEqual(legacy.readline(timeout=1), b'ROOM_DENY 00000001\n')
                with self.secondary() as peer:
                    self.assert_disconnected(peer.recv)
            self.threads[-2].join(2)

    def test_secondary_listener_requires_a_literal_lan_or_loopback_address(self):
        for address in ('0.0.0.0', '8.8.8.8', '100.64.1.2', '::1', 'localhost'):
            with self.subTest(address=address), self.assertRaisesRegex(ValueError, 'RC2 bind'):
                dual.console_bind_address(address)
        for address in ('127.0.0.1', '192.168.1.9', '172.16.1.9', '10.1.2.3'):
            self.assertEqual(dual.console_bind_address(address), address)

    def test_real_listener_stop_interrupts_inflight_tls_handshake(self):
        cls = getattr(dual, 'ConsoleListener', None)
        self.assertIsNotNone(cls, 'no stoppable RC2 listener')
        with patch.object(dual, 'WIFI_BIND', '127.0.0.1'):
            listener = cls(self.control, service.OpenSSLPSK(KEY, service.IDENTITY + '-rc2'), 0)
        try:
            with socket.create_connection(listener.address, timeout=2) as raw:
                raw.sendall(b'\x16\x03')  # Incomplete TLS record, not a valid hello.
                self.assertTrue(listener.accepted.wait(1))
                listener.stop()
                self.assertFalse(listener.thread.is_alive())
                self.assert_disconnected(raw.recv)
        finally:
            listener.stop()

    def test_fragmented_local_tap_and_hold_while_console_polls(self):
        pcm = b'\x01\x00' * 160
        header = struct.pack('<II', len(pcm), zlib.crc32(pcm))

        def recognise(data):
            self.assertEqual(data, pcm)
            return 'synthetic question'

        def answer(agent, history, text):
            self.assertEqual((agent, text), ('wintermute', 'synthetic question'))
            return 'synthetic answer'

        self.control.room = service.room_voice.Room(recognise, answer, lambda *_: pcm)
        with self.primary() as primary:
            legacy = service.TLSStream(primary)
            def paired():
                peer = self.secondary()
                rc = service.TLSStream(peer)
                self.assertEqual(rc.readline(timeout=.75), b'RC2 PAIRED\n')
                self.send(peer, b'RC2 POLL\n')
                self.assertEqual(rc.readline(timeout=.75), b'RC2 IDLE\n')
                return peer, self.threads[-1]

            def retired(peer, thread):
                with peer:
                    self.assert_retired(peer)
                thread.join(1)
                self.assertFalse(thread.is_alive())

            def completed(request):
                count = int(request)
                self.send(primary, f'TAP_EVENT {count} 1000\n'.encode())
                until = time.monotonic() + 1
                while (self.control.last_event or {}).get('count') != count and time.monotonic() < until:
                    time.sleep(.005)
                self.assertEqual((self.control.last_event or {}).get('count'), count)

            def tap(request):
                peer, thread = paired()
                self.send(primary, b'TAP_FETCH ' + request + b'\n')
                self.assertEqual(legacy.readline(timeout=2), b'TAP_AUDIO ' + request + b'\n')
                retired(peer, thread)
                self.send(primary, b'TAP_HEADER ' + request + b'\n')
                self.assertEqual(legacy.read_exact(8, 2), header)
                self.send(primary, b'TAP_READY ' + request + b'\n')
                self.assertEqual(legacy.read_exact(len(pcm), 2), pcm)
                self.send(primary, b'TAP_DONE ' + request + b' played\n')
                completed(request)

            def hold(request):
                peer, thread = paired()
                self.send(primary, b'ROOM_BEGIN ' + request + b'\n')
                self.assertEqual(legacy.readline(timeout=2), b'ROOM_GRANT ' + request + b'\n')
                retired(peer, thread)
                self.send(primary, f'ROOM_PCM {request.decode()} {len(pcm)} {zlib.crc32(pcm):08x}\n'.encode())
                self.send(primary, pcm[:159])
                self.send(primary, pcm[159:])
                self.assertEqual(legacy.readline(timeout=2), b'ROOM_WORK ' + request + b' wintermute\n')
                self.assertEqual(legacy.readline(timeout=2), b'ROOM_SAY ' + request + b' wintermute\n')
                self.send(primary, b'ROOM_READY ' + request + b'\n')
                self.assertEqual(legacy.read_exact(8 + len(pcm), 2), header + pcm)
                self.send(primary, b'ROOM_PLAYED ' + request + b'\n')
                completed(request)

            # Replace only the summary source and speech backend. The real
            # daemon executes both framing and legacy state transitions.
            with patch.object(service.tap_refresh, 'public_summary', return_value=('test', 'test')), \
                 patch.object(dual.look_room, 'load_kokoro_voice', return_value=object()), \
                 patch.object(dual.look_room, 'synthesize_observation', return_value=pcm):
                tap(b'00000001')
                hold(b'00000002')
                hold(b'00000003')
                tap(b'00000004')
                peer, _ = paired()
                peer.close()
