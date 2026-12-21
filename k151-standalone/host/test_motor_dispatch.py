"""Exercise the production command dispatcher without touching hardware."""
from pathlib import Path
import subprocess
import tempfile
import unittest

SPEAKER = Path(__file__).resolve().parents[1] / 'main' / 'speaker.c'

STUBS = r'''
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#ifndef CONFIG_BT_NIMBLE_ENABLED
#define CONFIG_BT_NIMBLE_ENABLED 1
#endif
#define pdMS_TO_TICKS(x) (x)
#define MALLOC_CAP_SPIRAM 1
#define MALLOC_CAP_8BIT 2
#define WIRE_WIFI 1
typedef uint32_t TickType_t;
typedef int wire_owner_t;
typedef void *i2c_master_bus_handle_t;
static bool calibrated;
static int cues, starts, moves, frames, denied, light_reads;
static void *touch;
static unsigned update_bytes, update_crc, update_time, update_owner, update_session;
static uint8_t *update_pcm;
static inline bool motor_calibration_ready(void) {return calibrated;}
static bool board_look_cue(bool camera) {cues++; return true;}
static void board_look_end(void) {}
static bool camera_survey_begin(void *bus) {starts++; return true;}
static bool camera_survey_finish(void) {return true;}
static void camera_survey_glance(unsigned idx, void *ctx) {}
static bool motor_survey(void *bus, void (*glance)(unsigned, void *), void *ctx) {moves++; return calibrated;}
static bool motor_look(void *bus, const char *cmd) {moves++; return calibrated;}
static bool look_camera_capture(void *bus) {frames++; return true;}
static void wire_printf(const char *fmt, ...) {
    denied += !strcmp(fmt, "LOOK_ERROR device_calibration_missing_or_invalid\n");
    if (!strcmp(fmt, "LOOK_ERROR diagnostics_unavailable\n")) fputs(fmt, stdout);
    if (!strcmp(fmt, "%s")) {
        va_list args;
        va_start(args, fmt);
        fputs(va_arg(args, const char *), stdout);
        va_end(args);
    }
}
static void tap_refresh(void) {}
static bool rd(void *dev, int reg, uint8_t *out, size_t n) {return false;}
bool board_proximity_status(uint16_t *n, bool *sat) {return false;}
bool board_ambient_light(uint16_t *ch0, uint16_t *ch1) {
    light_reads++; *ch0 = 12; *ch1 = 4; return true;
}
#if CONFIG_BT_NIMBLE_ENABLED
static int ble_radio_diagnostic_line(bool wifi, char *out, size_t n) {
    return snprintf(out, n, "diagnostics fixture authenticated=%d\n", wifi);
}
#endif
static int wire_owner(void) {return WIRE_WIFI;}
static unsigned wire_session(void) {return 1;}
static unsigned xTaskGetTickCount(void) {return 0;}
static void vTaskDelay(unsigned n) {}
static void taskYIELD(void) {}
static int wire_read(void *buf, size_t n) {return -1;}
static void *heap_caps_malloc(size_t n, int caps) {return NULL;}
static uint32_t esp_rom_crc32_le(uint32_t crc, const void *buf, size_t n) {return 0;}
static void expire_update(void) {}
static void clear_update(void) {}
static bool play_pcm(const uint8_t *pcm, size_t n) {return true;}
'''

RUN = r'''
int main(int argc, char **argv) {
    if (argc != 3) return 2;
    calibrated = atoi(argv[2]) != 0;
    dispatch_look(NULL, argv[1]);
    if (!strcmp(argv[1], "AMBIENT_LIGHT") && light_reads != 1) return 3;
    printf("%d %d %d %d %d\n", cues, starts, moves, frames, denied);
    return 0;
}
'''


class MotorDispatch(unittest.TestCase):
    def test_ble_diagnostics_dispatch_with_and_without_nimble(self):
        source = SPEAKER.read_text()
        dispatch = source[source.index('static void dispatch_look('):source.index('static void controls(')]
        with tempfile.TemporaryDirectory() as tmp:
            for nimble, expected in ((0, 'LOOK_ERROR diagnostics_unavailable'),
                                     (1, 'diagnostics fixture authenticated=1')):
                with self.subTest(nimble=nimble):
                    program = Path(tmp) / f'dispatch-nimble-{nimble}'
                    subprocess.run(['cc', '-std=c11', '-Werror=implicit-function-declaration',
                                    f'-DCONFIG_BT_NIMBLE_ENABLED={nimble}',
                                    '-x', 'c', '-', '-o', program],
                                   input=STUBS + dispatch + RUN, text=True, check=True)
                    receipt = subprocess.check_output([program, 'BLE_DIAGNOSTICS', '0'], text=True)
                    self.assertEqual(receipt.splitlines(), [expected, '0 0 0 0 0'])

    def test_camera_and_motion_are_never_started_for_uncalibrated_motor_commands(self):
        source = SPEAKER.read_text()
        dispatch = source[source.index('static void dispatch_look('):source.index('static void controls(')]
        with tempfile.TemporaryDirectory() as tmp:
            program = Path(tmp) / 'dispatch'
            subprocess.run(['cc', '-std=c11', '-Werror=implicit-function-declaration',
                            '-x', 'c', '-', '-o', program],
                           input=STUBS + dispatch + RUN, text=True, check=True)
            for command in ('LOOK_SURVEY', 'LOOK_PROBE', 'LOOK_LEFT', 'LOOK_RIGHT',
                            'LOOK_UP', 'LOOK_DOWN', 'LOOK_HOME'):
                with self.subTest(command=command):
                    receipt = subprocess.check_output([program, command, '0'], text=True)
                    self.assertEqual(receipt.strip(), '0 0 0 0 1')
            self.assertEqual(subprocess.check_output([program, 'LOOK_FRAME', '0'], text=True).strip(), '1 0 0 1 0')
            self.assertEqual(subprocess.check_output([program, 'LOOK_SURVEY', '1'], text=True).strip(), '1 1 1 0 0')
            self.assertEqual(subprocess.check_output([program, 'AMBIENT_LIGHT', '0'], text=True).strip(), '0 0 0 0 0')
