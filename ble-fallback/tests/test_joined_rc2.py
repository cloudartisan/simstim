"""Join native k151 controls/RC2 to the real Wi-Fi/console PSK handlers.

No daemon listener or device is started: both channels use Unix socketpairs.
ESP TLS is replaced at its byte I/O boundary by Python's TLS 1.2 PSK client.
"""
import ctypes as C
import http.client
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
from urllib.parse import urlsplit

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
    media = speaker.index('#if SIMSTIM_CONSOLE_PORT\nextern bool camera_rc2_frame(')
    (build / 'rc2_hardware.inc').write_text(speaker[media:lo])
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
    lib.joined_browser.argtypes = (C.c_int,)
    lib.joined_browser.restype = C.c_uint
    lib.joined_fail_mic_close.argtypes = (C.c_uint,)
    lib.joined_fail_mic_close.restype = None
    for name in ('joined_mic_still_active', 'joined_mic_warning', 'joined_pcm_wiped'):
        func = getattr(lib, name)
        func.argtypes = ()
        func.restype = C.c_bool
    for name in ('joined_taps', 'joined_holds', 'joined_faults', 'joined_moves',
                 'joined_mic_opens', 'joined_mic_closes'):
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

    def test_chromium_through_daemon_and_native_controls(self):
        self.exercise_browser()

    def test_chromium_stop_preserves_warning_on_unconfirmed_mic_shutdown(self):
        self.exercise_browser(fault='stop')

    def test_chromium_peer_loss_preserves_warning_on_unconfirmed_mic_shutdown(self):
        self.exercise_browser(fault='loss')

    def exercise_browser(self, fault=None):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest('Playwright is not installed')
        playwright = self.enterContext(sync_playwright())
        binary = os.environ.get('SIMSTIM_TEST_CHROMIUM', playwright.chromium.executable_path)
        if not Path(binary).is_file():
            self.skipTest('Chromium is not installed')
        build = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='.joined-rc2-', dir=ROOT)))
        native = compile_firmware(build)
        if fault:
            native.joined_fail_mic_close(2)  # After successful Home pause and fresh capture.
        control = dual.SharedControl(state_path=build / 'unused.json')
        control.expected, control.console_enabled = PIN, True
        primary, primary_thread = self.connect(control, False)
        peers = [primary, None]
        board_finished, faults = [], []

        @IO
        def tx(channel, address, length):
            try:
                # ESP's test shim already fragments each RC2 write (including
                # the binary body). Avoid subdividing every fragment into many
                # more TLS records and making driver deadlines CPU-dependent.
                peers[channel].settimeout(2)
                peers[channel].sendall(C.string_at(address, length))
                return length
            except OSError:
                return -1

        @IO
        def rx(channel, address, length):
            try:
                peer = peers[channel]
                peer.settimeout(.006 if channel else .001)
                data = peer.recv(length)
                if not data:
                    return -1
                C.memmove(address, data, len(data))
                return len(data)
            except TimeoutError:
                return 0
            except OSError:
                return -1

        @IDLE
        def idle():
            time.sleep(.12)

        self.assertGreater(native.joined_start(rx, tx, idle), 0)
        self.send_fragments(primary, f'SIMSTIM_STANDALONE sha256={PIN} uptime_s=1 board_ready=1\n'.encode())
        self.wait_for(lambda: control.connected)
        secondary, handler = self.connect(control, True)
        peers[1] = secondary
        thread = threading.Thread(target=lambda: board_finished.append(native.joined_browser(secondary.fileno())),
                                  daemon=True)
        thread.start()
        self.wait_for(lambda: control._console_peer is not None)

        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='rc2-')))
        host, login = 'console.example.invalid', 'operator@example.invalid'
        origin = f'https://{host}'
        ui = dual.BrowserConsole(directory / 's', dual.BrowserIngress(os.geteuid(), login, origin),
                                control.browser_backend)
        ui.start()
        self.addCleanup(ui.close)
        browser = playwright.chromium.launch(executable_path=binary, args=['--no-sandbox', '--mute-audio'])
        self.addCleanup(browser.close)
        page = browser.new_page()
        page.set_default_timeout(6000)
        page.on('pageerror', lambda exc: faults.append(str(exc)))
        # The device boundary emits by wall clock; measure actual contiguous
        # samples across its packets. For rescheduling fidelity, use a
        # controlled browser playout clock so CI load is not network jitter.
        page.add_init_script('''
          window.pcmProof = [];
          let elapsed = 0;
          Object.defineProperty(AudioContext.prototype, 'currentTime', {
            get() { return elapsed + (pcmProof.length % 2 ? 0.012 : 0); }
          });
          const start = AudioBufferSourceNode.prototype.start;
          AudioBufferSourceNode.prototype.start = function (...args) {
            const pcm = this.buffer.getChannelData(0);
            pcmProof.push({rate: this.buffer.sampleRate, channels: this.buffer.numberOfChannels,
                           first: pcm[0] * 32768, last: pcm[pcm.length - 1] * 32768,
                           when: args[0], duration: this.buffer.duration});
            elapsed += this.buffer.duration;
            return start.apply(this, args);
          };
        ''')

        def proxy(route):
            req = route.request
            url = urlsplit(req.url)
            if (url.scheme, url.netloc) != ('https', host):
                route.abort()
                return
            fields = {'Host': 'localhost', 'Tailscale-User-Login': login,
                      'X-Forwarded-Host': host, 'X-Forwarded-Proto': 'https'}
            incoming = req.all_headers()
            fields.update({key: incoming[key.lower()] for key in ('Origin', 'X-Simstim-CSRF')
                           if key.lower() in incoming})
            wire = [f'{req.method} {url.path} HTTP/1.1', *(f'{k}: {v}' for k, v in fields.items())]
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(6)
                sock.connect(ui.path)
                sock.sendall(('\r\n'.join(wire) + '\r\n\r\n').encode('ascii'))
                with http.client.HTTPResponse(sock) as response:
                    response.begin()
                    headers = dict(response.getheaders())
                    headers.pop('Connection')
                    route.fulfill(status=response.status, headers=headers, body=response.read())

        try:
            page.route('**/*', proxy)
            page.goto(origin, wait_until='domcontentloaded')
            pixel = "Array.from(document.querySelector('canvas').getContext('2d').getImageData(0,0,1,1).data)"
            self.assertEqual(page.evaluate(pixel), [0, 0, 0, 0])
            self.assertIsNone(control.browser_backend.tab)
            self.assertEqual(native.joined_mic_opens(), 0)
            page.get_by_role('button', name='Start', exact=True).click()
            for _ in range(60):
                if page.evaluate('pcmProof.length >= 6'):
                    break
                page.wait_for_timeout(50)
            self.assertEqual(faults, [])
            packets = page.evaluate('pcmProof.slice(0, 6)')
            self.assertEqual(len(packets), 6, page.locator('#status').inner_text())
            self.assertEqual(packets[0]['first'], -32768)
            for i, packet in enumerate(packets):
                self.assertEqual((packet['rate'], packet['channels']), (16000, 1))
                self.assertAlmostEqual(packet['duration'], (packet['last'] - packet['first'] + 1) * .020)
                if i:
                    self.assertEqual(packet['first'], packets[i-1]['last'] + 1, 'captured PCM gap')
                    self.assertAlmostEqual(packet['when'], packets[i-1]['when'] + packets[i-1]['duration'],
                                           places=6, msg='scheduled playout gap')
            self.assertEqual(native.joined_mic_opens(), 1)
            self.assertEqual(native.joined_mic_closes(), 0)
            self.assertEqual(page.evaluate(pixel), [255, 0, 0, 255])
            with page.expect_response(lambda r: r.url.endswith('/api/move/home')) as move:
                page.get_by_role('button', name='Home', exact=True).click()
            self.assertEqual(move.value.status, 204)
            restarted = 'pcmProof.slice(1).some(p => p.first === -32768)'
            for _ in range(60):
                if page.evaluate(restarted):
                    break
                page.wait_for_timeout(50)
            self.assertTrue(page.evaluate(restarted), page.locator('#status').inner_text())
            if fault == 'loss':
                control.retire_console()  # Peer loss, without a browser Stop.
                expect(page.locator('#status')).to_contain_text('failed')
            else:
                with page.expect_response(lambda r: r.url.endswith('/api/stop')) as stop:
                    page.get_by_role('button', name='Stop', exact=True).click()
                self.assertEqual(stop.value.status, 204)  # Relay revocation only.
            self.assertEqual(page.evaluate(pixel), [0, 0, 0, 0])
            self.assert_retired(secondary)
            self.join_thread(thread)
            self.assertGreater(board_finished[0], 0)
            self.assertEqual(native.joined_moves(), 1)
            self.assertEqual(native.joined_mic_opens(), 2)
            self.assertEqual(native.joined_mic_closes(), 2)
            self.assertEqual(native.joined_mic_still_active(), bool(fault))
            self.assertTrue(native.joined_pcm_wiped())
            self.assertEqual(native.joined_faults(), 0, 'cue removed while synthetic RX was still active')
            self.assertEqual(native.joined_mic_warning(), bool(fault))
            self.assertIsNone(control.browser_backend.tab)
            if fault:
                self.assertIn('device mic off not confirmed', page.locator('#status').inner_text())
                retry, retry_handler = self.connect(control, True)
                peers[1] = retry
                with retry:
                    self.assertEqual(native.joined_browser(retry.fileno()), 0)
                self.join_thread(retry_handler)
                self.assertIsNone(control._console_peer)
                page.reload(wait_until='domcontentloaded')
                with page.expect_response(lambda r: r.url.endswith('/api/start')) as rejected:
                    page.get_by_role('button', name='Start', exact=True).click()
                self.assertEqual(rejected.value.status, 503)
                self.assertTrue(native.joined_mic_still_active())
                self.assertEqual(native.joined_faults(), 0)
        finally:
            control.retire_console()
            self.join_thread(thread)
            primary.close()
            self.join_thread(primary_thread)

    def test_controller_owns_pair_and_cannot_resume_after_loss(self):
        control = dual.SharedControl()
        control.expected = PIN
        control.console_enabled = True
        primary, primary_thread = self.connect(control, False)
        offer = b'1' * 32
        primary.sendall(b'RC2 OFFER ' + offer + b'\n' +
                        f'SIMSTIM_STANDALONE sha256={PIN} uptime_s=1 board_ready=1\n'.encode())
        self.wait_for(lambda: control.connected)
        secondary, handler = self.connect(control, True)
        reader = secondary.makefile('rb', buffering=0)
        self.addCleanup(reader.close)
        self.send_fragments(secondary, b'RC2 PAIR ' + offer + b'\n')
        self.assertEqual(reader.readline(), b'RC2 PAIRED\n')
        self.assertIsNone(control.browser_backend.media('first'))

        def exchange(function, expected, reply):
            result = []
            worker = threading.Thread(target=lambda: result.append(function()), daemon=True)
            worker.start()
            self.wait_for(lambda: control.browser_backend.pending is not None)
            secondary.sendall(b'RC2 POLL\n')
            self.assertEqual(reader.readline(), expected)
            self.send_fragments(secondary, reply)
            self.join_thread(worker)
            return result[0]

        self.assertIs(exchange(lambda: control.browser_backend.start('first'),
                               b'RC2 START\n', b'RC2 OK\n'), True)
        self.assertFalse(control.browser_backend.start('second'))
        self.assertFalse(control.browser_backend.move('second', 'left'))
        video, audio = b'\xf8\x00' * 19200, b'\x68\x01' * 12800
        self.assertEqual(exchange(lambda: control.browser_backend.media('first'), b'RC2 MEDIA\n',
                                  b'RC2 DATA 38400 25600\n' + video + audio), (video, audio))
        self.assertIs(exchange(lambda: control.browser_backend.move('first', 'left'),
                               b'RC2 LEFT\n', b'RC2 OK\n'), True)
        result = []
        reader_thread = threading.Thread(target=lambda: result.append(control.browser_backend.media('first')),
                                         daemon=True)
        reader_thread.start()
        self.wait_for(lambda: control.browser_backend.pending is not None)
        secondary.sendall(b'RC2 POLL\n')
        self.assertEqual(reader.readline(), b'RC2 MEDIA\n')
        secondary.sendall(b'RC2 DATA 38400 2560\n' + video[:32])
        self.assertTrue(control.browser_backend.stop('first'))
        self.assert_retired(secondary)
        self.join_thread(handler)
        self.join_thread(reader_thread)
        self.assertEqual(result, [None])
        self.assertIsNone(control.browser_backend.media('first'))
        # The same physical board can pair again, but traffic without a new
        # Start may not inherit the prior grant or outstanding media.
        again, again_handler = self.connect(control, True)
        again_reader = again.makefile('rb', buffering=0)
        self.addCleanup(again_reader.close)
        again.sendall(b'RC2 PAIR ' + offer + b'\nRC2 POLL\n')
        self.assertEqual(again_reader.readline(), b'RC2 PAIRED\n')
        self.assertEqual(again_reader.readline(), b'RC2 IDLE\n')
        self.assertFalse(control.browser_backend.move('first', 'left'))
        primary.close()
        self.join_thread(primary_thread)
        self.assert_retired(again)
        self.join_thread(again_handler)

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
