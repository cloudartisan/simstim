#include "remote_channel.h"
#include "simstim_public_config.h"
#include "wifi_link.h"
#include "esp_timer.h"
#include "esp_tls.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mbedtls/platform_util.h"
#include "mbedtls/ssl.h"
#include <fcntl.h>

#if !defined(CONFIG_ESP_TLS_PSK_VERIFICATION)
#error "RC2 requires ESP TLS PSK support"
#endif

/* Written by the primary network task before creating the secondary task,
 * then immutable for its lifetime. Do not re-read NVS or use another key. */
static uint8_t channel_key[32];

static bool live(uint32_t generation)
{
    return wifi_link_authenticated_wifi() == generation;
}

static bool exchange_bytes(esp_tls_t *conn, uint32_t generation, const char *data,
                           size_t size, bool send)
{
    const int64_t until = esp_timer_get_time() + 1000000;
    while (size && live(generation) && esp_timer_get_time() < until) {
        char buf[16];
        ssize_t n = send ? esp_tls_conn_write(conn, data, size) :
                    esp_tls_conn_read(conn, buf, size < sizeof buf ? size : sizeof buf);
        if (n > 0) {
            if (!send && memcmp(buf, data, n) != 0) return false;
            data += n;
            size -= n;
        } else if (n == ESP_TLS_ERR_SSL_WANT_READ || n == ESP_TLS_ERR_SSL_WANT_WRITE)
            vTaskDelay(1);
        else return false;
    }
    return size == 0 && live(generation) && esp_timer_get_time() < until;
}

static void run_channel(esp_tls_t *conn, uint32_t generation, const char pair[RC2_PAIR_SIZE])
{
    int fd = -1;
    if (esp_tls_get_conn_sockfd(conn, &fd) != ESP_OK || fd < 0) return;
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) != 0) return;
    if (!exchange_bytes(conn, generation, pair, RC2_PAIR_SIZE, true) ||
        !exchange_bytes(conn, generation, "RC2 PAIRED\n", sizeof "RC2 PAIRED\n" - 1, false)) return;
    while (exchange_bytes(conn, generation, "RC2 POLL\n", sizeof "RC2 POLL\n" - 1, true) &&
           exchange_bytes(conn, generation, "RC2 IDLE\n", sizeof "RC2 IDLE\n" - 1, false)) {
        vTaskDelay(pdMS_TO_TICKS(500));
    }
}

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
        uint32_t generation = wifi_link_rc2_pair(pair);
        if (generation && live(generation)) {
            esp_tls_t *conn = esp_tls_init();
            if (conn && esp_tls_conn_new_sync(SIMSTIM_LINK_HOST, sizeof SIMSTIM_LINK_HOST - 1,
                                             SIMSTIM_CONSOLE_PORT, &config, conn) == 1) {
                run_channel(conn, generation, pair);
            }
            if (conn) esp_tls_conn_destroy(conn);
            mbedtls_platform_zeroize(pair, sizeof pair);
        }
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