/* Compile the real worker. Substitute only ESP TLS, time and scheduler I/O. */
#include <assert.h>
#include <fcntl.h>
#include <stdint.h>
#include <string.h>
#include <sys/types.h>
#include <unistd.h>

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
    char output[80];
    unsigned mode;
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
static int64_t esp_timer_get_time(void) { return now; }
static void vTaskDelay(unsigned ticks) { now += (int64_t)ticks * 1000; }
static void mbedtls_platform_zeroize(void *data, size_t n) { memset(data, 0, n); }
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
    return (ssize_t)n;
}
static ssize_t esp_tls_conn_read(esp_tls_t *conn, char *dst, size_t n)
{
    static const char replies[] = "RC2 PAIRED\nRC2 IDLE\n";
    if (conn->mode == 2) return ESP_TLS_ERR_SSL_WANT_READ;
    if (conn->read == sizeof replies - 1) return 0;
    assert(n != 0);
    *dst = replies[conn->read++];  /* Fully fragmented. */
    if (conn->mode == 1 && conn->read == sizeof "RC2 PAIRED\n" - 1) ++generation;
    return 1;
}

#include "remote_channel.c"

uint32_t wifi_link_authenticated_wifi(void) { return generation; }
uint32_t wifi_link_rc2_pair(char out[RC2_PAIR_SIZE]) { (void)out; assert(0); return 0; }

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

    for (unsigned mode = 0; mode != 3; ++mode) {
        esp_tls_t conn = {.fd = pipefd[0], .mode = mode};
        generation = 7;
        now = 0;
        run_channel(&conn, generation, pair);
        assert(memcmp(conn.output, pair, sizeof pair) == 0);
        if (mode == 0) {
            /* One valid fragmented exchange, then one poll encounters EOF. */
            const char polls[] = "RC2 POLL\nRC2 POLL\n";
            assert(conn.written == sizeof pair + sizeof polls - 1);
            assert(memcmp(conn.output + sizeof pair, polls, sizeof polls - 1) == 0);
        } else {
            assert(conn.written == sizeof pair);
            assert(mode == 1 ? generation == 8 : now == 1000000);
        }
    }
    close(pipefd[0]);
    close(pipefd[1]);
    return 0;
}