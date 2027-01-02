#include "room_voice.h"
#include "driver/i2s_tdm.h"
#include "driver/i2c_master.h"
#include "esp_codec_dev_defaults.h"
#include "esp_attr.h"
#include "es7210_adc.h"
#include "mbedtls/platform_util.h"
#include <string.h>
#include <stdatomic.h>
// RX only. No amplifier, reference channel, codec service, timer or task.
extern i2c_master_bus_handle_t board_bus(void);
static i2s_chan_handle_t rx;
static const audio_codec_ctrl_if_t *ctrl;
static const audio_codec_if_t *adc;
static bool enabled, poisoned;
static DRAM_ATTR atomic_bool dropped;
static int16_t slots[SAMPLES*2];

bool mic_close(void) {
    if(enabled && i2s_channel_disable(rx)!=ESP_OK) poisoned=true;
    enabled=false;
    if(rx && i2s_del_channel(rx)!=ESP_OK) poisoned=true;
    rx=NULL;
    if(adc) { if(adc->close(adc)!=0) poisoned=true; audio_codec_delete_codec_if(adc); adc=NULL; }
    if(ctrl) { audio_codec_delete_ctrl_if(ctrl); ctrl=NULL; }
    mbedtls_platform_zeroize(slots,sizeof(slots));
    return !poisoned;
}
static bool IRAM_ATTR dma_overflow(i2s_chan_handle_t chan, i2s_event_data_t *event, void *context) {
    (void)chan; (void)event; (void)context;
    atomic_store_explicit(&dropped, true, memory_order_relaxed);
    return false;
}

static bool open_mic(bool (*allowed)(void), bool console) {
    if(poisoned || rx || ctrl || adc || !allowed || !allowed()) return false;
    i2s_chan_config_t ch=I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0,I2S_ROLE_MASTER);
    ch.dma_desc_num=console ? 12 : 3;
    ch.dma_frame_num=console ? SAMPLES : 160;
    const i2s_tdm_config_t cfg={
        .clk_cfg=I2S_TDM_CLK_DEFAULT_CONFIG(16000),
        .slot_cfg=I2S_TDM_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,I2S_SLOT_MODE_STEREO,I2S_TDM_SLOT0|I2S_TDM_SLOT1),
        .gpio_cfg={.mclk=0,.bclk=34,.ws=33,.dout=I2S_GPIO_UNUSED,.din=14},
    };
    if(i2s_new_channel(&ch,NULL,&rx)!=ESP_OK || i2s_channel_init_tdm_mode(rx,&cfg)!=ESP_OK || !allowed()) goto fail;
    if (console) {
        const i2s_event_callbacks_t cb = {.on_recv_q_ovf = dma_overflow};
        atomic_store_explicit(&dropped, false, memory_order_relaxed);
        if (i2s_channel_register_event_callback(rx, &cb, NULL) != ESP_OK) goto fail;
    }
    audio_codec_i2c_cfg_t bus={.port=1,.addr=ES7210_CODEC_DEFAULT_ADDR,.bus_handle=board_bus()};
    ctrl=audio_codec_new_i2c_ctrl(&bus); if(!ctrl || !allowed()) goto fail;
    es7210_codec_cfg_t ac={.ctrl_if=ctrl,.mic_selected=ES7210_SEL_MIC1};
    adc=es7210_codec_new(&ac); if(!adc) { poisoned=true; goto fail; }
    esp_codec_dev_sample_info_t fs={.sample_rate=16000,.bits_per_sample=16,.channel=2,.channel_mask=1};
    if(!allowed() || adc->set_fs(adc,&fs) || !allowed() || adc->set_mic_gain(adc,24) ||
       !allowed() || adc->enable(adc,true)) goto fail;
    if(!allowed() || i2s_channel_enable(rx)!=ESP_OK) goto fail;
    enabled=true; return true;
fail: mic_close(); return false;
}
bool mic_open_guarded(bool (*allowed)(void)) { return open_mic(allowed, false); }
bool mic_open_console(bool (*allowed)(void)) { return open_mic(allowed, true); }
static bool room_listening(void) { return board_room_active(PHASE_LISTEN); }
bool mic_open(void) { return mic_open_guarded(room_listening); }
bool mic_frame(int16_t out[SAMPLES]) {
    size_t n=0;
    bool ok=enabled && i2s_channel_read(rx,slots,sizeof(slots),&n,45)==ESP_OK && n==sizeof(slots);
    if(ok) for(unsigned i=0;i<SAMPLES;i++) out[i]=slots[2*i];
    mbedtls_platform_zeroize(slots,sizeof(slots)); return ok;
}

int mic_read_console(int16_t out[SAMPLES]) {
    if (!enabled || atomic_load_explicit(&dropped, memory_order_relaxed)) return -1;
    size_t n = 0;
    esp_err_t status = i2s_channel_read(rx, slots, sizeof slots, &n, 0);
    int result = -1;
    if (!atomic_load_explicit(&dropped, memory_order_relaxed)) {
        if (status == ESP_ERR_TIMEOUT && !n) result = 0;
        else if (status == ESP_OK && n == sizeof slots) {
            for (unsigned i = 0; i < SAMPLES; ++i) out[i] = slots[2*i];
            result = 1;
        }
    }
    mbedtls_platform_zeroize(slots, sizeof slots);
    return result;
}
