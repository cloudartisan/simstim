"""Exercise the real board display functions with deterministic hardware shims."""
from pathlib import Path
import subprocess
import tempfile
import unittest

MAIN = Path(__file__).resolve().parents[1] / 'main'


class IdlePortrait(unittest.TestCase):
    def test_idle_warning_and_activity_transitions(self):
        board = (MAIN / 'board.c').read_text()
        start = board.index('bool board_init(void)')
        end = board.index('/* Query paths share', start)
        helpers = '#include "idle_portrait.h"' if (MAIN / 'idle_portrait.h').is_file() else ''
        unit = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdatomic.h>
#include "room_voice.h"
#define LCD_WIDTH 320
#define LCD_HEIGHT 240
#define ESP_OK 0
#define TAG "test"
#define pdMS_TO_TICKS(n) (n)
#define ESP_LOGE(...) ((void)0)
#define ESP_LOGI(...) ((void)0)
''' + helpers + r'''
static int screen_lock, locked, frames, lcd_error, cue, visible;
static bool portrait_visible;
static int s_touch=1, s_i2c=1, proximity=1, touch_ok=1, polls;
static uint16_t s_frame[LCD_WIDTH * LCD_HEIGHT];
const uint8_t _binary_flatline_rgb565_start[LCD_WIDTH * LCD_HEIGHT * 2] = {0xa5};
typedef int i2c_master_bus_handle_t;
static int xSemaphoreCreateMutex(void) { return 1; }
static int xSemaphoreTake(int m, int t) { (void)m; (void)t; if(locked) return 0; return locked=1; }
static void xSemaphoreGive(int m) { (void)m; assert(locked); locked=0; }
static int init_i2c_bus(void) { return 0; }
static bool init_py32_servo_gate(void) { return true; }
static int init_power_and_io(void) { return 0; }
static int init_lcd(void) { return 0; }
static bool verify_py32_vm_en_low(void) { return true; }
bool speaker_init(int i) { return i; }
static bool poll_ltr(uint16_t *v) { ++polls; *v=7; return proximity; }
static int reg_read(int d, int r, uint8_t *v, int n, int t) {
    (void)d; (void)r; (void)n; (void)t; *v=0; return !touch_ok;
}
static void draw_text(int x,int y,const char *text,int s,int c) {
    (void)x; (void)y; (void)s; (void)c;
    if (!strcmp(text,"SIMSTIM")) cue=1;
    if (!strcmp(text,"CAMERA ON")) cue=2;
    if (!strcmp(text,"MOVING")) cue=3;
    if (!strcmp(text,"LTR COUNT --")) cue |= 4;
    if (!strcmp(text,"TOUCH --")) cue |= 8;
    if (!strcmp(text,"LISTENING")) cue=10;
    if (!strcmp(text,"WORKING")) cue=11;
    if (!strcmp(text,"SPEAKING")) cue=12;
    if (!strcmp(text,"CAM MIC ACCESS")) cue=16;
    if (!strcmp(text,"MIC MAY BE ON")) cue |= 32;
}
static int lcd_flush(void) {
    ++frames; if (lcd_error) { cue=0; return -1; }
    if (!cue) {
        assert(memcmp(s_frame, idle_portrait, sizeof(s_frame)) == 0);
    }
    visible=cue; cue=0; return ESP_OK;
}
''' + board[start:end] + r'''
int main(void) {
    assert(board_init() && visible==0);
    board_tick(1); assert(visible==0 && frames==1 && polls==1);
    board_tick(2); assert(frames==1 && polls==2);
    assert(board_look_cue(true) && visible==2 && locked);
    board_tick(3); assert(visible==2 && frames==2);
    board_look_end(); board_tick(4); assert(visible==0 && !locked);
    assert(board_look_cue(false) && visible==3);
    proximity=0; board_look_end(); board_tick(5); assert(visible==4);
    proximity=1; touch_ok=0; board_tick(6); assert(visible==8);
    touch_ok=1; board_tick(7); assert(visible==0);
    lcd_error=1; assert(!board_look_cue(true) && !locked);
    board_tick(8); const int before=frames;
    lcd_error=0; board_tick(9); assert(visible==0 && frames==before+1);
    assert(board_room_frame(0,PHASE_NONE,PHASE_LISTEN,0) && visible==10);
    board_tick(10); assert(visible==10);
    assert(board_room_frame(1,PHASE_LISTEN,PHASE_WORK,2) && visible==11);
    assert(((uint8_t*)s_frame)[0]==0xa5);
    assert(board_room_frame(1,PHASE_WORK,PHASE_SPEAK,3) && visible==12);
    proximity=0; assert(!board_room_frame(1,PHASE_SPEAK,PHASE_SPEAK,4));
    board_tick(11); assert(visible==4);
    proximity=1; board_room_end(); board_tick(12); assert(visible==0);
    assert(board_rc2_show() && visible==16);
    board_rc2_mic_pending(true);
    board_tick(13); assert(visible==16 && board_remote_shown());
    proximity=touch_ok=0;
    board_tick(14); assert(visible==(32|4|8) && !board_remote_shown());
    proximity=touch_ok=1;
    board_tick(15); assert(visible==32);
    assert(!board_rc2_show() && !board_remote_show() && !board_look_cue(false));
    assert(!board_room_frame(0,PHASE_NONE,PHASE_LISTEN,0) && visible==32);
    board_rc2_mic_pending(false);  /* Confirmed hardware shutdown, not just revocation. */
    board_tick(16); assert(visible==0 && !locked);
    return 0;
}
'''
        with tempfile.TemporaryDirectory() as temp:
            src = Path(temp) / 'display.c'
            exe = Path(temp) / 'display'
            src.write_text(unit)
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-I', str(MAIN), str(src), '-o', str(exe)], check=True)
            subprocess.run([str(exe)], check=True)


if __name__ == '__main__':
    unittest.main()
