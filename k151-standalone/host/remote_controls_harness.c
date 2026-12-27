/* Compiled with the production controls loop and RC1 adapter; only I/O is synthetic. */
#include <assert.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "remote_lease.h"
#include "wifi_link.h"
#include "wire_io.h"

typedef void *i2c_master_bus_handle_t;
typedef uint32_t TickType_t;
#define pdMS_TO_TICKS(ms) (ms)
#define portTICK_PERIOD_MS 1
static void *touch;
static size_t tick, start_tick = 3, command_offset, finish;
static size_t held_at = 4, release_at, fresh_at, fresh_release;
static bool pressed_during_draw, ready, denied, cue;
static unsigned taps, holds;
static wire_owner_t owner;
static uint32_t generation;
static const char start[] = "RC1 START 0123456789abcdef\n";

static uint32_t remote_clock_ms(void) { return (uint32_t)(tick * 40); }
static TickType_t xTaskGetTickCount(void) { return remote_clock_ms(); }
static bool rd(void *dev, unsigned reg, uint8_t *out, size_t len)
{
    (void)dev;
    assert(reg == 2 && len == 1);
    *out = (tick >= held_at && tick < release_at) ||
           (tick >= fresh_at && tick < fresh_release);
    return true;
}
static void vTaskDelay(TickType_t delay)
{
    assert(delay == 40);
    size_t first_pressed_poll = pressed_during_draw ? start_tick + 1 : held_at;
    if (ready && tick == start_tick) assert(cue);
    if (ready && tick >= first_pressed_poll) assert(!cue);
    if (++tick != finish) return;
    assert(!cue);
    printf("ready=%d denied=%d tap=%u hold=%u\n", ready, denied, taps, holds);
    exit(0);
}
static int usb_serial_jtag_ll_read_rxfifo(uint8_t *out, unsigned n)
{ (void)out; (void)n; return 0; }
void simstim_wifi_provision_usb(void) { abort(); }
static bool play_pcm(const uint8_t *bytes, size_t n) { (void)bytes; (void)n; abort(); }
static void dispatch_look(void *bus, const char *cmd) { (void)bus; (void)cmd; abort(); }
static void expire_update(void) {}
static void tap_update(void) { ++taps; }
static void room_voice_turn(void) { ++holds; }
static const uint8_t clip[1], endclip[1];

wire_owner_t wire_owner(void) { return owner; }
uint32_t wire_session(void) { return generation; }
uint32_t wifi_link_session(void) { return 7; }
uint32_t wifi_link_authenticated_wifi(void) { return 7; }
void wifi_link_abort(uint32_t expected) { (void)expected; abort(); }
bool wire_transaction_begin(wire_owner_t selected, uint32_t session)
{
    assert(selected == WIRE_WIFI && session == 7);
    owner = selected;
    generation = session;
    return true;
}
void wire_transaction_end(void) { generation = 0; }
int wifi_link_read(uint32_t session, void *out, size_t n)
{
    assert(session == 7 && n == 1);
    if (tick != start_tick || command_offset == sizeof(start) - 1) return 0;
    *(char *)out = start[command_offset++];
    return 1;
}
int wire_read(void *out, size_t n) { return wifi_link_read(generation, out, n); }
int wire_printf(const char *fmt, ...) { assert(strncmp(fmt, "TAP_EVENT ", 10) == 0); return 0; }
bool wifi_link_try_write_wifi(uint32_t expected, const void *bytes, size_t len)
{
    assert(expected == 7);
    ready = len == 10 && memcmp(bytes, "RC1 READY\n", len) == 0;
    denied = len == 11 && memcmp(bytes, "RC1 DENIED\n", len) == 0;
    assert(ready || denied);
    return true;
}
bool board_remote_show(void)
{
    if (pressed_during_draw) held_at = tick;
    return cue = true;
}
bool board_remote_shown(void) { return cue; }
void board_remote_hide(void) { cue = false; }

/* Include the production controls function verbatim, like test_motor_dispatch. */
#include "controls.inc"

int main(int argc, char **argv)
{
    assert(argc == 2);
    if (!strcmp(argv[1], "tap-override-then-hold")) {
        release_at = 6; fresh_at = 7; fresh_release = 30;
    } else if (!strcmp(argv[1], "hold-override-then-tap")) {
        release_at = 28; fresh_at = 29; fresh_release = 31;
    } else if (!strcmp(argv[1], "held-at-ready")) {
        pressed_during_draw = true;
        release_at = 28; fresh_at = 29; fresh_release = 31;
    } else if (!strcmp(argv[1], "denied-while-pressed")) {
        start_tick = 4;
        release_at = 28; fresh_at = 32; fresh_release = 34;
    } else {
        abort();
    }
    finish = fresh_release + 1;
    controls(NULL);
    abort();
}
