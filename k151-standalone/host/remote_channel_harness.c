#include <stdio.h>
#include "remote_channel.h"

int main(void)
{
    static const uint8_t nonce[16] = {0x12, 0x34, 0x56, 0x78, 0x90, 0xab, 0xcd, 0xef,
                                      0x12, 0x34, 0x56, 0x78, 0x90, 0xab, 0xcd, 0xef};
    char offer[RC2_OFFER_SIZE], pair[RC2_PAIR_SIZE];
    rc2_offer(offer, nonce);
    rc2_pair(pair, offer);
    return fwrite(offer, 1, sizeof offer, stdout) != sizeof offer ||
           fwrite(pair, 1, sizeof pair, stdout) != sizeof pair;
}