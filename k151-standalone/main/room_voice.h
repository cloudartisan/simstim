#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#define SAMPLES 320
bool mic_open(void);
bool mic_open_guarded(bool (*allowed)(void));
bool mic_open_console(bool (*allowed)(void));
/* 1 = full 20 ms block, 0 = no DMA block yet, -1 = loss or driver fault. */
int mic_read_console(int16_t out[SAMPLES]);
bool mic_frame(int16_t out[SAMPLES]);
bool mic_close(void);
enum room_phase { PHASE_NONE, PHASE_LISTEN, PHASE_WORK, PHASE_WAIT, PHASE_SPEAK };
bool board_room_active(enum room_phase phase);
bool board_room_frame(unsigned agent, enum room_phase previous, enum room_phase phase, unsigned frame);
void board_room_end(void);
/* Called under the existing wireless transaction lock, after deliberate gesture.
   Future device-local wake detector may request this same entry, never raw transport. */
void room_voice_turn(void);
bool room_touch(void);
bool room_play(const uint8_t *pcm, size_t bytes, unsigned agent);
bool room_mic_acquire(void);
bool room_mic_release(void);
