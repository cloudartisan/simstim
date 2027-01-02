#pragma once
#include "remote_channel.h"

/* Camera's negotiated Y0 U Y1 V (YUYV) at 320x240, packed 640B rows.
 * Nearest-neighbour decimation selects the even row and Y0 of each pair.
 * The legacy LOOK RGB565 format is LE; RC2 deliberately writes MSB first. */
static inline unsigned rc2_clamp8(int x) { return x < 0 ? 0u : x > 255 ? 255u : (unsigned)x; }
static inline bool rc2_camera_rgb565(uint8_t *out, const uint8_t *yuyv, rc2_guard_t guard)
{
    for (unsigned row = 0; row < 120; ++row) {
        if (row % 8 == 0 && !guard()) return false;
        const uint8_t *p = yuyv + row * 1280;
        for (unsigned col = 0; col < 160; ++col, p += 4) {
            int y = p[0], u = (int)p[1] - 128, v = (int)p[3] - 128;
            unsigned r = rc2_clamp8(y + ((359 * v) >> 8));
            unsigned g = rc2_clamp8(y - ((88 * u + 183 * v) >> 8));
            unsigned b = rc2_clamp8(y + ((454 * u) >> 8));
            uint16_t rgb = (uint16_t)(((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3));
            *out++ = (uint8_t)(rgb >> 8);
            *out++ = (uint8_t)rgb;
        }
    }
    return guard();
}
