/* Compiled with the production controls loop and RC1 adapter; only I/O is synthetic. */
#include <assert.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "remote_lease.h"
#include "wifi_link.h"
#include "wire_io.h"
#ifdef RC2_TEST
#include <limits.h>
#include <stdatomic.h>
#include <sys/socket.h>
#include "remote_channel.h"
#define SIMSTIM_CONSOLE_PORT 18768
static void stage_rc2(void), receipt_rc2(void);
#endif

typedef void *i2c_master_bus_handle_t;
typedef uint32_t TickType_t;
#define pdMS_TO_TICKS(ms) (ms)
#define portTICK_PERIOD_MS 1
static void *touch;
static size_t tick, start_tick = 3, finish;
#ifndef RC2_TEST
static size_t command_offset;
#endif
static size_t held_at = 4, release_at, fresh_at, fresh_release;
static bool pressed_during_draw, ready, denied, cue;
static unsigned taps, holds;
static wire_owner_t owner;
static uint32_t generation;
#ifndef RC2_TEST
static const char start[] = "RC1 START 0123456789abcdef\n";
#endif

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
#ifdef RC2_TEST
    if (tick == start_tick) receipt_rc2();
#endif
    size_t first_pressed_poll = pressed_during_draw ? start_tick + 1 : held_at;
    if (ready && tick == start_tick) assert(cue);
    if (ready && tick >= first_pressed_poll) assert(!cue);
    ++tick;
#ifdef RC2_TEST
    if (tick == start_tick) stage_rc2();
#endif
    if (tick != finish) return;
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
#ifdef RC2_TEST
    (void)out;
    return 0;
#else
    if (tick != start_tick || command_offset == sizeof(start) - 1) return 0;
    *(char *)out = start[command_offset++];
    return 1;
#endif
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

#ifdef RC2_TEST
bool board_rc2_show(void) { return board_remote_show(); }
static int64_t esp_timer_get_time(void) { return (int64_t)tick * 40000; }
static void mbedtls_platform_zeroize(void *p, size_t n) { memset(p, 0, n); }
#include "rc2_state.inc"
/* Script the network task at the atomic handoff, not the consent state. */
static void stage_rc2(void)
{
    atomic_store(&pair_generation, 7);
    request = RC2_START;
    atomic_store(&slot, READY);
}
static void receipt_rc2(void)
{
    assert(atomic_load(&slot) == DONE && !response);
    ready = success;
    denied = !success;
    discard_request();
}
static bool rc2_touch_clear(void) { uint8_t n; return rd(touch, 2, &n, 1) && !n; }
static bool rc2_mic_owned;
static bool rc2_between_frames(void) { abort(); }
static bool rc2_audio_drain(rc2_guard_t guard) { (void)guard; abort(); }
static bool rc2_audio_cleanup(void) { assert(!rc2_mic_owned); return true; }
static bool rc2_execute(rc2_command_t c, rc2_media_t **out, rc2_guard_t guard, void *bus)
{ (void)c; (void)out; (void)guard; (void)bus; abort(); }
#endif

/* Include the production controls function verbatim, like test_motor_dispatch. */
static bool board_touch_activity(void) { return false; }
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
