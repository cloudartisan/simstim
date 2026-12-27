#include <assert.h>
#include "remote_media.h"

static unsigned checks, stop_at;
static bool permit(void) { return ++checks != stop_at; }

int main(void)
{
    static uint8_t yuyv[320 * 240 * 2], rgb[RC2_VIDEO_BYTES];
    for (unsigned y = 0; y < 240; ++y) {
        for (unsigned i = y * 640; i < (y + 1) * 640; i += 4) {
            yuyv[i] = y % 2 ? 255 : 76;
            yuyv[i + 1] = y % 2 ? 128 : 84;
            yuyv[i + 2] = 255;
            yuyv[i + 3] = y % 2 ? 128 : 255;
        }
    }
    memset(yuyv + sizeof yuyv - 1280 + 636, 128, 4);
    assert(rc2_camera_rgb565(rgb, yuyv, permit));
    for (unsigned i = 0; i < sizeof rgb - 2; i += 2) {
        assert(rgb[i] == 0xf8 && rgb[i + 1] == 0);
    }
    assert(rgb[sizeof rgb - 2] == 0x84 && rgb[sizeof rgb - 1] == 0x10);
    memset(rgb, 0xaa, sizeof rgb);
    checks = 0; stop_at = 2;
    assert(!rc2_camera_rgb565(rgb, yuyv, permit));
    assert(rgb[0] == 0xf8 && rgb[sizeof rgb - 1] == 0xaa);
}
