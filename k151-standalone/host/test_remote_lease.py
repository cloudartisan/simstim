"""Run the board's real lease parser and state machine with a synthetic panel."""
from pathlib import Path
import subprocess
import tempfile
import unittest


class RemoteLease(unittest.TestCase):
    def test_lease_protocol_faults_and_deadlines(self):
        self.run_native('remote_lease_harness.c', 'remote_lease.c')

    def test_wire_dispatch_rejects_wrong_transport_and_closes_on_failed_write(self):
        self.run_native('remote_wire_harness.c', 'remote_lease.c', 'remote_wire.c')

    def run_native(self, harness, *sources):
        host = Path(__file__).resolve().parent
        firmware = host.parent / 'main'
        with tempfile.TemporaryDirectory() as tmp:
            program = Path(tmp) / 'lease'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-I', firmware, host / harness,
                            *(firmware / source for source in sources), '-o', program], check=True)
            subprocess.run([program], check=True, timeout=5)
