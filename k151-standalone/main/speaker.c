/* Fixed, offline, output-only speech. Board routing/registers from M5Unified _speaker_enabled_cb_cores3. */
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include "wire_io.h"
#include "room_voice.h"
#include "remote_lease.h"
#include "remote_channel.h"
#include "simstim_public_config.h"
#include "mbedtls/platform_util.h"
#include "wifi_link.h"
#include "ble_channel.h"
#include <unistd.h>
#include <fcntl.h>
#include <stdlib.h>
#include "esp_heap_caps.h"
#include "esp_rom_crc.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "hal/usb_serial_jtag_ll.h"
#include "driver/i2s_std.h"
#include "driver/i2c_master.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
extern const uint8_t clip[] asm("_binary_online_pcm_start"), endclip[] asm("_binary_online_pcm_end");
static i2c_master_dev_handle_t amp,touch,io;
static i2s_chan_handle_t tx;
static uint32_t remote_clock_ms(void) { return (uint32_t)(esp_timer_get_time()/1000); }
extern bool board_touch_activity(void);
static bool aw16(uint8_t r,uint16_t v){uint8_t b[]={r,v>>8,v};return i2c_master_transmit(amp,b,3,100)==ESP_OK;}
static bool rd(i2c_master_dev_handle_t h,uint8_t r,uint8_t*b,size_t n){return i2c_master_transmit_receive(h,&r,1,b,n,100)==ESP_OK;}
static bool reset_release(bool release){uint8_t b[]={0x02,0};if(!rd(io,2,b+1,1))return false;b[1]=(b[1]&~4)|(release?4:0);return i2c_master_transmit(io,b,2,100)==ESP_OK;}
static bool attach(i2c_master_bus_handle_t bus,int addr,i2c_master_dev_handle_t*out){i2c_device_config_t c={.device_address=addr,.scl_speed_hz=100000,.dev_addr_length=I2C_ADDR_BIT_LEN_7};return i2c_master_bus_add_device(bus,&c,out)==ESP_OK;}
bool room_touch(void){uint8_t n=0;return !rd(touch,2,&n,1)||n!=0;}
static bool play_stream(const uint8_t *pcm,size_t bytes,unsigned agent){
 size_t sent=0; bool clocks=false,ok=false;uint8_t st[2]={0},v[2]={0};
 bool room=agent!=2;
 enum room_phase phase=agent==3?PHASE_WORK:PHASE_SPEAK;
 if(room && (room_touch() || (agent<2 ? !board_room_frame(agent,PHASE_WORK,phase,0) : !board_room_active(phase))))return false;
 if(!tx || !reset_release(true)){goto done;}
 vTaskDelay(pdMS_TO_TICKS(50));
 if(i2s_channel_enable(tx)!=ESP_OK){goto done;}
 clocks=true;
 if(!aw16(0x05,0x0018)||!aw16(0x61,0x0673)||!aw16(0x06,0x14c3)||!aw16(0x0c,0x1864)||!aw16(0x04,0x4040)||!aw16(0x05,0x0008))goto done;
 if(!rd(amp,0x04,v,2)||((v[0]<<8)|v[1])!=0x4040||!rd(amp,0x05,v,2)||(v[1]&0x10))goto done;
 for(size_t i=0;i<bytes/2;){if(room && (room_touch() || !board_room_active(phase)))goto done;
 if(agent<2 && i && i%3072==0 && !board_room_frame(agent,phase,phase,i/3072))goto done;
 int16_t out[256];size_t n=0,w=0;while(n<128 && i<bytes/2){int16_t a=(int16_t)(pcm[2*i]|pcm[2*i+1]<<8);out[2*n]=out[2*n+1]=a/2;n++;i++;}if(i2s_channel_write(tx,out,n*4,&w,300)!=ESP_OK||w!=n*4)goto done;sent+=w;}
 if(room) {
    for(unsigned i=0;i<6;++i){if(room_touch() || !board_room_active(phase))goto done;vTaskDelay(pdMS_TO_TICKS(20));}
 } else vTaskDelay(pdMS_TO_TICKS(120));
 ok=rd(amp,1,st,2);
 done:;bool mute=aw16(0x05,0x0018);bool off=aw16(0x04,0x4003);bool held=reset_release(false);if(clocks)i2s_channel_disable(tx);
 bool played=ok&&mute&&off&&held;if(agent==2){wire_printf("SIMSTIM_SPEAKER result=%s stereo_bytes=%u status=%02x%02x reset_off=%d\n",played?"played":"failed",(unsigned)sent,st[0],st[1],held);fflush(stdout);}return played&&(!room||(!room_touch()&&board_room_active(phase)));
}
static bool play_pcm(const uint8_t *pcm,size_t bytes){return play_stream(pcm,bytes,2);}
bool room_play(const uint8_t *pcm,size_t bytes,unsigned agent){return play_stream(pcm,bytes,agent);}
extern bool board_look_cue(bool camera), look_camera_capture(i2c_master_bus_handle_t), motor_look(i2c_master_bus_handle_t,const char*), motor_calibration_ready(void);
extern void board_look_end(void);
extern bool camera_survey_begin(i2c_master_bus_handle_t bus),camera_survey_finish(void);
extern void camera_survey_glance(unsigned index,void *ctx);
extern bool motor_survey(i2c_master_bus_handle_t bus,void (*glance)(unsigned,void*),void*);
extern const uint8_t quiet_clip[] asm("_binary_no_update_pcm_start"), quiet_end[] asm("_binary_no_update_pcm_end");
static uint8_t *update_pcm; static size_t update_bytes; static uint32_t update_crc; static TickType_t update_time; static wire_owner_t update_owner; static uint32_t update_session;
static void clear_update(void){free(update_pcm);update_pcm=NULL;update_bytes=0;update_crc=0;}
static void expire_update(void){if(update_pcm && xTaskGetTickCount()-update_time>=pdMS_TO_TICKS(1800000))clear_update();}
static uint32_t tap_boot_nonce; static uint32_t tap_counter; static bool tap_nonce_ready;
#define TAP_WAIT_MS 15000
static bool usb_read_exact(uint8_t *dst,size_t len,TickType_t deadline){TickType_t now=xTaskGetTickCount();if((int32_t)(deadline-now)<=0)return false;uint32_t ms=(uint32_t)(deadline-now)*portTICK_PERIOD_MS;return wire_read_exact(dst,len,ms);}
static bool usb_read_line(char *line,size_t cap,TickType_t deadline){TickType_t now=xTaskGetTickCount();if((int32_t)(deadline-now)<=0)return false;uint32_t ms=(uint32_t)(deadline-now)*portTICK_PERIOD_MS;return wire_read_line(line,cap,ms);}
extern const uint8_t fail_clip[] asm("_binary_check_failed_pcm_start"), fail_end[] asm("_binary_check_failed_pcm_end");
static void tap_done(const char *id,const char *result){if(!strcmp(result,"failed"))play_pcm(fail_clip,(size_t)(fail_end-fail_clip));wire_printf("TAP_DONE %s %s\n",id,result);fflush(stdout);}
/* One synchronous request bounds pending work and makes late replies harmless:
   after timeout the next request has a different boot-seeded sequence ID. */
static void tap_refresh(void){expire_update();if(update_pcm){if(update_owner==wire_owner() && update_session==wire_session())play_pcm(update_pcm,update_bytes);clear_update();return;}
 if(!tap_nonce_ready){tap_boot_nonce=esp_random();tap_counter=0;tap_nonce_ready=true;}uint32_t serial=++tap_counter;uint32_t request_id=tap_boot_nonce+serial;char id[9],expected[40],line[64];snprintf(id,sizeof(id),"%08lx",(unsigned long)request_id);
 wire_printf("TAP_FETCH %s\n",id);fflush(stdout);TickType_t deadline=xTaskGetTickCount()+pdMS_TO_TICKS(TAP_WAIT_MS);
 if(!usb_read_line(line,sizeof(line),deadline)){tap_done(id,"failed");return;}
 snprintf(expected,sizeof(expected),"TAP_NONE %s",id);if(!strcmp(line,expected)){bool played=play_pcm(quiet_clip,(size_t)(quiet_end-quiet_clip));tap_done(id,played?"none":"failed");return;}
 snprintf(expected,sizeof(expected),"TAP_FAIL %s",id);if(!strcmp(line,expected)){tap_done(id,"failed");return;}
 snprintf(expected,sizeof(expected),"TAP_AUDIO %s",id);if(strcmp(line,expected)){tap_done(id,"failed");return;}
 wire_printf("TAP_HEADER %s\n",id);fflush(stdout);uint8_t header[8];if(!usb_read_exact(header,sizeof(header),deadline)){tap_done(id,"failed");return;}
 uint32_t len,crc;memcpy(&len,header,4);memcpy(&crc,header+4,4);if(len<320||len>320000||len%2){tap_done(id,"failed");return;}
 uint8_t *pcm=heap_caps_malloc(len,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);if(!pcm){tap_done(id,"failed");return;}wire_printf("TAP_READY %s\n",id);fflush(stdout);
 if(!usb_read_exact(pcm,len,deadline)||esp_rom_crc32_le(0,pcm,len)!=crc){free(pcm);tap_done(id,"failed");return;}bool played=play_pcm(pcm,len);free(pcm);tap_done(id,played?"played":"failed");}
static void tap_update(void){tap_refresh();}
static void dispatch_look(i2c_master_bus_handle_t bus,const char *cmd){
 static TickType_t survey_completed; static bool can_speak; static wire_owner_t speak_owner; static uint32_t speak_session;
 /* Reject motor work before any cue, camera setup or motor operation.
    LOOK_FRAME is explicitly camera-only and does not require calibration. */
 bool motor_command=!strcmp(cmd,"LOOK_SURVEY") || !strcmp(cmd,"LOOK_PROBE") ||
    !strcmp(cmd,"LOOK_LEFT") || !strcmp(cmd,"LOOK_RIGHT") ||
    !strcmp(cmd,"LOOK_UP") || !strcmp(cmd,"LOOK_DOWN") || !strcmp(cmd,"LOOK_HOME");
 if(motor_command && !motor_calibration_ready()){
    wire_printf("LOOK_ERROR device_calibration_missing_or_invalid\n");fflush(stdout);return;
 }
 bool staging=!strcmp(cmd,"STAGE_UPDATE");
 if(!strcmp(cmd,"AMBIENT_LIGHT")){
    extern bool board_ambient_light(uint16_t*,uint16_t*);
    uint16_t ch0=0, ch1=0;
    if(board_ambient_light(&ch0,&ch1)) wire_printf("AMBIENT OK %u %u\n",(unsigned)ch0,(unsigned)ch1);
    else wire_printf("AMBIENT ERROR\n");
    fflush(stdout);return;
 }
 if(!strcmp(cmd,"TAP_CHECK")){tap_refresh();return;}
 if(!strcmp(cmd,"TOUCH_STATUS")){uint8_t status=0;bool valid=rd(touch,2,&status,1);wire_printf("TOUCH %s %u\n",valid?(status?"PRESSED":"RELEASED"):"ERROR",valid?(unsigned)status:0);fflush(stdout);return;}
 if(!strcmp(cmd,"PROX_STATUS")){extern bool board_proximity_status(uint16_t*,bool*);uint16_t count=0;bool saturated=false;bool valid=board_proximity_status(&count,&saturated);wire_printf("PROX %s %u %u\n",valid?"OK":"ERROR",(unsigned)count,(unsigned)saturated);fflush(stdout);return;}
 if(!strcmp(cmd,"BLE_DIAGNOSTICS")){
    char line[192];
#if CONFIG_BT_NIMBLE_ENABLED
    int n=ble_radio_diagnostic_line(wire_owner()==WIRE_WIFI,line,sizeof(line));
#else
    int n=0;
#endif
    if(n<=0){wire_printf("LOOK_ERROR diagnostics_unavailable\n");return;}
    wire_printf("%s",line);fflush(stdout);return;
 }
 if(!strcmp(cmd,"UPDATE_STATUS")){expire_update();wire_printf("UPDATE_STATUS bytes=%u crc=%08lx\n",(unsigned)update_bytes,(unsigned long)update_crc);fflush(stdout);return;}
 if(staging || !strcmp(cmd,"SAY_OBSERVATION")){
    if(!staging && (!can_speak || speak_owner!=wire_owner() || speak_session!=wire_session() || xTaskGetTickCount()-survey_completed>pdMS_TO_TICKS(90000))){wire_printf("SAY_DENIED\n");return;}
    if(!staging){can_speak=false;} wire_printf("SAY_HEADER\n");fflush(stdout);
    /* Host waits for affirmative allocation before sending PCM. Byte count and CRC
       bound a single short observation to this completed survey; never replay. */
    uint8_t header[8]; size_t got=0; TickType_t start=xTaskGetTickCount();
    while(got<8 && xTaskGetTickCount()-start<pdMS_TO_TICKS(1500)){
        int n=wire_read(header+got,8-got);if(n<0)break;if(n>0)got+=(size_t)n;else vTaskDelay(1);
    }
    if(got!=8){wire_printf("SAY_ERROR header\n");return;}
    uint32_t len,crc;memcpy(&len,header,4);memcpy(&crc,header+4,4);
    if(len<320 || len>320000 || len%2){wire_printf("SAY_ERROR length\n");return;}
    uint8_t *pcm=heap_caps_malloc(len,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
    if(!pcm){wire_printf("SAY_ERROR memory\n");return;}
    wire_printf("SAY_READY\n");fflush(stdout);got=0;start=xTaskGetTickCount();
    while(got<len && xTaskGetTickCount()-start<pdMS_TO_TICKS(6000)){
       int n=wire_read(pcm+got,len-got);if(n<0)break;if(n>0)got+=(size_t)n;
       if(!n)taskYIELD();
       if(!n && (xTaskGetTickCount()-start)%10==0)vTaskDelay(1);
    }
    if(got==len && esp_rom_crc32_le(0,pcm,len)==crc){if(staging){clear_update();update_pcm=pcm;pcm=NULL;update_bytes=len;update_crc=crc;update_time=xTaskGetTickCount();update_owner=wire_owner();update_session=wire_session();wire_printf("UPDATE_STAGED\n");}else play_pcm(pcm,len);}else{wire_printf("SAY_ERROR transfer\n");}
    free(pcm);fflush(stdout);return;
 }
 if(!strcmp(cmd,"LOOK_SURVEY")){
    can_speak=false;
    if(!board_look_cue(true)){wire_printf("LOOK_ERROR cue\n");return;}
    wire_printf("LOOK_SURVEY_BEGIN\n");fflush(stdout);
    bool ok=false;
    if(camera_survey_begin(bus)){
        bool moved=motor_survey(bus,camera_survey_glance,NULL);
        bool captured=camera_survey_finish();
        ok=moved && captured;
    }
    board_look_end();can_speak=ok;speak_owner=wire_owner();speak_session=wire_session();survey_completed=xTaskGetTickCount();
    wire_printf("LOOK_SURVEY_END ok=%u\n",(unsigned)ok);fflush(stdout);return;
 }
 bool camera=!strcmp(cmd,"LOOK_FRAME");
 if(!camera && strcmp(cmd,"LOOK_PROBE") && strcmp(cmd,"LOOK_LEFT") && strcmp(cmd,"LOOK_RIGHT") && strcmp(cmd,"LOOK_UP") && strcmp(cmd,"LOOK_DOWN") && strcmp(cmd,"LOOK_HOME"))return;
 if(!board_look_cue(camera)){wire_printf("LOOK_ERROR cue\n");return;}
 bool ok=camera?look_camera_capture(bus):motor_look(bus,cmd+5);
 board_look_end();
 if(!ok)wire_printf("LOOK_ERROR operation\n");
 fflush(stdout);
}
#if SIMSTIM_CONSOLE_PORT
extern bool camera_rc2_frame(i2c_master_bus_handle_t, uint8_t *, rc2_guard_t);
extern bool motor_rc2(i2c_master_bus_handle_t, rc2_command_t, rc2_guard_t);

static bool rc2_touch_clear(void)
{
    uint8_t reg = 2, sample = 0xff;
    return i2c_master_transmit_receive(touch, &reg, 1, &sample, 1, 25) == ESP_OK && sample == 0;
}

static bool rc2_between_frames(void) { return rc2_controls_live() && rc2_touch_clear(); }

/* Same controls owner for capture and teardown. DMA runs between requests;
 * only complete, ordered blocks are drained into this bounded RAM staging area. */
static uint8_t *rc2_pcm;
static size_t rc2_pcm_used;
static bool rc2_mic_owned, rc2_mic_fault;
static rc2_guard_t rc2_capture_live;

static bool rc2_audio_stop(void)
{
    if (rc2_pcm) {
        mbedtls_platform_zeroize(rc2_pcm, RC2_AUDIO_MAX);
        free(rc2_pcm);
        rc2_pcm = NULL;
    }
    rc2_pcm_used = 0;
    if (!rc2_mic_owned) return !rc2_mic_fault;
    rc2_mic_owned = false;
    if (!mic_close()) {
        /* Driver handles may be gone without RX stopping. Do not reopen the
         * speaker on the same peripheral or remove the panel's mic warning. */
        rc2_mic_fault = true;
        return false;
    }
    board_rc2_mic_pending(false);
    return room_mic_release();
}

static bool rc2_audio_cleanup(void)
{
    (void)rc2_audio_stop(); // TX restore is not a microphone-off acknowledgement.
    return !rc2_mic_fault;
}

static bool rc2_audio_drain(rc2_guard_t guard)
{
    if (!guard()) return false;
    int16_t samples[SAMPLES];
    bool ok = true;
    /* Do not silently drop old blocks or pass off dropped audio as live. */
    for (;;) {
        int available = mic_read_console(samples);
        if (available == 0) break;
        if (available != 1 || rc2_pcm_used + sizeof samples > RC2_AUDIO_MAX || !guard()) {
            ok = false;
            break;
        }
        for (unsigned i = 0; i < SAMPLES; ++i) {
            uint16_t sample = (uint16_t)samples[i];
            rc2_pcm[rc2_pcm_used++] = (uint8_t)sample;
            rc2_pcm[rc2_pcm_used++] = (uint8_t)(sample >> 8);
        }
    }
    mbedtls_platform_zeroize(samples, sizeof samples);
    return ok && guard();
}

static bool rc2_camera_guard(void) { return rc2_audio_drain(rc2_capture_live); }

static bool rc2_execute(rc2_command_t command, rc2_media_t **out, rc2_guard_t guard, void *bus)
{
    if (command != RC2_MEDIA) {
        /* Motion can block for seconds. Deliberately pause the mic and start
         * a fresh playout segment rather than queue old audio during a move. */
        return rc2_audio_stop() && guard() && motor_rc2(bus, command, guard);
    }
    if (!guard()) return false;
    if (!rc2_pcm) {
        rc2_pcm = heap_caps_malloc(RC2_AUDIO_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!rc2_pcm || !guard() || !room_mic_acquire()) return false;
        rc2_mic_owned = true;
        board_rc2_mic_pending(true);
        if (!mic_open_console(guard)) return false;
    }
    rc2_media_t *media = heap_caps_malloc(sizeof *media, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!media) return false;
    *out = media;
    media->audio_bytes = 0;
    rc2_capture_live = guard;
    bool ok = camera_rc2_frame(bus, media->video, rc2_camera_guard);
    rc2_capture_live = NULL;
    /* Wait at most 160 ms for a small packet on an unusually fast first frame. */
    TickType_t start = xTaskGetTickCount();
    while (ok && (ok = rc2_audio_drain(guard)) && rc2_pcm_used < 3 * SAMPLES * 2) {
        if (xTaskGetTickCount() - start >= pdMS_TO_TICKS(160)) return false;
        vTaskDelay(1);
    }
    if (!ok) return false;
    memcpy(media->audio, rc2_pcm, rc2_pcm_used);
    media->audio_bytes = rc2_pcm_used;
    mbedtls_platform_zeroize(rc2_pcm, rc2_pcm_used);
    rc2_pcm_used = 0;
    return guard();
}
#endif

static void controls(void*bus){bool armed=false,down=false,overflow=false,consuming_override=false,wake_touch=false;int idle=0;char cmd[32];size_t used=0;bool active=false;wire_owner_t owner=WIRE_USB;uint32_t session=0;fcntl(0,F_SETFL,O_NONBLOCK);
#if SIMSTIM_CONSOLE_PORT
 rc2_controls_set_cleanup(rc2_audio_cleanup);
#endif
 for(;;){bool trigger=false,voice_trigger=false;static TickType_t touch_start;uint8_t touches=0;
 bool touch_valid=rd(touch,2,&touches,1)&&touches<=1;
 if(touch_valid){if(!touches){if(down&&armed&&!wake_touch){TickType_t held=xTaskGetTickCount()-touch_start;voice_trigger=held>=pdMS_TO_TICKS(850);trigger=!voice_trigger;}down=false;wake_touch=false;if(++idle>=3)armed=true;}else{if(!down){touch_start=xTaskGetTickCount();wake_touch=board_touch_activity();}down=true;idle=0;}}else{armed=false;idle=0;down=false;wake_touch=false;}
 bool local_override=!touch_valid||touches!=0||trigger||voice_trigger;
 if(remote_wire_poll(local_override,remote_clock_ms()))consuming_override=true;
#if SIMSTIM_CONSOLE_PORT
 if(rc2_controls_observe(local_override))consuming_override=true;
 if(rc2_mic_owned && !rc2_audio_drain(rc2_between_frames)) {
    /* Grab a fresh sample only for teardown. Never clear an override using
     * the now-stale released sample from the top of this iteration. */
    if (rc2_controls_observe(!rc2_touch_clear())) { consuming_override=true; touch_valid=false; }
    rc2_controls_fail();
 }
#endif
 /* The press that dismisses the remote cue cannot double as a local tap
    or hold. Keep consuming through a confirmed release, not just revocation. */
 if(consuming_override){
    trigger=voice_trigger=false;
    if(touch_valid&&touches==0)consuming_override=false;
 }
 uint8_t c;for(int j=0;j<32;++j){int n=0;if(active)n=wire_read(&c,1);else{n=usb_serial_jtag_ll_read_rxfifo(&c,1);if(n==1){owner=WIRE_USB;session=0;}else{uint32_t candidate=wifi_link_session();if(candidate){n=wifi_link_read(candidate,&c,1);if(n>0){owner=WIRE_WIFI;session=candidate;}}}if(n>0){
#if SIMSTIM_CONSOLE_PORT
    rc2_local_begin();
#endif
    if(!wire_transaction_begin(owner,session)){
#if SIMSTIM_CONSOLE_PORT
        rc2_local_end();
#endif
        n=0;
    }else active=true;
 }}if(n<0){
    if(active){wire_transaction_end();
#if SIMSTIM_CONSOLE_PORT
        rc2_local_end();
#endif
    }
    active=false;used=0;overflow=false;break;
 }if(n!=1)break;if(c=='\n'||c=='\r'){cmd[used]=0;
 if(!overflow){
     if(!remote_wire_dispatch(cmd,local_override,remote_clock_ms)){
         if(owner==WIRE_USB&&!strcmp(cmd,"WIFI_PROVISION"))simstim_wifi_provision_usb();
         else if(!strcmp(cmd,"SPEAK_ONLINE"))play_pcm(clip,(size_t)(endclip-clip));
         else dispatch_look(bus,cmd);
     }
 }
 used=0;overflow=false;wire_transaction_end();active=false;
#if SIMSTIM_CONSOLE_PORT
 rc2_local_end();
#endif
 }else if(c<32||c>126||used>=sizeof(cmd)-1)overflow=true;else cmd[used++]=(char)c;}
 if(voice_trigger&&!active){armed=false;down=false;idle=0;uint32_t link=wifi_link_session();
#if SIMSTIM_CONSOLE_PORT
    rc2_local_begin();
#endif
    if(link&&wire_transaction_begin(WIRE_WIFI,link)){room_voice_turn();wire_transaction_end();}
#if SIMSTIM_CONSOLE_PORT
    rc2_local_end();
#endif
 }
 expire_update();if(trigger&&!active){armed=false;down=false;idle=0;uint32_t tap_session=wifi_link_session();wire_owner_t tap_owner=tap_session?WIRE_WIFI:WIRE_USB;
#if SIMSTIM_CONSOLE_PORT
    rc2_local_begin();
#endif
    if(wire_transaction_begin(tap_owner,tap_session)){static uint32_t event_count;uint32_t uptime_ms=(uint32_t)(xTaskGetTickCount()*portTICK_PERIOD_MS);wire_printf("TAP_EVENT %lu %lu\n",(unsigned long)++event_count,(unsigned long)uptime_ms);tap_update();wire_transaction_end();}
#if SIMSTIM_CONSOLE_PORT
    rc2_local_end();
#endif
 }
#if SIMSTIM_CONSOLE_PORT
 if(!active && rc2_controls_poll(local_override||consuming_override, rc2_touch_clear, rc2_execute, bus))
    consuming_override=true;
 if(rc2_mic_owned) { vTaskDelay(1); continue; }
#endif
 vTaskDelay(pdMS_TO_TICKS(40));}}
static bool speaker_tx_init(void){
 i2s_chan_config_t ch=I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0,I2S_ROLE_MASTER);ch.auto_clear=true;if(i2s_new_channel(&ch,&tx,NULL)!=ESP_OK)return false;
 i2s_std_config_t cfg={.clk_cfg=I2S_STD_CLK_DEFAULT_CONFIG(16000),.slot_cfg=I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,I2S_SLOT_MODE_STEREO),.gpio_cfg={.mclk=I2S_GPIO_UNUSED,.bclk=34,.ws=33,.dout=13,.din=I2S_GPIO_UNUSED}};
 if(i2s_channel_init_std_mode(tx,&cfg)==ESP_OK)return true;
 i2s_del_channel(tx);tx=NULL;return false;}
bool room_mic_acquire(void){if(!tx||!reset_release(false)||i2s_del_channel(tx)!=ESP_OK)return false;tx=NULL;return true;}
bool room_mic_release(void){return !tx&&speaker_tx_init();}
bool speaker_init(i2c_master_bus_handle_t bus){return attach(bus,0x36,&amp)&&attach(bus,0x38,&touch)&&attach(bus,0x58,&io)&&reset_release(false)&&speaker_tx_init()&&xTaskCreate(controls,"spk_ctl",12288,bus,3,NULL)==pdPASS;}
