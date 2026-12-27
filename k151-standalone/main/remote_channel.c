#include "remote_channel.h"
#include "remote_lease.h"
#include "simstim_public_config.h"
#include "wifi_link.h"
#include "esp_timer.h"
#include "esp_tls.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mbedtls/platform_util.h"
#include "mbedtls/ssl.h"
#include <fcntl.h>
#include <limits.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>

#if !defined(CONFIG_ESP_TLS_PSK_VERIFICATION)
#error "RC2 requires ESP TLS PSK support"
#endif

#define RC2_IDLE_MS 5000u
#define RC2_MAX_MS 120000u
#define RC2_ACTION_US 4500000
#define RC2_IO_US 1000000

/* One slot, one producer (TLS worker), one consumer (controls). A RUNNING
 * slot is never reused until controls has stopped hardware and wiped it.
 * The TLS worker alone reads/frees a DONE reply, even after disconnect. */
enum { FREE, READY, RUNNING, DONE, ABANDONED };
static atomic_uint slot;
static rc2_command_t request;
static bool success;
static rc2_media_t *response;
static atomic_uint pair_generation, pair_local_epoch, local_epoch;
/* Zero = detached, UINT_MAX = shutdown in progress, otherwise fd + 1.
 * Only the worker destroys TLS / closes its FD, after this handoff. */
static atomic_uint socket_slot;
static atomic_bool leased;
static atomic_bool cleanup_pending, shutdown_fault;
static atomic_uint started, renewed;

/* Controls-task private: keep ownership until it has processed revocation. */
static bool owns_cue, interrupted;
static rc2_guard_t current_touch_clear;
static bool (*cleanup_media)(void);

static uint32_t clock_ms(void) { return (uint32_t)(esp_timer_get_time() / 1000); }

static bool live(uint32_t generation)
{
    return generation && wifi_link_authenticated_wifi() == generation;
}

static bool pair_live(void)
{
    const unsigned epoch = atomic_load(&local_epoch);
    return !atomic_load(&shutdown_fault) && !(epoch & 1u) && epoch == atomic_load(&pair_local_epoch) &&
           live(atomic_load(&pair_generation));
}

static bool lease_live(void)
{
    if (!pair_live() || !atomic_load(&leased) || !board_remote_shown()) return false;
    const uint32_t now = clock_ms();
    return now - atomic_load(&started) < RC2_MAX_MS &&
           now - atomic_load(&renewed) < RC2_IDLE_MS;
}

bool rc2_controls_live(void) { return lease_live(); }

static void wipe_media(rc2_media_t *media)
{
    if (!media) return;
    mbedtls_platform_zeroize(media, sizeof *media);
    free(media);
}

static void rc2_revoke(void) { atomic_store(&pair_generation, 0); }

static bool release_cue(void)
{
    atomic_store(&cleanup_pending, true);
    atomic_store(&leased, false);
    const bool off = !cleanup_media || cleanup_media();
    if (!off) {
        atomic_store(&shutdown_fault, true);
        rc2_revoke();
    }
    if (owns_cue) board_remote_hide();
    owns_cue = false;
    atomic_store(&cleanup_pending, false);
    return off;
}

void rc2_controls_set_cleanup(bool (*cleanup)(void)) { cleanup_media = cleanup; }

void rc2_controls_fail(void)
{
    rc2_revoke();
    release_cue();
}

static void shutdown_channel(void)
{
    for (unsigned state = atomic_load(&socket_slot); state; state = atomic_load(&socket_slot)) {
        if (state == UINT_MAX) { vTaskDelay(1); continue; }
        if (atomic_compare_exchange_strong(&socket_slot, &state, UINT_MAX)) {
            (void)shutdown((int)(state - 1), SHUT_RDWR);
            atomic_store(&socket_slot, 0);
            return;
        }
    }
}

void rc2_local_begin(void)
{
    atomic_fetch_add(&local_epoch, 1); /* Odd is busy, never nest. */
    rc2_revoke();
    shutdown_channel();
    release_cue();
}

void rc2_local_end(void) { atomic_fetch_add(&local_epoch, 1); }

static bool action_live(void)
{
    if (owns_cue && !current_touch_clear()) {
        interrupted = true;
        rc2_revoke();
        return false;
    }
    return lease_live();
}

bool rc2_controls_observe(bool local_override)
{
    bool consume = owns_cue && local_override;
    if (owns_cue && (local_override || !lease_live())) {
        rc2_revoke();
        release_cue();
    }
    return consume;
}

bool rc2_controls_poll(bool local_override, rc2_guard_t touch_clear,
                       rc2_execute_t execute, void *context)
{
    bool consume = rc2_controls_observe(local_override);
    unsigned expected = READY;
    if (!atomic_compare_exchange_strong(&slot, &expected, RUNNING)) return consume;

    rc2_media_t *media = NULL;
    bool ok = false;
    if (!local_override && pair_live() && touch_clear) {
        if (request == RC2_START) {
            if (!owns_cue && touch_clear() && pair_live() && board_rc2_show()) {
                owns_cue = true;
                const uint32_t now = clock_ms();
                atomic_store(&started, now);
                atomic_store(&renewed, now);
                atomic_store(&leased, true);
                ok = touch_clear();
                consume |= !ok;
                ok = ok && lease_live();
            }
        } else {
            current_touch_clear = touch_clear;
            interrupted = false;
            if (action_live()) {
                if (request == RC2_STOP) {
                    ok = release_cue() && pair_live();
                } else if (execute) {
                    atomic_store(&renewed, clock_ms());
                    bool executed = execute(request, &media, action_live, context);
                    ok = action_live() && executed;
                    if (request == RC2_MEDIA)
                        ok = ok && media && media->audio_bytes &&
                             media->audio_bytes <= RC2_AUDIO_MAX && !(media->audio_bytes & 1u);
                    else ok = ok && !media;
                }
            }
            consume |= interrupted;
            current_touch_clear = NULL;
        }
    }
    if (!ok) {
        rc2_revoke();
        wipe_media(media);
        media = NULL;
        release_cue();
    }
    success = ok;
    response = media;
    expected = RUNNING;
    if (!atomic_compare_exchange_strong(&slot, &expected, DONE)) {
        wipe_media(response);
        response = NULL;
        atomic_store(&slot, FREE);
        release_cue();
    }
    return consume;
}

static void discard_request(void)
{
    unsigned state = atomic_load(&slot);
    for (;;) {
        switch (state) {
        case FREE: case ABANDONED: return;
        case DONE:
            wipe_media(response);
            response = NULL;
            atomic_store(&slot, FREE);
            return;
        default:
            if (atomic_compare_exchange_strong(&slot, &state,
                                               state == RUNNING ? ABANDONED : FREE)) return;
        }
    }
}

static bool channel_guard(bool require_lease)
{
    return pair_live() && (!require_lease || lease_live());
}

static bool send_bytes(esp_tls_t *conn, const void *data, size_t size,
                       bool require_lease, int64_t until)
{
    const char *p = data;
    while (size && channel_guard(require_lease) && esp_timer_get_time() < until) {
        size_t chunk = size > 1024 ? 1024 : size;
        ssize_t n = esp_tls_conn_write(conn, p, chunk);
        if (n > 0 && (size_t)n <= chunk) { p += n; size -= n; }
        else if (n == ESP_TLS_ERR_SSL_WANT_READ || n == ESP_TLS_ERR_SSL_WANT_WRITE)
            vTaskDelay(1);
        else return false;
    }
    return !size && channel_guard(require_lease) && esp_timer_get_time() < until;
}

static size_t read_line(esp_tls_t *conn, char *out, size_t cap, bool require_lease)
{
    const int64_t until = esp_timer_get_time() + RC2_IO_US;
    size_t used = 0;
    while (used < cap && channel_guard(require_lease) && esp_timer_get_time() < until) {
        ssize_t n = esp_tls_conn_read(conn, out + used, 1);
        if (n == 1) {
            if (out[used++] == '\n')
                return esp_timer_get_time() < until && channel_guard(require_lease) ? used : 0;
        } else if (n == ESP_TLS_ERR_SSL_WANT_READ || n == ESP_TLS_ERR_SSL_WANT_WRITE)
            vTaskDelay(1);
        else return 0;
    }
    return 0;
}

static rc2_command_t parse_command(const char *line, size_t n)
{
    static const char *const commands[] = {
        [RC2_IDLE] = "RC2 IDLE\n", [RC2_START] = "RC2 START\n", [RC2_MEDIA] = "RC2 MEDIA\n",
        [RC2_LEFT] = "RC2 LEFT\n", [RC2_RIGHT] = "RC2 RIGHT\n", [RC2_UP] = "RC2 UP\n",
        [RC2_DOWN] = "RC2 DOWN\n", [RC2_HOME] = "RC2 HOME\n", [RC2_STOP] = "RC2 STOP\n",
    };
    for (unsigned i = RC2_IDLE; i <= RC2_STOP; ++i)
        if (strlen(commands[i]) == n && !memcmp(line, commands[i], n)) return (rc2_command_t)i;
    return RC2_INVALID;
}

static bool service_request(esp_tls_t *conn, rc2_command_t command)
{
    if (atomic_load(&slot) != FREE) return false;
    request = command;
    atomic_store(&slot, READY);
    const int64_t until = esp_timer_get_time() + RC2_ACTION_US;
    while (pair_live() && atomic_load(&slot) != DONE && esp_timer_get_time() < until) {
        /* No input is legal before the response. A nonblocking read also
         * detects TLS close/EOF while controls is inside a driver call. */
        char premature;
        ssize_t n = esp_tls_conn_read(conn, &premature, 1);
        if (n != ESP_TLS_ERR_SSL_WANT_READ && n != ESP_TLS_ERR_SSL_WANT_WRITE) return false;
        vTaskDelay(1);
    }
    if (atomic_load(&slot) != DONE || !success || !pair_live() || esp_timer_get_time() >= until)
        return false;
    const int64_t io_until = esp_timer_get_time() + RC2_IO_US;
    bool ok;
    if (command == RC2_MEDIA) {
        char header[40];
        int n = snprintf(header, sizeof header, "RC2 DATA %u %u\n", RC2_VIDEO_BYTES,
                         (unsigned)response->audio_bytes);
        ok = n > 0 && (size_t)n < sizeof header &&
             send_bytes(conn, header, (size_t)n, true, io_until) &&
             send_bytes(conn, response->video, sizeof response->video, true, io_until) &&
             send_bytes(conn, response->audio, response->audio_bytes, true, io_until);
    } else {
        ok = send_bytes(conn, "RC2 OK\n", sizeof "RC2 OK\n" - 1,
                        command != RC2_STOP, io_until);
    }
    discard_request();
    return ok;
}

static void run_channel(esp_tls_t *conn, uint32_t generation, const char pair[RC2_PAIR_SIZE])
{
    int fd = -1;
    unsigned epoch = atomic_load(&local_epoch);
    if ((epoch & 1u) || atomic_load(&slot) != FREE || atomic_load(&leased) ||
        atomic_load(&cleanup_pending) || atomic_load(&shutdown_fault)) return;
    if (esp_tls_get_conn_sockfd(conn, &fd) != ESP_OK || fd < 0) return;
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) != 0) return;
    atomic_store(&socket_slot, (unsigned)fd + 1);
    atomic_store(&pair_local_epoch, epoch);
    atomic_store(&pair_generation, generation);
    char line[sizeof "RC2 PAIRED\n" - 1];
    if (!send_bytes(conn, pair, RC2_PAIR_SIZE, false, esp_timer_get_time() + RC2_IO_US) ||
        read_line(conn, line, sizeof line, false) != sizeof line ||
        memcmp(line, "RC2 PAIRED\n", sizeof line)) goto close;
    for (;;) {
        bool active = atomic_load(&leased);
        if (!send_bytes(conn, "RC2 POLL\n", sizeof "RC2 POLL\n" - 1, active,
                        esp_timer_get_time() + RC2_IO_US)) break;
        size_t size = read_line(conn, line, sizeof line, active);
        rc2_command_t command = parse_command(line, size);
        if (command == RC2_INVALID ||
            (command != RC2_IDLE && !service_request(conn, command))) break;
        vTaskDelay(pdMS_TO_TICKS(atomic_load(&leased) ? 80 : 500));
    }
close:
    rc2_revoke();
    shutdown_channel();
    discard_request();
}

static uint8_t channel_key[32]; /* Set before starting TLS worker; immutable. */

static void remote_channel_task(void *arg)
{
    (void)arg;
    static const int suites[] = {MBEDTLS_TLS_PSK_WITH_AES_128_GCM_SHA256, 0};
    psk_hint_key_t psk = {.key = channel_key, .key_size = sizeof channel_key,
                          .hint = SIMSTIM_LINK_IDENTITY "-rc2"};
    esp_tls_cfg_t config = {.psk_hint_key = &psk, .timeout_ms = 2000,
                            .tls_version = ESP_TLS_VER_TLS_1_2, .ciphersuites_list = suites};
    for (;;) {
        char pair[RC2_PAIR_SIZE];
        const unsigned epoch = atomic_load(&local_epoch);
        uint32_t generation = wifi_link_rc2_pair(pair);
        if (!atomic_load(&shutdown_fault) && !(epoch & 1u) && live(generation)) {
            esp_tls_t *conn = esp_tls_init();
            if (conn && esp_tls_conn_new_sync(SIMSTIM_LINK_HOST, sizeof SIMSTIM_LINK_HOST - 1,
                                             SIMSTIM_CONSOLE_PORT, &config, conn) == 1 &&
                atomic_load(&local_epoch) == epoch) {
                run_channel(conn, generation, pair);
            }
            if (conn) esp_tls_conn_destroy(conn);
        }
        mbedtls_platform_zeroize(pair, sizeof pair);
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}

bool rc2_start(const uint8_t key[32])
{
    memcpy(channel_key, key, sizeof channel_key);
    if (xTaskCreate(remote_channel_task, "rc2_link", 8192, NULL, 2, NULL) == pdPASS) return true;
    mbedtls_platform_zeroize(channel_key, sizeof channel_key);
    return false;
}
