#include "remote_lease.h"
#include <stddef.h>
#include <string.h>

bool remote_lease_active(const remote_lease_t *lease)
{
    return lease->generation != 0;
}

void remote_lease_close(remote_lease_t *lease, const remote_cue_t *cue)
{
    if (!remote_lease_active(lease)) return;
    *lease = (remote_lease_t){0};
    cue->hide();
}

void remote_lease_poll(remote_lease_t *lease, const remote_cue_t *cue,
                       uint32_t wifi_generation, bool local_override, uint32_t now_ms)
{
    if (!remote_lease_active(lease)) return;
    if (wifi_generation != lease->generation || local_override || !cue->shown() ||
        now_ms - lease->renewed_ms >= REMOTE_LEASE_IDLE_MS ||
        now_ms - lease->started_ms >= REMOTE_LEASE_MAX_MS)
        remote_lease_close(lease, cue);
}

static bool valid_id(const char *id)
{
    return strlen(id) == REMOTE_ID_LEN &&
           strspn(id, "0123456789abcdef") == REMOTE_ID_LEN;
}

const char *remote_lease_command(remote_lease_t *lease, const remote_cue_t *cue,
                                 const char *command, uint32_t wire_generation,
                                 uint32_t wifi_generation, bool local_override, uint32_t now_ms)
{
    if (strncmp(command, "RC1 ", 4) != 0 || !wire_generation || wire_generation != wifi_generation)
        return NULL;
    remote_lease_poll(lease, cue, wifi_generation, local_override, now_ms);
    if (local_override) return "RC1 DENIED";
    if (strncmp(command, "RC1 START ", 10) == 0 && valid_id(command + 10)) {
        if (remote_lease_active(lease)) return "RC1 BUSY";
        if (!cue->show()) return "RC1 DENIED";
        lease->generation = wire_generation;
        lease->started_ms = lease->renewed_ms = now_ms;
        memcpy(lease->id, command + 10, REMOTE_ID_LEN);
        return "RC1 READY";
    }
    if (!remote_lease_active(lease)) return "RC1 DENIED";
    bool keep = strncmp(command, "RC1 KEEP ", 9) == 0;
    bool stop = strncmp(command, "RC1 STOP ", 9) == 0;
    if (!(keep || stop) || !valid_id(command + 9) ||
        memcmp(lease->id, command + 9, REMOTE_ID_LEN) != 0)
        return "RC1 DENIED";
    if (stop) {
        remote_lease_close(lease, cue);
        return "RC1 STOPPED";
    }
    lease->renewed_ms = now_ms;
    return "RC1 READY";
}
