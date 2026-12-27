"""Run the board's real lease parser and state machine with a synthetic panel."""
from pathlib import Path
import subprocess
import tempfile
import unittest


class RemoteLease(unittest.TestCase):
    def test_rc2_converts_subsampled_yuyv_to_big_endian_and_can_abort(self):
        self.run_native('rc2_pixels_harness.c')

    def test_rc2_media_encodes_mic_le_and_rechecks_touch_after_drivers(self):
        host = Path(__file__).resolve().parent
        firmware = host.parent / 'main'
        speaker = (firmware / 'speaker.c').read_text()
        start = speaker.index('#if SIMSTIM_CONSOLE_PORT\nextern bool camera_rc2_frame(')
        end = speaker.index('static void controls(')
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'rc2_hardware.inc').write_text(speaker[start:end])
            program = Path(tmp) / 'media'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', tmp,
                            '-I', firmware, host / 'rc2_media_harness.c', '-o', program], check=True)
            subprocess.run([program], check=True, timeout=5)

    def test_lease_protocol_faults_and_deadlines(self):
        self.run_native('remote_lease_harness.c', 'remote_lease.c')

    def test_wire_dispatch_rejects_wrong_transport_and_closes_on_failed_write(self):
        self.run_native('remote_wire_harness.c', 'remote_lease.c', 'remote_wire.c')

    def test_local_override_consumes_the_gesture_but_not_the_next_one(self):
        self.run_controls(False, 'ready=1 denied=0 tap=1 hold=0')

    def test_rc2_local_override_consumes_through_release_in_actual_controls(self):
        self.run_controls(True, 'ready=0 denied=1 tap=1 hold=0')

    def run_controls(self, rc2, drawn_during_press):
        host = Path(__file__).resolve().parent
        firmware = host.parent / 'main'
        speaker = (firmware / 'speaker.c').read_text()
        controls = speaker[speaker.index('static void controls('):
                           speaker.index('static bool speaker_tx_init(')]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'controls.inc').write_text(controls)
            flags = []
            if rc2:
                channel = (firmware / 'remote_channel.c').read_text()
                (Path(tmp) / 'rc2_state.inc').write_text(
                    channel[channel.index('#define RC2_IDLE_MS '):channel.index('static bool channel_guard(')])
                flags.append('-DRC2_TEST')
            program = Path(tmp) / 'controls'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', *flags, '-I', tmp,
                            '-I', firmware, host / 'remote_controls_harness.c',
                            firmware / 'remote_lease.c', firmware / 'remote_wire.c',
                            '-o', program], check=True)
            for scenario, expected in (
                ('tap-override-then-hold', 'ready=1 denied=0 tap=0 hold=1'),
                ('hold-override-then-tap', 'ready=1 denied=0 tap=1 hold=0'),
                ('held-at-ready', drawn_during_press),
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
