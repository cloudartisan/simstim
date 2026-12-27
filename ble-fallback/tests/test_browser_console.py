"""Offline RC2 browser fixture: real Unix HTTP, synthetic proxy and media."""
import http.client
import os
from pathlib import Path
import re
import socket
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from browser_console import BrowserConsole
from browser_ingress import BrowserIngress

HOST = 'console.example.invalid'
ORIGIN = f'https://{HOST}'
LOGIN = 'operator@example.invalid'
PROXY = {'Host': 'localhost', 'X-Forwarded-Host': HOST,
         'X-Forwarded-Proto': 'https', 'Tailscale-User-Login': LOGIN}


class Backend:
    def __init__(self):
        self.calls = []
        self.frame = b'\xf8\x00' * (160 * 120)
        self.audio = b'\x00\x80\xff\x7f'

    def start(self, tab):
        self.calls.append(('start', tab))
        return True

    def stop(self, tab):
        self.calls.append(('stop', tab))
        return True

    def media(self, tab):
        self.calls.append(('media', tab))
        return self.frame, self.audio

    def move(self, tab, direction):
        self.calls.append(('move', tab, direction))
        return True


@unittest.skipUnless(sys.platform == 'linux' and hasattr(socket, 'SO_PEERCRED'),
                     'requires Linux SO_PEERCRED')
class BrowserConsoleTest(unittest.TestCase):
    def launch(self, uid=None):
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix='bc-'))
        self.path = str(Path(temp) / 's')
        self.backend = Backend()
        self.console = BrowserConsole(self.path, BrowserIngress(
            os.geteuid() if uid is None else uid, LOGIN, ORIGIN), self.backend)
        self.console.start()
        self.addCleanup(self.console.close)

    def request(self, method='GET', target='/', headers=None, extra=(), raw=None):
        fields = PROXY | (headers or {})
        if raw is None:
            lines = [f'{method} {target} HTTP/1.1']
            lines += [f'{k}: {v}' for k, v in [*fields.items(), *extra] if v is not None]
            raw = ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(3)
            conn.connect(self.path)
            conn.sendall(raw)
            with http.client.HTTPResponse(conn, method=method) as response:
                response.begin()
                return response.status, dict(response.getheaders()), response.read()

    def page(self):
        status, headers, body = self.request()
        self.assertEqual(status, 200)
        proof = re.search(rb'<meta name="simstim-csrf" content="([A-Za-z0-9_-]+)">', body)
        self.assertIsNotNone(proof)
        return proof[1].decode('ascii'), headers, body

    def test_authorized_read_only_page_with_per_tab_proof_no_cache_and_no_cookies(self):
        self.launch()
        a, headers, body = self.page()
        b, _, _ = self.page()
        self.assertNotEqual(a, b)
        self.assertNotIn(a.encode(), self.request('HEAD')[2])
        self.assertIn('no-store', headers['Cache-Control'])
        self.assertIn("default-src 'none'", headers['Content-Security-Policy'])
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertNotIn('Set-Cookie', headers)
        self.assertNotIn('Access-Control-Allow-Origin', headers)
        self.assertIn(b'Start', body)
        self.assertTrue(stat.S_ISSOCK(os.stat(self.path).st_mode))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(self.backend.calls, [])
        self.console.close()
        self.assertFalse(Path(self.path).exists())

    def post(self, action, proof=None, headers=None, extra=()):
        return self.request('POST', f'/api/{action}',
                            {'Origin': ORIGIN, 'X-Simstim-CSRF': proof} | (headers or {}), extra)

    def test_tab_csrf_origin_and_sender_scope(self):
        self.launch()
        a, _, _ = self.page()
        b, _, _ = self.page()
        for proof, headers, extra in (
            (None, {}, ()), ('wrong', {'X-Simstim-Control': a}, ()),
            (a, {'Origin': None}, ()), (a, {'Origin': 'https://wrong.example.invalid'}, ()),
            (a, {'Tailscale-User-Login': None}, ()), (a, {}, [('X-Simstim-CSRF', a)]),
        ):
            with self.subTest(headers=headers, extra=extra):
                self.assertEqual(self.post('start', proof, headers, extra)[0], 403)
        self.assertEqual(self.post('media', a)[0], 409)
        self.assertEqual(self.request('GET', '/api/start')[0], 404)
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.post('start', a)[0], 204)
        self.assertEqual(self.post('start', b)[0], 409)
        self.assertEqual(self.post('move/home', b)[0], 409)
        self.assertEqual(self.post('stop', b)[0], 204)
        self.assertEqual(self.post('start', b)[0], 403)
        self.assertEqual(self.post('move/left', a)[0], 204)
        self.assertEqual(self.post('move/360', a)[0], 404)
        status, headers, body = self.post('media', a)
        self.assertEqual(status, 200)
        self.assertIn('no-store', headers['Cache-Control'])
        self.assertEqual(headers['Content-Type'], 'application/octet-stream')
        self.assertEqual(body, self.backend.frame + self.backend.audio)
        self.assertEqual(self.post('stop', a)[0], 204)
        self.assertEqual(self.post('media', a)[0], 403)
        self.assertEqual(self.post('start', a)[0], 403)
        self.assertEqual(self.backend.calls, [('start', a), ('move', a, 'left'),
                                              ('media', a), ('stop', a)])

    def test_wrong_uid_cannot_reach_http_with_synthetic_proxy_headers(self):
        self.launch(uid=65534 if os.geteuid() != 65534 else 65533)
        with self.assertRaises((http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError)):
            self.request()
        self.assertEqual(self.backend.calls, [])

    def test_unauthorized_or_spoofed_identity_cannot_mint_a_proof(self):
        self.launch()
        for fields in ({'Tailscale-User-Login': None}, {'Tailscale-User-Login': 'wrong@example.invalid'},
                       {'X-Forwarded-Host': 'fake.example.invalid'}, {'Tailscale-Funnel-Request': '?1'}):
            self.assertEqual(self.request(headers=fields)[0], 403)
        self.assertEqual(self.request(extra=[('tailscale-user-login', LOGIN)])[0], 403)
        self.assertEqual(self.backend.calls, [])

    def test_wrong_http_framing_never_dispatches(self):
        self.launch()
        tab, _, _ = self.page()
        for headers in ({'Transfer-Encoding': 'chunked'}, {'Expect': '100-continue'},
                        {'Content-Length': '1'}):
            with self.subTest(header=next(iter(headers))):
                self.assertEqual(self.post('start', tab, headers)[0], 400)
        try:
            oversized = self.post('start', tab, {'X-Filler': 'a' * 8200})[0]
        except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError):
            pass  # the unconsumed bytes can cause a reset instead of a 400
        else:
            self.assertEqual(oversized, 400)
        self.assertEqual(self.post('start', tab, {'Content-Length': '0'}, [('Content-Length', '0')])[0], 400)
        prefix = 'POST /api/start HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in PROXY.items())
        joined = f'{prefix}Origin: {ORIGIN}\r\nX-Simstim-CSRF: {tab}\r\n\r\nx'.encode('ascii')
        self.assertEqual(self.request('POST', raw=joined)[0], 400)
        self.assertEqual(self.backend.calls, [])

    def test_proof_storage_and_lifetime_are_bounded(self):
        self.launch()
        with patch('browser_console._MAX_TABS', 2), patch('browser_console.monotonic') as clock:
            clock.return_value = 100
            one, _, _ = self.page()
            self.assertEqual(self.request('HEAD')[0], 200)
            self.page()
            self.assertEqual(self.request()[0], 503)
            clock.return_value = 2000
            self.assertEqual(self.post('start', one)[0], 403)
            self.page()
        self.assertEqual(self.backend.calls, [])

    def test_abandoned_sender_does_not_block_new_tab_until_proof_expiry(self):
        self.launch()
        with patch('browser_console.monotonic') as clock:
            clock.return_value = 100
            one, _, _ = self.page()
            two, _, _ = self.page()
            self.assertEqual(self.post('start', one)[0], 204)
            clock.return_value = 104
            self.assertEqual(self.post('media', one)[0], 200)
            clock.return_value = 108
            self.assertEqual(self.post('start', two)[0], 409)
            clock.return_value = 110
            self.assertEqual(self.post('start', two)[0], 204)
            self.assertEqual(self.post('media', one)[0], 403)
        self.assertEqual(self.backend.calls, [('start', one), ('media', one), ('stop', one), ('start', two)])

    def test_bad_backend_media_revokes_and_is_never_delivered(self):
        self.launch()
        for audio in (b'\x00', b'\x00' * 8194):
            tab, _, _ = self.page()
            self.assertEqual(self.post('start', tab)[0], 204)
            self.backend.audio = audio
            status, _, body = self.post('media', tab)
            self.assertEqual((status, body), (503, b''))
            self.assertEqual(self.backend.calls[-1], ('stop', tab))
            self.assertEqual(self.post('start', tab)[0], 403)

    def test_close_waits_for_already_requested_backend_stop(self):
        self.launch()
        tab, _, _ = self.page()
        self.assertEqual(self.post('start', tab)[0], 204)
        release, entered, closed = (threading.Event() for _ in range(3))
        stop = self.backend.stop

        def blocked_stop(owner):
            entered.set()
            return release.wait(2) and stop(owner)

        def close():
            self.console.close()
            closed.set()

        self.backend.stop = blocked_stop
        outcome = []
        stopping = threading.Thread(target=lambda: outcome.append(self.post('stop', tab)[0]), daemon=True)
        stopping.start()
        self.assertTrue(entered.wait(1))
        closing = threading.Thread(target=close, daemon=True)
        closing.start()
        try:
            self.assertFalse(closed.wait(0.4), 'close returned while the backend stop was pending')
        finally:
            release.set()
            stopping.join(2)
            closing.join(2)
        self.assertEqual(outcome, [204])
        self.assertTrue(closed.is_set())

    def test_stop_revokes_inflight_media_before_releasing_sender(self):
        self.launch()
        tab, _, _ = self.page()
        other, _, _ = self.page()
        self.assertEqual(self.post('start', tab)[0], 204)
        release, reading = threading.Event(), threading.Event()
        media = self.backend.media

        def delayed_media(owner):
            reading.set()
            return media(owner) if release.wait(2) else None

        self.backend.media = delayed_media
        packets, stopped = [], []
        reader = threading.Thread(target=lambda: packets.append(self.post('media', tab)), daemon=True)
        stopper = threading.Thread(target=lambda: stopped.append(self.post('stop', tab)[0]), daemon=True)
        reader.start()
        self.assertTrue(reading.wait(1))
        stopper.start()
        try:
            for _ in range(50):
                if self.post('move/home', tab)[0] == 403:
                    break
            else:
                self.fail('Stop did not revoke the tab during pending media')
            self.assertEqual(self.post('start', other)[0], 409)
        finally:
            release.set()
            reader.join(2)
            stopper.join(2)
        self.assertEqual(stopped, [204])
        self.assertEqual([(status, body) for status, _, body in packets], [(503, b'')])
        self.assertEqual(self.backend.calls, [('start', tab), ('media', tab), ('stop', tab)])
        self.assertEqual(self.post('start', other)[0], 204)

    def test_chromium_playback_controls_and_revocation(self):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            self.skipTest('Playwright is not installed')
        self.launch()
        self.backend.audio = b'\x00\x80\xff\x7f' + b'\0\0' * 4079
        with sync_playwright() as playwright:
            binary = os.environ.get('SIMSTIM_TEST_CHROMIUM', playwright.chromium.executable_path)
            if not Path(binary).is_file():
                self.skipTest('Chromium is not installed')
            browser = playwright.chromium.launch(executable_path=binary, args=['--no-sandbox'])
            for trigger in ('stop', 'hide', 'fail', 'pagehide'):
                with self.subTest(trigger=trigger):
                    before = len(self.backend.calls)
                    page = browser.new_page()
                    page.set_default_timeout(5000)
                    errors, origins, delayed = [], [], []
                    ready = {'hold': False, 'fail': False}
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.add_init_script('''
                        window.audioProof = {samples: [], started: 0, closed: 0};
                        const start = AudioBufferSourceNode.prototype.start;
                        const close = AudioContext.prototype.close;
                        AudioBufferSourceNode.prototype.start = function (...args) {
                            const b = this.buffer;
                            audioProof.started++;
                            audioProof.samples = [b.sampleRate, b.numberOfChannels,
                                ...b.getChannelData(0).slice(0, 2)];
                            return start.apply(this, args);
                        };
                        AudioContext.prototype.close = function (...args) {
                            audioProof.closed++;
                            return close.apply(this, args);
                        };
                    ''')

                    def proxy(route):
                        req = route.request
                        url = urlsplit(req.url)
                        if (url.scheme, url.netloc) != ('https', HOST):
                            route.abort()
                            return
                        headers = req.all_headers()
                        if req.method == 'POST':
                            origins.append(headers.get('origin'))
                        # Inject only the synthetic proxy headers. The browser is
                        # solely responsible for Origin and the CSRF header.
                        incoming = {name: headers.get(name.lower()) for name in
                                    ('Origin', 'X-Simstim-CSRF')}
                        if url.path == '/api/media' and ready['fail']:
                            route.abort()
                            return
                        status, headers, body = self.request(req.method, url.path, incoming)
                        headers.pop('Connection')
                        reply = {'status': status, 'headers': headers, 'body': body}
                        if url.path == '/api/media' and ready['hold'] and not delayed:
                            delayed.append((route, reply))
                            return
                        route.fulfill(**reply)

                    page.route('**/*', proxy)
                    page.goto(ORIGIN, wait_until='domcontentloaded')
                    pixel = "Array.from(document.querySelector('canvas').getContext('2d').getImageData(0,0,1,1).data)"

                    def wait_for(condition):
                        # Don't evaluate strings asynchronously inside strict CSP.
                        for _ in range(60):
                            if page.evaluate(condition):
                                return
                            page.wait_for_timeout(50)
                        self.fail((condition, page.locator('#status').text_content(), origins, errors))

                    self.assertEqual(page.evaluate(pixel), [0, 0, 0, 0])
                    self.assertEqual(self.backend.calls[before:], [])
                    page.get_by_role('button', name='Start', exact=True).click()
                    wait_for(f'{pixel}[0] === 255 && audioProof.samples.length === 4')
                    self.assertEqual(page.evaluate(pixel), [255, 0, 0, 255])
                    self.assertEqual(page.evaluate('audioProof.samples'), [16000, 1, -1, 32767 / 32768])
                    page.get_by_role('button', name='Home', exact=True).click()
                    wait_for("document.querySelector('#status').textContent === 'Live'")
                    for _ in range(30):
                        if any(c[0] == 'move' for c in self.backend.calls[before:]):
                            break
                        page.wait_for_timeout(50)
                    self.assertTrue(any(c[0] == 'move' and c[2] == 'home' for c in self.backend.calls[before:]))
                    if trigger == 'fail':
                        ready['fail'] = True
                    else:
                        ready['hold'] = True
                        for _ in range(30):
                            if delayed:
                                break
                            page.wait_for_timeout(50)
                        self.assertTrue(delayed, 'expected an intercepted in-flight media response')
                        if trigger == 'hide':
                            page.evaluate('''() => {
                                Object.defineProperty(document, 'hidden', {configurable: true, value: true});
                                document.dispatchEvent(new Event('visibilitychange'));
                            }''')
                        elif trigger == 'pagehide':
                            # Exercise the event handler independently of whether
                            # navigation delivers a best-effort keepalive fetch.
                            page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
                        else:
                            page.get_by_role('button', name='Stop', exact=True).click()
                    wait_for(f'{pixel}[3] === 0 && audioProof.closed === 1')
                    started = page.evaluate('audioProof.started')
                    if delayed:
                        route, reply = delayed.pop()
                        try:
                            route.fulfill(**reply)
                        except Error:
                            pass  # the browser has already canceled its fetch
                    page.wait_for_timeout(400)
                    self.assertEqual(page.evaluate(pixel), [0, 0, 0, 0])
                    self.assertEqual(page.evaluate('audioProof.started'), started)
                    self.assertFalse(page.get_by_role('button', name='Start', exact=True).is_enabled())
                    self.assertEqual([c[0] for c in self.backend.calls[before:]].count('start'), 1)
                    self.assertEqual(self.backend.calls[-1][0], 'stop')
                    self.assertTrue(origins and all(origin == ORIGIN for origin in origins))
                    self.assertEqual(errors, [])
                    page.close()
            browser.close()
