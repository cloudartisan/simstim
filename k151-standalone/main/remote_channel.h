#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <string.h>

#define RC2_OFFER_PREFIX "RC2 OFFER "
#define RC2_PAIR_PREFIX "RC2 PAIR "
#define RC2_OFFER_SIZE (sizeof(RC2_OFFER_PREFIX) + 32)
#define RC2_PAIR_SIZE (sizeof(RC2_PAIR_PREFIX) + 32)

bool rc2_start(const uint8_t key[32]);
uint32_t wifi_link_rc2_pair(char out[RC2_PAIR_SIZE]);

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