#pragma once
#include <stdbool.h>
#include <stdint.h>

#define REMOTE_LEASE_IDLE_MS 2000u
#define REMOTE_LEASE_MAX_MS 120000u
#define REMOTE_ID_LEN 16u

typedef struct {
    uint32_t generation, started_ms, renewed_ms;
    char id[REMOTE_ID_LEN];
} remote_lease_t;

typedef struct {
    bool (*show)(void);
    bool (*shown)(void);
    void (*hide)(void);
} remote_cue_t;

/* Owned only by the synchronous command task; zero initial state is off. */
bool remote_lease_active(const remote_lease_t *lease);
void remote_lease_close(remote_lease_t *lease, const remote_cue_t *cue);
void remote_lease_poll(remote_lease_t *lease, const remote_cue_t *cue,
                       uint32_t wifi_generation, bool local_override, uint32_t now_ms);
/* Return a constant reply, or NULL for a non-RC1 command or a non-Wi-Fi origin.
 * wire_generation is the latched command generation (zero for USB); wifi_generation
 * is the live authenticated Wi-Fi generation (zero for BLE or disconnected).
 */
const char *remote_lease_command(remote_lease_t *lease, const remote_cue_t *cue,
                                 const char *command, uint32_t wire_generation,
                                 uint32_t wifi_generation, bool local_override, uint32_t now_ms);

/* Board-side visible reservation (does not arm any hardware). */
bool board_remote_show(void);
bool board_remote_shown(void);
void board_remote_hide(void);

/* Adapter for the board command task. A consumed RC1 command never falls
 * through to legacy commands, including when it arrived over USB or BLE. */
bool remote_wire_dispatch(const char *command, bool local_override,
                          uint32_t (*clock_ms)(void));
/* True if this input must be consumed by a reservation, even if polling
 * simultaneously detects expiry, cue loss or a generation change. */
bool remote_wire_poll(bool local_override, uint32_t now_ms);
