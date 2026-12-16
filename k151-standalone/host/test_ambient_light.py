"""Compile the production ALS acquisition with a synthetic sensor bus."""
import subprocess
import tempfile
import unittest
from pathlib import Path

BOARD = Path(__file__).resolve().parents[1] / 'main' / 'board.c'
STUB = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#define ESP_OK 0
#define pdMS_TO_TICKS(x) (x)
static bool s_ltr_ready = true, active;
static int s_ltr, polls, ready_after;
static void vTaskDelay(unsigned ms) { assert(ms > 0); }
static int reg_write(int dev, uint8_t reg, uint8_t value) {
    if (reg == 0x80) active = value == 1;
    else assert(reg == 0x85 && value == 1 && !active);
    return ESP_OK;
}
static int reg_read(int dev, uint8_t reg, uint8_t *data, size_t len, int timeout) {
    if (reg == 0x8c) {
        assert(active && len == 1);
        *data = ++polls >= ready_after ? 4 : 0;
    } else {
        assert(reg == 0x88 && len == 4);
        data[0] = active ? 0x34 : 0xff;
        data[1] = 0x12;
        data[2] = active ? 0x78 : 0xff;
        data[3] = 0x56;
    }
    return ESP_OK;
}
'''
RUN = r'''
int main(int argc, char **argv) {
    ready_after = atoi(argv[1]);
    uint16_t ch0=0, ch1=0;
    bool valid=board_ambient_light(&ch0,&ch1);
    assert(!active);
    if (ready_after == 3) {
        assert(valid && polls == 3 && ch0 == 0x5678 && ch1 == 0x1234);
    } else {
        assert(!valid && polls == 10 && ch0 == 0 && ch1 == 0);
    }
    return 0;
}
'''


class AmbientLight(unittest.TestCase):
    def test_waits_for_fresh_data_and_returns_to_standby_on_timeout(self):
        source = BOARD.read_text()
        driver = source[source.index('bool board_ambient_light('):source.index('static bool poll_ltr(')]
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / 'ambient'
            subprocess.run(['cc', '-std=c11', '-x', 'c', '-', '-o', binary],
                           input=STUB + driver + RUN, text=True, check=True)
            for ready_after in ('3', '99'):
                subprocess.run([binary, ready_after], cwd=directory, check=True)