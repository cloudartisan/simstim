#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <stddef.h>

#define RC2_OFFER_PREFIX "RC2 OFFER "
#define RC2_PAIR_PREFIX "RC2 PAIR "
#define RC2_OFFER_SIZE (sizeof(RC2_OFFER_PREFIX) + 32)
#define RC2_PAIR_SIZE (sizeof(RC2_PAIR_PREFIX) + 32)

bool rc2_start(const uint8_t key[32]);
uint32_t wifi_link_rc2_pair(char out[RC2_PAIR_SIZE]);

#define RC2_VIDEO_BYTES (160u * 120u * 2u)
#define RC2_AUDIO_MAX 25600u /* 800 ms of mono PCM, whole 20 ms DMA blocks */
typedef enum {
    RC2_INVALID, RC2_IDLE, RC2_START, RC2_MEDIA, RC2_LEFT, RC2_RIGHT,
    RC2_UP, RC2_DOWN, RC2_HOME, RC2_STOP,
} rc2_command_t;
typedef struct {
    size_t audio_bytes;
    uint8_t video[RC2_VIDEO_BYTES];
    uint8_t audio[RC2_AUDIO_MAX];
} rc2_media_t;
typedef bool (*rc2_guard_t)(void); /* true only while work remains authorized */
typedef bool (*rc2_execute_t)(rc2_command_t, rc2_media_t **, rc2_guard_t, void *);

/* Controls task only. The execute callback transfers ownership of any allocated
 * media object to RC2 even on failure; RC2 always wipes and frees it. */
bool rc2_controls_poll(bool local_override, rc2_guard_t touch_clear,
                       rc2_execute_t execute, void *context);
bool rc2_controls_observe(bool local_override);
bool rc2_controls_live(void);
void rc2_controls_set_cleanup(bool (*cleanup)(void));
void rc2_controls_fail(void);
void rc2_local_begin(void);
void rc2_local_end(void);
bool board_rc2_show(void);
/* Separate from consent: keep a local indication until RX is confirmed off. */
void board_rc2_mic_pending(bool pending);

/* Fixed-size wire records: no terminating NUL. */
static inline void rc2_offer(char out[RC2_OFFER_SIZE], const uint8_t nonce[16])
{
    static const char hex[] = "0123456789abcdef";
    const unsigned prefix = sizeof(RC2_OFFER_PREFIX) - 1;
    memcpy(out, RC2_OFFER_PREFIX, prefix);
    for (unsigned i = 0; i < 16; ++i) {
        out[prefix + 2 * i] = hex[nonce[i] >> 4];
        out[prefix + 2 * i + 1] = hex[nonce[i] & 15];
    }
    out[RC2_OFFER_SIZE - 1] = '\n';
}

static inline void rc2_pair(char out[RC2_PAIR_SIZE], const char offer[RC2_OFFER_SIZE])
{
    memcpy(out, RC2_PAIR_PREFIX, sizeof(RC2_PAIR_PREFIX) - 1);
    memcpy(out + sizeof(RC2_PAIR_PREFIX) - 1, offer + sizeof(RC2_OFFER_PREFIX) - 1, 33);
}