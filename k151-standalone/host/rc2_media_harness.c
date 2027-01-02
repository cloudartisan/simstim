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
static bool mic_pending, fail_close;
static unsigned video_reads, mic_reads, acquires, closes, restores, available;
typedef unsigned TickType_t;
static TickType_t tick;
#define pdMS_TO_TICKS(x) (x)
static TickType_t xTaskGetTickCount(void) { return tick; }
static void vTaskDelay(TickType_t ticks) { tick += ticks; }
bool rc2_controls_live(void) { return true; }
void board_rc2_mic_pending(bool pending) { mic_pending = pending; }
static int i2c_master_transmit_receive(void *dev, const uint8_t *reg, size_t tx,
                                      uint8_t *out, size_t rx, int timeout)
{
    assert(dev == touch && *reg == 2 && tx == 1 && rx == 1 && timeout == 25);
    *out = pressed ? 1 : 0;
    return ESP_OK;
}
static void *heap_caps_malloc(size_t n, int flags)
{
    assert((n == sizeof(rc2_media_t) || n == RC2_AUDIO_MAX) && flags == (MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
    return malloc(n);
}
static void mbedtls_platform_zeroize(void *p, size_t n) { memset(p, 0, n); }
#include "rc2_hardware.inc"

bool camera_rc2_frame(i2c_master_bus_handle_t bus, uint8_t *video, rc2_guard_t guard)
{
    assert(!bus);
    if (!guard()) return false;
    ++video_reads;
    memset(video, 0x6d, RC2_VIDEO_BYTES);
    available += 3;
    pressed = revoke_after_camera;
    return true; /* Retest consent after a driver has returned. */
}
bool motor_rc2(i2c_master_bus_handle_t bus, rc2_command_t cmd, rc2_guard_t guard)
{ (void)bus; (void)cmd; (void)guard; abort(); }

bool room_mic_acquire(void) { assert(!pressed); ++acquires; return true; }
bool room_mic_release(void) { assert(closes == acquires); ++restores; return true; }
bool mic_open_console(bool (*allowed)(void)) { assert(mic_pending); return allowed(); }
bool mic_close(void) { assert(mic_pending && !rc2_pcm && !rc2_pcm_used); ++closes; return !fail_close; }
int mic_read_console(int16_t out[SAMPLES])
{
    assert(!pressed);
    if (!available) return 0;
    --available;
    ++mic_reads;
    for (size_t i = 0; i < SAMPLES; ++i) out[i] = i % 2 ? -0x1234 : 0x2345 + (int)mic_reads;
    pressed = revoke_in_read;
    return 1;
}

static void check_pcm(const rc2_media_t *media, unsigned first, unsigned blocks)
{
    assert(media && media->audio_bytes == blocks * 2 * SAMPLES);
    for (unsigned block = 0; block < blocks; ++block)
        for (unsigned i = 0; i < SAMPLES * 2; i += 4) {
            const uint8_t *p = media->audio + block * SAMPLES * 2 + i;
            assert(p[0] == 0x45 + first + block && p[1] == 0x23 && p[2] == 0xcc && p[3] == 0xed);
        }
}

int main(void)
{
    rc2_media_t *media = NULL;
    assert(rc2_between_frames());
    assert(rc2_execute(RC2_MEDIA, &media, rc2_touch_clear, NULL));
    assert(video_reads == 1 && acquires == 1 && mic_reads == 3);
    for (size_t i = 0; i < RC2_VIDEO_BYTES; ++i) assert(media->video[i] == 0x6d);
    check_pcm(media, 1, 3);
    free(media); media = NULL;
    available = 2;
    assert(rc2_audio_drain(rc2_between_frames)); /* PCM between camera requests. */
    assert(rc2_execute(RC2_MEDIA, &media, rc2_touch_clear, NULL));
    assert(acquires == 1 && closes == 0 && restores == 0 && "mic reopened between consecutive frames");
    check_pcm(media, 4, 5);
    free(media); media = NULL;

    revoke_after_camera = true;
    assert(!rc2_execute(RC2_MEDIA, &media, rc2_touch_clear, NULL));
    assert(video_reads == 3 && acquires == 1 && media && media->audio_bytes == 0);
    free(media); media = NULL;
    assert(rc2_audio_cleanup());
    assert(!mic_pending && !rc2_pcm && closes == 1 && restores == 1);

    pressed = revoke_after_camera = false;
    revoke_in_read = true;
    assert(!rc2_execute(RC2_MEDIA, &media, rc2_touch_clear, NULL));
    assert(rc2_audio_cleanup());
    assert(video_reads == 3 && acquires == 2 && mic_reads == 9 && closes == 2 && restores == 2);
    assert(media && media->audio_bytes == 0);
    free(media);
    pressed = revoke_in_read = false;
    available = RC2_AUDIO_MAX / (SAMPLES * 2) + 1;
    media = NULL;
    assert(!rc2_execute(RC2_MEDIA, &media, rc2_touch_clear, NULL));
    assert(media && !media->audio_bytes);
    free(media);
    fail_close = true;
    assert(!rc2_audio_cleanup());
    assert(!rc2_audio_cleanup()); /* No later cleanup can clear the unknown RX state. */
    assert(mic_pending && !rc2_pcm && !rc2_pcm_used && closes == 3 && restores == 2);
}
