/* Native driver for test_joined_rc2.py. The callback transports application
 * bytes over real host TLS; no Wi-Fi, USB, ESP TLS, panel or audio driver runs.
 * Like remote_controls_harness.c, compile the unmodified controls function.
 * Like remote_channel_worker_harness.c, enter the real per-connection worker. */
#define _POSIX_C_SOURCE 200809L
#include <fcntl.h>
#include <setjmp.h>
#include <stdlib.h>
#include <sys/types.h>
#include <time.h>
#include <zlib.h>
#include "remote_channel.h"
#include "remote_lease.h"
#include "room_voice.h"
#include "wifi_link.h"
#include "wire_io.h"

#define SIMSTIM_LINK_IDENTITY "synthetic"
#define SIMSTIM_LINK_HOST "example.invalid"
#define SIMSTIM_CONSOLE_PORT 18768
#define CONFIG_ESP_TLS_PSK_VERIFICATION 1
#define ESP_TLS_ERR_SSL_WANT_READ (-2)
#define ESP_TLS_ERR_SSL_WANT_WRITE (-3)
#define ESP_TLS_VER_TLS_1_2 2
#define MBEDTLS_TLS_PSK_WITH_AES_128_GCM_SHA256 1
#define ESP_OK 0
#define pdPASS 1
#define pdTRUE 1
#define portMAX_DELAY UINT32_MAX
#define portTICK_PERIOD_MS 1
#define pdMS_TO_TICKS(ms) (ms)
#define MALLOC_CAP_SPIRAM 1
#define MALLOC_CAP_8BIT 2

typedef uint32_t TickType_t;
typedef void *i2c_master_bus_handle_t;
typedef unsigned *SemaphoreHandle_t;
typedef struct { int fd; } esp_tls_t;
typedef struct { uint8_t *key; size_t key_size; const char *hint; } psk_hint_key_t;
typedef struct {
    psk_hint_key_t *psk_hint_key;
    int timeout_ms, tls_version;
    const int *ciphersuites_list;
} esp_tls_cfg_t;

/* Channel 0 = primary; channel 1 = RC2. 0 from RX is would-block. */
static int (*receive)(int, void *, size_t);
static int (*transmit)(int, const void *, size_t);
static void (*on_idle)(void);
static unsigned poll_tick, release_tick, n_idle, played_tap, played_room, faults;
static uint32_t millis, generation, random_word;
static bool in_controls;
static bool browser_mode, remote_cue;
static unsigned remote_media, remote_moves;
static unsigned mic_opens, mic_closes, audio_block;
static bool console_rx;
static uint32_t next_pcm;
static jmp_buf control_return;
static char offer[RC2_OFFER_SIZE];
static unsigned mutex, frames, capture_leg;
static enum room_phase panel;
static void *touch;
static const uint8_t clip[1], endclip[1], quiet_clip[1], quiet_end[1], fail_clip[1], fail_end[1];

static void controls(void *bus);
static void active_controls(void);
static bool command_running(void);
static uint32_t browser_ms(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint32_t)(now.tv_sec * 1000ull + now.tv_nsec / 1000000);
}
static void vTaskDelay(TickType_t delay)
{
    if (browser_mode && in_controls && delay == 1) {
        if (!command_running()) longjmp(control_return, 1);
        nanosleep(&(const struct timespec){.tv_nsec=1000000}, NULL);
        return;
    }
    millis += delay;
    if (in_controls && delay == 40 && ++poll_tick > release_tick) longjmp(control_return, 1);
    if (browser_mode && !in_controls) {
        if (delay == 500) on_idle();
        if (delay == 80) nanosleep(&(const struct timespec){.tv_nsec=80000000}, NULL);
        active_controls();
        return;
    }
    if (delay == 500 && !in_controls) {
        ++n_idle;
        on_idle();
        if (release_tick && setjmp(control_return) == 0) {
            in_controls = true;
            controls(NULL);
        }
        in_controls = false;
        release_tick = 0;
    }
}
static void taskYIELD(void) { vTaskDelay(1); }
static TickType_t xTaskGetTickCount(void) { return browser_mode ? browser_ms() : millis; }
static int64_t esp_timer_get_time(void) { return (int64_t)xTaskGetTickCount() * 1000; }
static uint32_t remote_clock_ms(void) { return millis; }
static uint32_t esp_random(void) { return ++random_word; }
static void *heap_caps_malloc(size_t n, int flags) { (void)flags; return malloc(n); }
static uint32_t esp_rom_crc32_le(uint32_t crc, const uint8_t *p, size_t n) { return crc32(crc, p, n); }
static void mbedtls_platform_zeroize(void *p, size_t n) { memset(p, 0, n); }

static int xTaskCreate(void (*task)(void *), const char *name, int stack,
                       void *arg, int priority, void *handle)
{
    (void)task; (void)name; (void)stack; (void)arg; (void)priority; (void)handle;
    ++faults;
    return 0;
}
static esp_tls_t *esp_tls_init(void) { ++faults; return NULL; }
static int esp_tls_conn_new_sync(const char *host, int len, int port,
                                const esp_tls_cfg_t *cfg, esp_tls_t *conn)
{
    (void)host; (void)len; (void)port; (void)cfg; (void)conn;
    ++faults;
    return 0;
}
static void esp_tls_conn_destroy(esp_tls_t *conn) { (void)conn; ++faults; }
static int esp_tls_get_conn_sockfd(esp_tls_t *conn, int *fd) { *fd = conn->fd; return ESP_OK; }
static ssize_t esp_tls_conn_write(esp_tls_t *conn, const char *p, size_t n)
{
    (void)conn;
    return transmit(1, p, browser_mode && n > 64 ? 61 : n > 2 ? 2 : n);
}
static ssize_t esp_tls_conn_read(esp_tls_t *conn, char *p, size_t n)
{
    (void)conn;
    int got = receive(1, p, n > 2 ? 2 : n);
    return got ? got : ESP_TLS_ERR_SSL_WANT_READ;
}

static SemaphoreHandle_t xSemaphoreCreateMutex(void) { mutex = 0; return &mutex; }
static int xSemaphoreTake(SemaphoreHandle_t p, uint32_t wait)
{ (void)wait; if (*p) return 0; *p = 1; return pdTRUE; }
static void xSemaphoreGive(SemaphoreHandle_t p) { *p = 0; }
static int usb_serial_jtag_ll_read_rxfifo(uint8_t *p, unsigned n) { (void)p; (void)n; return 0; }
void simstim_wifi_provision_usb(void) { ++faults; }
uint32_t wifi_link_session(void) { return generation; }
uint32_t wifi_link_authenticated_wifi(void) { return generation; }
uint32_t wifi_link_rc2_pair(char out[RC2_PAIR_SIZE]) { rc2_pair(out, offer); return generation; }
int wifi_link_read(uint32_t session, void *p, size_t n)
{ return session == generation ? receive(0, p, n > 3 ? 3 : n) : -1; }
bool wifi_link_write(uint32_t session, const void *p, size_t n)
{ return session == generation && transmit(0, p, n) == (int)n; }
bool wifi_link_try_write_wifi(uint32_t session, const void *p, size_t n)
{ return wifi_link_write(session, p, n); }
bool wifi_link_write_until(uint32_t session, const void *p, size_t n, uint32_t deadline)
{ return millis < deadline && wifi_link_write(session, p, n); }
void wifi_link_abort(uint32_t session) { (void)session; ++faults; }

static bool rd(void *dev, unsigned reg, uint8_t *out, size_t len)
{
    (void)dev;
    if (reg != 2 || len != 1) { ++faults; return false; }
    *out = poll_tick >= 4 && poll_tick < release_tick;
    return true;
}
bool board_remote_show(void) { ++faults; return false; }
bool board_rc2_show(void)
{ if (!browser_mode || remote_cue) { ++faults; return false; } return remote_cue = true; }
bool board_remote_shown(void) { return remote_cue; }
static bool mic_pending;
void board_rc2_mic_pending(bool pending) { mic_pending = pending; }
void board_remote_hide(void)
{ if (!remote_cue || (console_rx && !mic_pending)) ++faults; remote_cue = false; }
bool room_touch(void) { return false; }
bool board_room_active(enum room_phase phase) { return phase == panel; }
bool board_room_frame(unsigned agent, enum room_phase previous, enum room_phase phase, unsigned frame)
{ (void)agent; (void)frame; if (previous != panel) return false; panel = phase; return true; }
void board_room_end(void) { panel = PHASE_NONE; capture_leg = 0; }
bool room_mic_acquire(void) { return true; }
bool room_mic_release(void) { return true; }
bool mic_open(void) { frames = 0; ++capture_leg; return true; }
bool mic_open_console(bool (*allowed)(void))
{
    if (!allowed() || !remote_cue || console_rx) { ++faults; return false; }
    ++mic_opens;
    audio_block = 0;
    next_pcm = browser_ms() + 20;
    return console_rx = true;
}
int mic_read_console(int16_t samples[SAMPLES])
{
    if (!console_rx || !remote_cue) { ++faults; return -1; }
    if ((int32_t)(browser_ms() - next_pcm) < 0) return 0;
    for (unsigned i = 0; i < SAMPLES; ++i) samples[i] = INT16_MIN + audio_block;
    ++audio_block;
    next_pcm += 20;
    return 1;
}
static unsigned fail_close_at;
void joined_fail_mic_close(unsigned attempt) { fail_close_at = attempt; }
bool mic_close(void)
{
    if (console_rx && ++mic_closes == fail_close_at) return false;
    console_rx = false;
    return true;
}
bool mic_frame(int16_t samples[SAMPLES])
{
    /* Four voiced frames, then silence; the follow-up leg is all quiet. */
    for (unsigned i = 0; i < SAMPLES; ++i)
        samples[i] = browser_mode ? (i == 0 ? INT16_MIN : 0) : capture_leg == 1 && frames < 4 ? 1000 : 0;
    ++frames;
    return true;
}
static bool expected_speech(const uint8_t *p, size_t n)
{
    if (n != 320) return false;
    for (size_t i = 0; i < n; ++i) if (p[i] != (i % 2 ? 0 : 1)) return false;
    return true;
}
static bool play_pcm(const uint8_t *p, size_t n)
{ if (!expected_speech(p, n)) return false; ++played_tap; return true; }
bool room_play(const uint8_t *p, size_t n, unsigned agent)
{
    if (agent == 3) return panel == PHASE_WORK && n == 3200;
    if (agent || panel != PHASE_WORK || !expected_speech(p, n)) return false;
    ++played_room;
    panel = PHASE_SPEAK;
    return true;
}
static void dispatch_look(i2c_master_bus_handle_t bus, const char *cmd)
{ (void)bus; (void)cmd; ++faults; }
static int i2c_master_transmit_receive(void *dev, const uint8_t *reg, size_t tx,
                                      uint8_t *out, size_t rx, int timeout)
{
    return tx == 1 && timeout == 25 && rd(dev, *reg, out, rx) ? ESP_OK : -1;
}
bool camera_rc2_frame(i2c_master_bus_handle_t bus, uint8_t *video, rc2_guard_t guard)
{
    if (bus || !browser_mode || !remote_cue || !guard()) { ++faults; return false; }
    ++remote_media;
    for (size_t i = 0; i < RC2_VIDEO_BYTES; i += 2) { video[i] = 0xf8; video[i + 1] = 0; }
    return guard();
}
bool motor_rc2(i2c_master_bus_handle_t bus, rc2_command_t command, rc2_guard_t guard)
{
    if (bus || !browser_mode || !remote_cue || console_rx || !guard() || command != RC2_HOME) {
        ++faults;
        return false;
    }
    ++remote_moves;
    return true;
}

#include "wire_io.c"
#include "room_voice.c"
#include "remote_channel.c"
static bool command_running(void) { return atomic_load(&slot) == RUNNING; }
#include "rc2_hardware.inc"
#include "tap.inc"
/* Do not change the actual test runner stdin flags. */
static int controls_fcntl(int fd, int op, int flags)
{ if (fd != 0 || op != F_SETFL || flags != O_NONBLOCK) ++faults; return 0; }
#define fcntl controls_fcntl
static bool board_touch_activity(void) { return false; }
#include "controls.inc"
#undef fcntl

static void active_controls(void)
{
    poll_tick = release_tick = 0;
    if (setjmp(control_return) == 0) {
        in_controls = true;
        controls(NULL);
    }
    in_controls = false;
}

int joined_start(int (*rx)(int, void *, size_t), int (*tx)(int, const void *, size_t),
                 void (*idle)(void))
{
    receive = rx;
    transmit = tx;
    on_idle = idle;
    faults = played_tap = played_room = 0;
    generation = 7;
    wire_io_init();
    rc2_offer(offer, (const uint8_t[16]){0x12, 0x34, 0x56, 0x78});
    return transmit(0, offer, sizeof offer);
}

/* One live PAIRED+IDLE exchange, then one physical gesture or a disconnect
 * driven synchronously at the worker's normal poll delay. */
unsigned joined_run(int fd, int gesture)
{
    poll_tick = n_idle = 0;
    release_tick = gesture == 1 ? 6 : gesture == 2 ? 27 : 0;
    char pair[RC2_PAIR_SIZE];
    uint32_t bound = wifi_link_rc2_pair(pair);
    esp_tls_t conn = {.fd = fd};
    run_channel(&conn, bound, pair);
    return n_idle;
}
unsigned joined_taps(void) { return played_tap; }
unsigned joined_holds(void) { return played_room; }
unsigned joined_faults(void) { return faults; }
unsigned joined_mic_opens(void) { return mic_opens; }
unsigned joined_mic_closes(void) { return mic_closes; }

unsigned joined_browser(int fd)
{
    browser_mode = true;
    remote_media = remote_moves = 0;
    mic_opens = mic_closes = 0;
    char pair[RC2_PAIR_SIZE];
    uint32_t bound = wifi_link_rc2_pair(pair);
    esp_tls_t conn = {.fd = fd};
    run_channel(&conn, bound, pair);
    active_controls();
    browser_mode = false;
    if (remote_cue && !fail_close_at) ++faults;
    return remote_media;
}
unsigned joined_moves(void) { return remote_moves; }
bool joined_mic_still_active(void) { return console_rx; }
bool joined_mic_warning(void) { return mic_pending && !remote_cue; }
bool joined_pcm_wiped(void) { return !rc2_pcm && !rc2_pcm_used && !response; }
