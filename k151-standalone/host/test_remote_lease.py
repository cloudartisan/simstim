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

    def test_local_override_consumes_the_gesture_but_not_the_next_one(self):
        host = Path(__file__).resolve().parent
        firmware = host.parent / 'main'
        speaker = (firmware / 'speaker.c').read_text()
        controls = speaker[speaker.index('static void controls('):
                           speaker.index('static bool speaker_tx_init(')]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'controls.inc').write_text(controls)
            program = Path(tmp) / 'controls'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', tmp,
                            '-I', firmware, host / 'remote_controls_harness.c',
                            firmware / 'remote_lease.c', firmware / 'remote_wire.c',
                            '-o', program], check=True)
            for scenario, expected in (
                ('tap-override-then-hold', 'ready=1 denied=0 tap=0 hold=1'),
                ('hold-override-then-tap', 'ready=1 denied=0 tap=1 hold=0'),
                ('held-at-ready', 'ready=1 denied=0 tap=1 hold=0'),
                ('denied-while-pressed', 'ready=0 denied=1 tap=1 hold=1'),
            ):
                with self.subTest(scenario=scenario):
                    receipt = subprocess.check_output([program, scenario], text=True, timeout=5)
                    self.assertEqual(receipt.strip(), expected)

    def run_native(self, harness, *sources):
        host = Path(__file__).resolve().parent
        firmware = host.parent / 'main'
        with tempfile.TemporaryDirectory() as tmp:
            program = Path(tmp) / 'lease'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-I', firmware, host / harness,
                            *(firmware / source for source in sources), '-o', program], check=True)
            subprocess.run([program], check=True, timeout=5)
