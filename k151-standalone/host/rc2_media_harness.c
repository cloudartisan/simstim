/* The exact speaker-owned acquisition routine with synthetic driver boundaries. */
#include <assert.h>
#include <stdlib.h>
#include "room_voice.h"
#include "remote_channel.h"

#define SIMSTIM_CONSOLE_PORT 18768
#define MALLOC_CAP_SPIRAM 1
#define MALLOC_CAP_8BIT 2
#define ESP_OK 0
typedef void *i2c_master_bus_handle_t;
static void *touch;
static bool pressed, revoke_after_camera, revoke_in_read;
static unsigned video_reads, mic_reads, acquires, closes, restores;
static int i2c_master_transmit_receive(void *dev, const uint8_t *reg, size_t tx,
                                      uint8_t *out, size_t rx, int timeout)
{
    assert(dev == touch && *reg == 2 && tx == 1 && rx == 1 && timeout == 25);
    *out = pressed ? 1 : 0;
    return ESP_OK;
}
static void *heap_caps_malloc(size_t n, int flags)
{
    assert(n == sizeof(rc2_media_t) && flags == (MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
    return malloc(n);
}
static void mbedtls_platform_zeroize(void *p, size_t n) { memset(p, 0, n); }
#include "rc2_hardware.inc"

bool camera_rc2_frame(i2c_master_bus_handle_t bus, uint8_t *video, rc2_guard_t guard)
{
    assert(!bus && guard());
    ++video_reads;
    memset(video, 0x6d, RC2_VIDEO_BYTES);
    pressed = revoke_after_camera;
    return true; /* Retest consent after a driver has returned. */
}
bool motor_rc2(i2c_master_bus_handle_t bus, rc2_command_t cmd, rc2_guard_t guard)
{ (void)bus; (void)cmd; (void)guard; abort(); }

bool room_mic_acquire(void) { assert(!pressed); ++acquires; return true; }
bool room_mic_release(void) { assert(closes == acquires); ++restores; return true; }
bool mic_open_guarded(bool (*allowed)(void)) { return allowed(); }
bool mic_close(void) { ++closes; return true; }
bool mic_frame(int16_t out[SAMPLES])
{
    assert(!pressed);
    ++mic_reads;
    for (size_t i = 0; i < SAMPLES; ++i) out[i] = i % 2 ? -0x1234 : 0x2345;
    pressed = revoke_in_read;
    return true;
}

int main(void)
{
    rc2_media_t *media = NULL;
    assert(rc2_execute(RC2_MEDIA, &media, rc2_touch_clear, NULL));
    assert(video_reads == 1 && acquires == 1 && mic_reads == 12 && closes == 1 && restores == 1);
    assert(media && media->audio_bytes == 7680);
    for (size_t i = 0; i < RC2_VIDEO_BYTES; ++i) assert(media->video[i] == 0x6d);
    for (size_t i = 0; i < media->audio_bytes; i += 4)
        assert(!memcmp(media->audio + i, "\x45\x23\xcc\xed", 4));
    free(media); media = NULL;

    revoke_after_camera = true;
    assert(!rc2_execute(RC2_MEDIA, &media, rc2_touch_clear, NULL));
    assert(video_reads == 2 && acquires == 1 && media && media->audio_bytes == 0);
    free(media); media = NULL;

    pressed = revoke_after_camera = false;
    revoke_in_read = true;
    assert(!rc2_execute(RC2_MEDIA, &media, rc2_touch_clear, NULL));
    assert(video_reads == 3 && acquires == 2 && mic_reads == 13 && closes == 2 && restores == 2);
    assert(media && media->audio_bytes == 0);
    free(media);
}
