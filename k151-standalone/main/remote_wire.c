#include "remote_lease.h"
#include "wifi_link.h"
#include "wire_io.h"
#include <string.h>

static remote_lease_t lease;
static const remote_cue_t cue = {board_remote_show, board_remote_shown, board_remote_hide};

bool remote_wire_poll(bool local_override, uint32_t now_ms)
{
    if (!remote_lease_active(&lease)) return false;
    remote_lease_poll(&lease, &cue, wifi_link_authenticated_wifi(), local_override, now_ms);
    return local_override;
}

bool remote_wire_dispatch(const char *command, bool local_override,
                          uint32_t (*clock_ms)(void))
{
    if (strncmp(command, "RC1 ", 4) != 0) {
        /* Legacy playback, capture and staged updates can block. Do not leave
         * a reservation active while the controls task cannot service it. */
        if (*command) remote_lease_close(&lease, &cue);
        return false;
    }
    uint32_t origin = wire_owner() == WIRE_WIFI ? wire_session() : 0;
    if (origin == 0 || origin != wifi_link_authenticated_wifi()) return true;
    const char *reply = remote_lease_command(&lease, &cue, command, origin, origin,
                                             local_override, clock_ms());
    /* The panel transfer can block. Never acknowledge a lease on a new or lost
     * generation, or one the periodic warning renderer already revoked. */
    uint32_t current = wifi_link_authenticated_wifi();
    remote_lease_poll(&lease, &cue, current, local_override, clock_ms());
    if (current != origin) return true;
    if (strcmp(reply, "RC1 READY") == 0 && !remote_lease_active(&lease)) reply = "RC1 DENIED";
    char line[16];
    size_t n = strlen(reply);
    memcpy(line, reply, n);
    line[n++] = '\n';
    if (!wifi_link_try_write_wifi(origin, line, n)) {
        remote_lease_close(&lease, &cue);
        wifi_link_abort(origin);
    }
    return true;
}
