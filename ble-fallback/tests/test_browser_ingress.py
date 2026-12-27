"""Offline HTTP fixtures over a real Linux Unix-domain socket."""
import http.client
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import browser_ingress as ingress

HOST = 'console.example.invalid'
ORIGIN = f'https://{HOST}'
LOGIN = 'operator@example.invalid'
BASE = {
    'Host': 'localhost',
    'X-Forwarded-Host': HOST,
    'X-Forwarded-Proto': 'https',
    'Tailscale-User-Login': LOGIN,
}


@unittest.skipUnless(sys.platform == 'linux' and hasattr(socket, 'SO_PEERCRED'),
                     'requires Linux SO_PEERCRED')
class BrowserIngressTest(unittest.TestCase):
    def gate(self, uid=None):
        return ingress.BrowserIngress(os.geteuid() if uid is None else uid, LOGIN, ORIGIN)

    def request(self, method='GET', changes=None, extra=(), *, gate=None, csrf=None):
        headers = BASE | (changes or {})
        fields = [(name, value) for name, value in headers.items() if value is not None]
        lines = [f'{method} / HTTP/1.1', *(f'{k}: {v}' for k, v in [*fields, *extra])]
        wire = ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii')
        with tempfile.TemporaryDirectory(prefix='bi-') as temp:
            path = str(Path(temp) / 's')
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.settimeout(2)
                listener.bind(path)
                listener.listen()
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as requester:
                    requester.settimeout(2)
                    requester.connect(path)
                    requester.sendall(wire)
                    conn, _ = listener.accept()
                    with conn, conn.makefile('rb') as reader:
                        req_method = reader.readline().decode('ascii').split()[0]
                        parsed = http.client.parse_headers(reader)
                        return (gate or self.gate()).allows(conn, req_method, parsed, verify_csrf=csrf)

    def test_trusted_uid_and_exact_login(self):
        self.assertTrue(self.request())
        self.assertTrue(self.request(method='HEAD'))

    def test_dedicated_https_port_is_part_of_host_and_origin(self):
        authority = HOST + ':8443'
        origin = 'https://' + authority
        gate = ingress.BrowserIngress(os.geteuid(), LOGIN, origin)
        headers = {'X-Forwarded-Host': authority, 'Origin': origin, 'X-Simstim-CSRF': 'proof'}
        verify = lambda value: value == 'proof'
        self.assertTrue(self.request('POST', headers, gate=gate, csrf=verify))
        self.assertFalse(self.request('POST', headers | {'Origin': ORIGIN}, gate=gate, csrf=verify))
        self.assertFalse(self.request('POST', headers | {'X-Forwarded-Host': HOST}, gate=gate, csrf=verify))

    def test_wrong_uid_with_valid_headers(self):
        wrong_uid = 65534 if os.geteuid() != 65534 else 65533
        self.assertFalse(self.request(gate=self.gate(wrong_uid)))

    def test_wrong_or_absent_login_with_trusted_uid(self):
        for value in (None, '', LOGIN.upper(), 'other@example.invalid', LOGIN + ' ', LOGIN + ',other'):
            with self.subTest(value=value):
                self.assertFalse(self.request(changes={'Tailscale-User-Login': value}))

    def test_duplicate_or_aliased_login(self):
        for name in ('tailscale-user-login', 'Tailscale_User_Login'):
            with self.subTest(name=name):
                self.assertFalse(self.request(extra=[(name, LOGIN)]))

    def test_funnel_marker_rejected_even_if_login_present(self):
        self.assertFalse(self.request(extra=[('Tailscale-Funnel-Request', '?1')]))
        self.assertFalse(self.request(extra=[('Tailscale_Funnel_Request', '?1')]))

    def test_requires_observed_serve_host_and_https_metadata(self):
        for name, value in (
            ('Host', None), ('Host', HOST), ('Host', 'localhost:80'),
            ('X-Forwarded-Host', None), ('X-Forwarded-Host', 'wrong.example.invalid'),
            ('X-Forwarded-Host', HOST + ', ' + HOST), ('X-Forwarded-Host', HOST + ':443'),
            ('X-Forwarded-Proto', None), ('X-Forwarded-Proto', 'http'),
        ):
            with self.subTest(name=name, value=value):
                self.assertFalse(self.request(changes={name: value}))
        for name in ('Host', 'X-Forwarded-Host', 'X-Forwarded-Proto'):
            with self.subTest(duplicate=name):
                self.assertFalse(self.request(extra=[(name.lower(), BASE[name])]))

    def test_get_or_head_origin_is_optional_but_must_match_when_present(self):
        self.assertTrue(self.request(changes={'Origin': ORIGIN}))
        for value in ('', 'null', 'http://' + HOST, ORIGIN + '/', ORIGIN + ':443',
                      ORIGIN + ' https://elsewhere.example.invalid'):
            with self.subTest(value=value):
                self.assertFalse(self.request(method='HEAD', changes={'Origin': value}))
        self.assertFalse(self.request(changes={'Origin': ORIGIN}, extra=[('origin', ORIGIN)]))

    def test_invalid_configuration_refused(self):
        for uid, login, origin in (
            (False, LOGIN, ORIGIN), (-1, LOGIN, ORIGIN), (0xffffffff, LOGIN, ORIGIN),
            (0, '', ORIGIN), (0, None, ORIGIN), (0, LOGIN + ' ', ORIGIN),
            (0, LOGIN, 'http://' + HOST), (0, LOGIN, ORIGIN + ':443'),
            (0, LOGIN, ORIGIN + '/'), (0, LOGIN, 'https://fake@' + HOST),
            (0, LOGIN, ORIGIN + '\n'), (0, LOGIN, 'https://a..invalid'),
        ):
            with self.subTest(uid=uid, login=login, origin=origin):
                with self.assertRaises(ValueError):
                    ingress.BrowserIngress(uid, login, origin)
        self.assertEqual(ingress.BrowserIngress(0, LOGIN, ORIGIN).trusted_proxy_uid, 0)

    def test_post_requires_exact_origin_before_verifier_runs(self):
        seen = []

        def must_not_run(proof):
            seen.append(proof)
            return True

        csrf = {'X-Simstim-CSRF': 'tab-proof'}
        for origin in (None, '', 'null', 'http://' + HOST, 'https://elsewhere.example.invalid'):
            with self.subTest(origin=origin):
                self.assertFalse(self.request('POST', csrf | {'Origin': origin}, csrf=must_not_run))
        self.assertFalse(self.request('POST', csrf | {'Origin': ORIGIN},
                                     extra=[('Origin', ORIGIN)], csrf=must_not_run))
        self.assertFalse(self.request('POST', csrf | {'Origin': ORIGIN, 'Tailscale-User-Login': None},
                                     csrf=must_not_run))
        self.assertFalse(self.request('POST', csrf | {'Origin': ORIGIN}, gate=self.gate(0xfffffffe),
                                     csrf=must_not_run))
        self.assertEqual(seen, [])

    def test_post_proof_is_required_and_must_verify(self):
        changes = {'Origin': ORIGIN, 'X-Simstim-CSRF': 'tab-proof'}

        def verify(proof):
            return proof == 'tab-proof'

        self.assertTrue(self.request('POST', changes, csrf=verify))
        self.assertFalse(self.request('POST', changes))
        self.assertFalse(self.request('POST', changes, csrf=lambda proof: 'truthy'))
        for proof in (None, '', 'wrong-proof', 'tab-proof,other', 'tab-proof '):
            with self.subTest(proof=proof):
                self.assertFalse(self.request('POST', changes | {'X-Simstim-CSRF': proof}, csrf=verify))
        self.assertFalse(self.request('POST', changes, extra=[('x-simstim-csrf', 'tab-proof')], csrf=verify))

        def broken_verifier(proof):
            raise RuntimeError('simulated store failure')

        self.assertFalse(self.request('POST', changes, csrf=broken_verifier))

    def test_only_get_head_and_post_can_pass(self):
        changes = {'Origin': ORIGIN, 'X-Simstim-CSRF': 'tab-proof'}
        for method in ('OPTIONS', 'PATCH', 'DELETE', 'PUT', 'TRACE', 'CONNECT', 'post'):
            with self.subTest(method=method):
                self.assertFalse(self.request(method, changes, csrf=lambda proof: True))
        self.assertFalse(self.request(extra=[('Upgrade', 'websocket')]))

    def test_non_unix_or_unavailable_peer_credentials_rejected(self):
        headers = http.client.HTTPMessage()
        for name, value in BASE.items():
            headers[name] = value
        for family in (socket.AF_INET, socket.AF_UNIX):
            with self.subTest(family=family), socket.socket(family, socket.SOCK_STREAM) as conn:
                self.assertFalse(self.gate().allows(conn, 'GET', headers))
            self.assertFalse(self.gate().allows(conn, 'GET', headers))
