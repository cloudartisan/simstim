"""Exercise firmware RC1 replies through the real TLS transport, not the daemon."""
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import service


class RemoteReservation(unittest.TestCase):
    def test_firmware_reservation_over_tls(self):
        root = Path(__file__).resolve().parents[2]
        main = root / 'k151-standalone' / 'main'
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / 'board'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', main,
                            main / 'remote_lease.c', main / 'remote_wire.c',
                            main.parent / 'host' / 'remote_wire_harness.c', '-o', binary], check=True)
            self.roundtrip(binary)

    def roundtrip(self, binary):
        key = bytes(range(32))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False  # Synthetic fixture uses PSK, not certificates.
        ctx.verify_mode = ssl.CERT_NONE
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers('PSK-AES128-GCM-SHA256')
        ctx.set_psk_client_callback(lambda _: (service.IDENTITY, key))
        operations = [('START 0123456789abcdef', 'READY'), ('START ffffffffffffffff', 'BUSY'),
                      ('KEEP 0123456789abcdef', 'READY'), ('STOP 0123456789abcdef', 'STOPPED'),
                      ('KEEP 0123456789abcdef', 'DENIED')]
        a, b = socket.socketpair()
        b.settimeout(4)
        faults = []

        def run_board():
            try:
                with b, ctx.wrap_socket(b) as peer, peer.makefile('rb') as reader:
                    with subprocess.Popen([binary, '--wire'], stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE) as board:
                        try:
                            for _ in operations:
                                command = reader.readline(40)
                                if not command:
                                    raise RuntimeError('board link closed early')
                                board.stdin.write(command)
                                board.stdin.flush()
                                peer.sendall(board.stdout.readline(40))
                        finally:
                            board.stdin.close()
            except Exception as exc:
                faults.append(exc)

        thread = threading.Thread(target=run_board, daemon=True)
        thread.start()
        with a:
            stream = service.OpenSSLPSK(key, service.IDENTITY).wrap(a)
            try:
                for operation, receipt in operations:
                    stream.write(f'RC1 {operation}\n'.encode())
                    self.assertEqual(stream.readline(timeout=2), f'RC1 {receipt}\n'.encode())
            finally:
                stream.close()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(faults, faults)
