/* Compile the real worker. Substitute only ESP TLS, time and scheduler I/O. */
#include <assert.h>
#include <fcntl.h>
#include <stdint.h>
#include <string.h>
#include <sys/types.h>
#include <sys/socket.h>
#include <unistd.h>
#include "remote_channel.h"

#define SIMSTIM_LINK_IDENTITY "synthetic"
#define SIMSTIM_LINK_HOST "example.invalid"
#define SIMSTIM_CONSOLE_PORT 18768
#define CONFIG_ESP_TLS_PSK_VERIFICATION 1
#define ESP_TLS_ERR_SSL_WANT_READ (-1)
#define ESP_TLS_ERR_SSL_WANT_WRITE (-2)
#define ESP_TLS_VER_TLS_1_2 2
#define MBEDTLS_TLS_PSK_WITH_AES_128_GCM_SHA256 1
#define ESP_OK 0
#define pdPASS 1
#define pdMS_TO_TICKS(ms) (ms)

typedef struct {
    int fd;
    size_t read, written;
    char output[48000];
    unsigned mode;
    unsigned step;
} esp_tls_t;
typedef struct { uint8_t *key; size_t key_size; const char *hint; } psk_hint_key_t;
typedef struct {
    psk_hint_key_t *psk_hint_key;
    int timeout_ms, tls_version;
    const int *ciphersuites_list;
} esp_tls_cfg_t;

static uint32_t generation;
static int64_t now;
static int spawn;
static int retiring_peer = -1;
static unsigned scenario, wipes, captures, moves, consumes, cue_draws;
static int64_t esp_timer_get_time(void) { return now; }
static void service_controls(void);
static void vTaskDelay(unsigned ticks) { now += (int64_t)ticks * 1000; service_controls(); }
static void mbedtls_platform_zeroize(void *data, size_t n)
{
    if (n == sizeof(rc2_media_t)) ++wipes;
    memset(data, 0, n);
}
static int xTaskCreate(void (*task)(void *), const char *name, int stack,
                       void *arg, int priority, void *handle)
{
    assert(task && name && stack && !arg && priority && !handle);
    return spawn;
}
static esp_tls_t *esp_tls_init(void) { assert(0); return NULL; }
static int esp_tls_conn_new_sync(const char *host, int len, int port,
                                const esp_tls_cfg_t *cfg, esp_tls_t *conn)
{
    assert(host && len && port && cfg && conn);
    assert(0);  /* No live endpoint or OS networking in this executable. */
    return 0;
}
static void esp_tls_conn_destroy(esp_tls_t *conn) { assert(conn); }
static int esp_tls_get_conn_sockfd(esp_tls_t *conn, int *fd) { *fd = conn->fd; return ESP_OK; }
static ssize_t esp_tls_conn_write(esp_tls_t *conn, const char *src, size_t n)
{
    if (n > 2) n = 2;
    assert(conn->written + n <= sizeof conn->output);
    memcpy(conn->output + conn->written, src, n);
    conn->written += n;
    if (conn->mode == 6 && conn->written == RC2_PAIR_SIZE + 9 + 7 + 9 + 17 + 2) ++generation;
    return (ssize_t)n;
}
static ssize_t esp_tls_conn_read(esp_tls_t *conn, char *dst, size_t n)
{
    if (conn->mode >= 4) {
        const size_t pair = RC2_PAIR_SIZE;
        const size_t data = sizeof "RC2 DATA 38400 4\n" - 1 + RC2_VIDEO_BYTES + 4;
        const char *const commands[] = {"RC2 PAIRED\n", "RC2 START\n", "RC2 MEDIA\n",
                                        "RC2 LEFT\n", "RC2 STOP\n", "RC2 IDLE\n", NULL};
        const size_t send_first[] = {pair, pair+9, pair+25, pair+34+data, pair+50+data,
                                     pair+66+data, pair+75+data};
        unsigned step = conn->step;
        if (conn->mode == 11 && step == 3) return 0; /* MEDIA queued but not consumed. */
        if (conn->written < send_first[step]) return ESP_TLS_ERR_SSL_WANT_READ;
        const char *line = commands[step];
        if (!line) return 0;
        if (conn->mode == 7 && step == 1) line = "RC2 START\r\n";
        assert(n == 1);
        *dst = line[conn->read++];
        if (!line[conn->read]) { ++conn->step; conn->read = 0; }
        return 1;
    }
    const char *replies = conn->mode == 3 ? "RC2 PAIRED\nRC2 START\n" :
                          "RC2 PAIRED\nRC2 IDLE\n";
    if (conn->mode == 2) return ESP_TLS_ERR_SSL_WANT_READ;
    if (conn->read == strlen(replies)) return conn->mode == 3 &&
        conn->written == RC2_PAIR_SIZE + sizeof "RC2 POLL\n" - 1 ? ESP_TLS_ERR_SSL_WANT_READ : 0;
    assert(n != 0);
    *dst = replies[conn->read++];  /* Fully fragmented. */
    if (conn->mode == 1 && conn->read == sizeof "RC2 PAIRED\n" - 1) ++generation;
    return 1;
}

#include "remote_channel.c"

static bool cue, touch_clear = true;
bool board_rc2_show(void)
{
    ++cue_draws;
    cue = true;
    if (scenario == 8) touch_clear = false; /* Press starts during panel transfer. */
    return true;
}
bool board_remote_shown(void) { return cue; }
void board_remote_hide(void) { cue = false; }
static bool released(void) { return touch_clear; }
static bool hardware(rc2_command_t command, rc2_media_t **out, rc2_guard_t guard, void *ctx)
{
    assert(!ctx && cue && guard());
    if (command == RC2_LEFT) { ++moves; return true; }
    assert(command == RC2_MEDIA);
    ++captures;
    rc2_media_t *m = malloc(sizeof *m);
    assert(m);
    *out = m;
    for (size_t i = 0; i < sizeof m->video; ++i) m->video[i] = i & 1 ? 0x34 : 0x12;
    m->audio_bytes = 4;
    memcpy(m->audio, "\x00\x80\xff\x7f", 4);
    if (scenario == 5) touch_clear = false;
    if (scenario == 10) m->audio_bytes = RC2_AUDIO_MAX + 2;
    return guard();
}
static void service_controls(void)
{
    if (retiring_peer >= 0 && now == 500000) {
        rc2_local_begin();
        char unexpected;
        assert(recv(retiring_peer, &unexpected, 1, MSG_DONTWAIT) == 0);
        rc2_local_end();
    }
    consumes += rc2_controls_poll(!touch_clear, released, hardware, NULL);
}

uint32_t wifi_link_authenticated_wifi(void) { return generation; }
uint32_t wifi_link_rc2_pair(char out[RC2_PAIR_SIZE]) { (void)out; assert(0); return 0; }

static void check_timeout(bool hard)
{
    const int64_t near_wrap = (int64_t)(UINT32_MAX - 1000u) * 1000;
    now = near_wrap;
    atomic_store(&pair_generation, generation);
    atomic_store(&pair_local_epoch, atomic_load(&local_epoch));
    request = RC2_START;
    atomic_store(&slot, READY);
    service_controls();
    assert(cue && success && atomic_load(&slot) == DONE);
    discard_request();
    const uint32_t expiry = hard ? RC2_MAX_MS : RC2_IDLE_MS;
    now = near_wrap + (int64_t)(expiry - 1) * 1000;
    if (hard) atomic_store(&renewed, clock_ms()); /* Recently renewed, but hard deadline wins. */
    service_controls();
    assert(cue && pair_live());
    now += 1000;
    service_controls();
    assert(!cue && !pair_live());
}

int main(void)
{
    uint8_t supplied[32] = {42};
    assert(!rc2_start(supplied));
    assert(memcmp(channel_key, (uint8_t[32]){0}, sizeof channel_key) == 0);
    spawn = pdPASS;
    assert(rc2_start(supplied));
    supplied[0] = 0;
    assert(channel_key[0] == 42);

    int pipefd[2];
    assert(pipe(pipefd) == 0);  /* Real fcntl, synthetic TLS only. */
    char offer[RC2_OFFER_SIZE], pair[RC2_PAIR_SIZE];
    rc2_offer(offer, (uint8_t[16]){42});
    rc2_pair(pair, offer);

    for (unsigned mode = 0; mode != 4; ++mode) {
        esp_tls_t conn = {.fd = pipefd[0], .mode = mode};
        generation = 7;
        now = 0;
        run_channel(&conn, generation, pair);
        service_controls();
        assert(memcmp(conn.output, pair, sizeof pair) == 0);
        if (mode == 0) {
            /* One valid fragmented exchange, then one poll encounters EOF. */
            const char polls[] = "RC2 POLL\nRC2 POLL\n";
            assert(conn.written == sizeof pair + sizeof polls - 1);
            assert(memcmp(conn.output + sizeof pair, polls, sizeof polls - 1) == 0);
        } else if (mode == 3) {
            const char trace[] = "RC2 POLL\nRC2 OK\nRC2 POLL\n";
            assert(conn.written == sizeof pair + sizeof trace - 1);
            assert(memcmp(conn.output + sizeof pair, trace, sizeof trace - 1) == 0);
            assert(!cue);
        } else {
            assert(conn.written == sizeof pair);
            assert(mode == 1 ? generation == 8 : now == 1000000);
        }
    }
    for (scenario = 4; scenario <= 11; ++scenario) {
        esp_tls_t conn = {.fd = pipefd[0], .mode = scenario};
        now = 0; generation = 7;
        moves = captures = wipes = consumes = cue_draws = 0;
        touch_clear = scenario != 9;
        run_channel(&conn, generation, pair);
        service_controls();
        assert(!cue && atomic_load(&slot) == FREE && !response);
        assert(captures == (scenario <= 6 || scenario == 10) && moves == (scenario == 4));
        assert(wipes == (scenario <= 6 || scenario == 10) && consumes == (scenario == 5 || scenario == 8));
        assert(cue_draws == (scenario <= 6 || scenario == 8 || scenario >= 10));
        const char prefix[] = "RC2 POLL\nRC2 OK\nRC2 POLL\n";
        const char header[] = "RC2 DATA 38400 4\n";
        const char *records = conn.output + sizeof pair;
        if (scenario == 4) {
            assert(!memcmp(records, prefix, sizeof prefix - 1));
            records += sizeof prefix - 1;
            assert(!memcmp(records, header, sizeof header - 1));
            records += sizeof header - 1;
            for (size_t i = 0; i < RC2_VIDEO_BYTES; ++i) assert(records[i] == (i & 1 ? 0x34 : 0x12));
            records += RC2_VIDEO_BYTES;
            const char tail[] = "\x00\x80\xff\x7fRC2 POLL\nRC2 OK\nRC2 POLL\nRC2 OK\nRC2 POLL\nRC2 POLL\n";
            assert(conn.output + conn.written == records + sizeof tail - 1);
            assert(!memcmp(records, tail, sizeof tail - 1));
        } else if (scenario == 5 || scenario == 6 || scenario >= 10) {
            assert(!memcmp(records, prefix, sizeof prefix - 1));
            assert(conn.written == sizeof pair + sizeof prefix - 1 + (scenario == 6 ? sizeof header + 1 : 0));
        } else assert(conn.written == sizeof pair + 9);
    }
    touch_clear = true;
    close(pipefd[0]);
    close(pipefd[1]);
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, pipefd) == 0);
    retiring_peer = pipefd[1];
    esp_tls_t retiring = {.fd = pipefd[0]};
    now = 0;
    run_channel(&retiring, generation, pair);
    assert(retiring.written == sizeof pair + sizeof "RC2 POLL\n" - 1);
    close(pipefd[0]);
    close(pipefd[1]);
    retiring_peer = -1;
    check_timeout(false);
    check_timeout(true);
    return 0;
}