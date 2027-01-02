#include "remote_lease.h"
#include <assert.h>
#include <string.h>
#include "wire_io.h"
#include "wifi_link.h"

static uint32_t generation = 7, origin = 7;
static wire_owner_t owner = WIRE_WIFI;
static bool cue, writable = true, drop_during_draw;
static uint32_t now, draw_ms;
static unsigned draws, sends, aborts;
static char last[32];
static uint32_t clock_ms(void) { return now; }
bool board_remote_show(void) { ++draws; now += draw_ms; if (drop_during_draw) generation = 0; return cue = true; }
bool board_remote_shown(void) { return cue; }
void board_remote_hide(void) { cue = false; }
wire_owner_t wire_owner(void) { return owner; }
uint32_t wire_session(void) { return origin; }
uint32_t wifi_link_authenticated_wifi(void) { return generation; }
void wifi_link_abort(uint32_t expected) { assert(expected == generation); ++aborts; generation = 0; }
bool wifi_link_try_write_wifi(uint32_t expected, const void *bytes, size_t len)
{
    assert(expected == generation && len < sizeof(last));
    memcpy(last, bytes, len); last[len] = 0; ++sends;
    return writable;
}

static bool dispatch(const char *command, uint32_t ms)
{
    now = ms;
    return remote_wire_dispatch(command, false, clock_ms);
}

int main(int argc, char **argv)
{
    (void)argv;
    /* TLS bridge fixture: consume exact wire lines, return firmware replies. */
    if (argc > 1) {
        char command[32];
        uint32_t step = 0;
        while (fgets(command, sizeof(command), stdin)) {
            command[strcspn(command, "\r\n")] = 0;
            last[0] = 0;
            dispatch(command, step++);
            fputs(last, stdout);
            fflush(stdout);
        }
        return 0;
    }
    const char *start = "RC1 START 0123456789abcdef";
    assert(!dispatch("LOOK_FRAME", 0));
    owner = WIRE_USB;
    assert(dispatch(start, 1) && draws == 0 && sends == 0);
    owner = WIRE_WIFI;
    generation = 0;
    assert(dispatch(start, 2) && draws == 0 && sends == 0);
    generation = 7;
    assert(dispatch(start, 3) && cue && draws == 1 && sends == 1);
    assert(strcmp(last, "RC1 READY\n") == 0);
    remote_wire_poll(false, 2003);
    assert(!cue);
    writable = false;
    assert(dispatch(start, 2004) && !cue && aborts == 1);
    generation = 8;
    assert(dispatch(start, 2005) && draws == 2 && sends == 2);
    origin = generation;
    drop_during_draw = true;
    assert(dispatch(start, 2006) && !cue && sends == 2 && aborts == 1);
    origin = generation = 9;
    writable = true;
    drop_during_draw = false;
    draw_ms = REMOTE_LEASE_IDLE_MS;
    assert(dispatch(start, 2007) && !cue && sends == 3 && aborts == 1);
    assert(strcmp(last, "RC1 DENIED\n") == 0);
}
