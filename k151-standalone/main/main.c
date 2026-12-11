#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>

#include "esp_app_desc.h"
#include "esp_timer.h"
#include "wifi_link.h"
#include "wire_io.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

/* Implemented by the parallel K151 board worker in board.c. */
bool board_init(void);
void board_tick(uint32_t uptime_s);

void app_main(void)
{
    wire_io_init();
    wifi_link_start();
    const bool ready = board_init();
    /* The IDF panic-format string may be abbreviated. Encode the complete
       descriptor digest: the observer matches the linked ELF byte for byte. */
    static const char hex[] = "0123456789abcdef";
    const esp_app_desc_t *desc = esp_app_get_description();
    char elf_sha256[65];
    for (unsigned i = 0; i < 32; ++i) {
        elf_sha256[2*i] = hex[desc->app_elf_sha256[i] >> 4];
        elf_sha256[2*i+1] = hex[desc->app_elf_sha256[i] & 15u];
    }
    elf_sha256[64] = '\0';
    const int64_t period_us = 1000000;
    const int64_t tick_us = 1000000 / configTICK_RATE_HZ;
    int64_t due_us = esp_timer_get_time() + period_us;

    for (;;) {
        int64_t started_us;
        while ((started_us = esp_timer_get_time()) < due_us) {
            vTaskDelay((TickType_t)((due_us - started_us + tick_us - 1) / tick_us));
        }

        if (ready) {
            board_tick((uint32_t)(started_us / period_us));
        }

        /* The IDF app descriptor carries the real linked ELF SHA-256. */
        wire_broadcast_printf("SIMSTIM_STANDALONE sha256=%s uptime_s=%u board_ready=%u\n",
               elf_sha256, (unsigned)(esp_timer_get_time() / period_us), ready ? 1U : 0U);

        /* Stay on the original phase, but never replay missed slots. After a
           late wake leave at least two LTR conversion periods (2 x 100 ms). */
        const int64_t now_us = esp_timer_get_time();
        const int64_t earliest_us = started_us + 200000;
        const int64_t resume_us = now_us > earliest_us ? now_us : earliest_us;
        due_us += ((resume_us - due_us + period_us - 1) / period_us) * period_us;
    }
}
