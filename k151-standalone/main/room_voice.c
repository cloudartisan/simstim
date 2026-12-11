#include "room_voice.h"
#include "wire_io.h"
#include "wifi_link.h"
#include "esp_heap_caps.h"
#include "esp_random.h"
#include "esp_rom_crc.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include <stdio.h>
#include <string.h>
#include <stdlib.h>

#define MAX_FRAMES 400
#define MAX_REPLY 320000

static uint32_t ms(void) { return (uint32_t)(esp_timer_get_time()/1000); }
static void wipe(void *data, size_t n) { volatile uint8_t *p = data; while(n--) *p++=0; }

/* A full wire line is assembled over polling ticks; short read timeouts never
 * discard a partial record. Only the active request ID may affect the panel. */
static bool wait_message(char line[96], unsigned timeout, bool stop, unsigned *agent) {
    size_t pos=0; uint32_t start=ms(), drawn=start;
    while (ms()-start < timeout && wifi_link_session()==wire_session()) {
        if ((stop && room_touch()) || (agent && !board_room_active(PHASE_WORK))) return false;
        uint8_t ch; int n=wire_read(&ch,1);
        if (n<0) return false;
        if (n) {
            if (ch=='\n') { line[pos]=0; return true; }
            if (ch<32 || ch>126 || pos>=95) return false;
            line[pos++]=(char)ch;
        } else {
            if (agent && ms()-drawn>=190) {
                if(!board_room_frame(*agent,PHASE_WORK,PHASE_WORK,ms()/190)) return false;
                drawn=ms();
            }
            vTaskDelay(1);
        }
    }
    return false;
}

/* Negative is cancellation/fault; zero is a healthy but unvoiced leg. */
static int capture(int16_t *pcm, unsigned agent, enum room_phase previous) {
    if (room_touch() || !board_room_frame(agent,previous,PHASE_LISTEN,0) || !room_mic_acquire()) return -1;
    unsigned count=0, quiet=0, voiced=0; uint32_t start=ms();
    bool ok=!room_touch() && board_room_active(PHASE_LISTEN) && mic_open();
    while (ok && count<MAX_FRAMES && ms()-start<8200 && wifi_link_session()==wire_session()) {
        if ((count%10==0 && room_touch()) || !board_room_active(PHASE_LISTEN)) { ok=false; break; }
        int16_t *samples=pcm+count*SAMPLES;
        if (!mic_frame(samples) || !board_room_active(PHASE_LISTEN)) { ok=false; break; }
        unsigned energy=0;
        for(unsigned i=0;i<SAMPLES;i++) energy+=(unsigned)abs((int)samples[i]);
        count++;
        if(energy>=220*SAMPLES) { voiced++; quiet=0; } else quiet++;
        if((voiced>=4 && quiet>=72) || (!voiced && quiet>=155)) break;
    }
    bool closed=mic_close();
    bool restored=room_mic_release();
    if (!ok || !closed || !restored || room_touch() || !board_room_active(PHASE_LISTEN) ||
        wifi_link_session()!=wire_session()) return -1;
    return voiced<4 ? 0 : (int)(count*SAMPLES*2);
}

static bool match(const char *line, const char *op, const char *id) {
    char expected[48]; snprintf(expected,sizeof(expected),"ROOM_%s %s",op,id);
    return strcmp(expected,line)==0;
}
static bool speaker_agent(const char *line, const char *op, const char *id, unsigned *agent) {
    char expected[64];
    snprintf(expected,sizeof(expected),"ROOM_%s %s wintermute",op,id);
    if (!strcmp(expected,line)) { *agent=0; return true; }
    snprintf(expected,sizeof(expected),"ROOM_%s %s flatline",op,id);
    if (!strcmp(expected,line)) { *agent=1; return true; }
    return false;
}

static bool ack(void) {
    /* Brief local two-tone acknowledgement. ADC is already closed. */
    int16_t pcm[1600];
    for(unsigned i=0;i<1600;i++) pcm[i]=(i%((i<800)?40:32)<((i<800)?20:16)?1:-1)*900;
    return room_play((const uint8_t*)pcm,sizeof(pcm),3);
}

void room_voice_turn(void) {
    if(wire_owner()!=WIRE_WIFI || !wire_session()) return;
    unsigned agent=0;
    enum room_phase previous=PHASE_NONE;
    /* Initial question, prefix-only retry and one or more bounded follow-ups.
     * No idle streaming; every leg uses a new grant and independently closes RX. */
    for(unsigned leg=0;leg<4;leg++) {
        char id[9], line[96]; snprintf(id,sizeof(id),"%08lx",(unsigned long)esp_random());
        if(room_touch() || !board_room_active(previous) || wire_printf("ROOM_BEGIN %s\n",id)<0 ||
           !wait_message(line,2800,true,NULL)) { wifi_link_abort(wire_session()); break; }
        if(!match(line,"GRANT",id)) break;
        size_t capacity=MAX_FRAMES*SAMPLES*2;
        int16_t *pcm=heap_caps_malloc(capacity,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
        int n=pcm?capture(pcm,agent,previous):-1;
        if(n<=0) {
            if(pcm) { wipe(pcm,capacity); free(pcm); }
            /* Plain ROOM_ABORT keeps prior history. A safety stop must clear it
             * via the exact transport generation's teardown, before another turn. */
            if(n<0 || !board_room_active(PHASE_LISTEN) || wire_printf("ROOM_ABORT %s\n",id)<0)
                wifi_link_abort(wire_session());
            break;
        }
        bool sent=board_room_frame(agent,PHASE_LISTEN,PHASE_WORK,0) && ack() &&
                  board_room_active(PHASE_WORK) && !room_touch();
        if(sent) {
            uint32_t crc=esp_rom_crc32_le(0,(const uint8_t *)pcm,n);
            sent=board_room_active(PHASE_WORK) &&
                 wire_printf("ROOM_PCM %s %u %08lx\n",id,(unsigned)n,(unsigned long)crc)>0 && wire_write_bytes(pcm,n);
        }
        wipe(pcm,capacity); free(pcm);
        if(!sent) { wifi_link_abort(wire_session()); break; }
        uint32_t waiting=ms();
        bool again=false, complete=false;
        for(;;) {
            uint32_t elapsed=ms()-waiting;
            if(elapsed>=33000 || !wait_message(line,33000-elapsed,true,&agent)) break;
            if(match(line,"AGAIN",id)){complete=true;again=true;previous=PHASE_WORK;break;}
            if(match(line,"STOP",id)||match(line,"QUIET",id)){complete=true;break;}
            if(speaker_agent(line,"WORK",id,&agent)) continue;
            if(!speaker_agent(line,"SAY",id,&agent)) break;
            uint32_t h[2];
            if(wire_printf("ROOM_READY %s\n",id)<0 || !wire_read_exact((uint8_t*)h,sizeof(h),1600) || h[0]<320 || h[0]>MAX_REPLY || h[0]%2) break;
            uint8_t *out=heap_caps_malloc(h[0],MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
            if(!out) break;
            bool received=wire_read_exact(out,h[0],7500);
            bool ok=received && wifi_link_session()==wire_session() && esp_rom_crc32_le(0,out,h[0])==h[1] && !room_touch() && room_play(out,h[0],agent);
            wipe(out,h[0]); free(out);
            if(!ok) break;
            complete=wire_printf("ROOM_PLAYED %s\n",id)>0;
            if(complete) {
                complete=board_room_frame(agent,PHASE_SPEAK,PHASE_WAIT,0);
                // Half duplex: let amp and acoustic tail clear before opening RX.
                uint32_t tail=ms();
                while(complete && ms()-tail<450) {
                    complete=board_room_active(PHASE_WAIT) && !room_touch();
                    if(complete) vTaskDelay(pdMS_TO_TICKS(20));
                }
                again=complete;
                previous=PHASE_WAIT;
            }
            break;
        }
        if(!complete) { wifi_link_abort(wire_session()); break; }
        if(!again) break;
    }
    board_room_end();
}
