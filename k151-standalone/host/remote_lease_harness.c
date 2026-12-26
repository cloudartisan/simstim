#include "remote_lease.h"
#include <assert.h>
#include <string.h>

static const char start[] = "RC1 START 3456789abcdef012";
static const char keep[] = "RC1 KEEP 3456789abcdef012";
static const char stop[] = "RC1 STOP 3456789abcdef012";
static unsigned draws, clears;
static bool draw_ok = true, visible;
static bool show(void) { ++draws; return visible = draw_ok; }
static bool shown(void) { return visible; }
static void hide(void) { ++clears; visible = false; }
static const remote_cue_t cue = {show, shown, hide};

int main(void)
{
    remote_lease_t s = {0};
    assert(!remote_lease_active(&s));
    assert(remote_lease_command(&s, &cue, "LOOK_FRAME", 5, 5, false, 1) == NULL);
    assert(remote_lease_command(&s, &cue, start, 0, 5, false, 1) == NULL); /* USB */
    assert(remote_lease_command(&s, &cue, start, 5, 0, false, 1) == NULL); /* BLE */
    assert(remote_lease_command(&s, &cue, start, 6, 5, false, 1) == NULL); /* stale */
    assert(draws == 0 && !visible);
    assert(!strcmp(remote_lease_command(&s, &cue, "RC1 START 3456789abcdef01!", 5, 5, false, 1), "RC1 DENIED"));
    assert(!strcmp(remote_lease_command(&s, &cue, start, 5, 5, true, 1), "RC1 DENIED"));
    assert(draws == 0);
    draw_ok = false;
    assert(!strcmp(remote_lease_command(&s, &cue, start, 5, 5, false, 1), "RC1 DENIED"));
    assert(!remote_lease_active(&s));
    draw_ok = true;
    uint32_t now = UINT32_MAX - 100;
    assert(!strcmp(remote_lease_command(&s, &cue, start, 5, 5, false, now), "RC1 READY"));
    assert(remote_lease_active(&s) && visible);
    assert(!strcmp(remote_lease_command(&s, &cue, start, 5, 5, false, now+1), "RC1 BUSY"));
    assert(!strcmp(remote_lease_command(&s, &cue, "RC1 STOP ffffffffffffffff", 5, 5, false, now+2), "RC1 DENIED"));
    assert(!strcmp(remote_lease_command(&s, &cue, keep, 5, 5, false, now+1000), "RC1 READY"));
    remote_lease_poll(&s, &cue, 5, false, now + 1000 + REMOTE_LEASE_IDLE_MS - 1);
    assert(remote_lease_active(&s));
    remote_lease_poll(&s, &cue, 5, false, now + 1000 + REMOTE_LEASE_IDLE_MS);
    assert(!remote_lease_active(&s) && !visible && clears == 1);
    assert(!strcmp(remote_lease_command(&s, &cue, keep, 5, 5, false, 5000), "RC1 DENIED"));

    assert(!strcmp(remote_lease_command(&s, &cue, start, 5, 5, false, 6000), "RC1 READY"));
    remote_lease_poll(&s, &cue, 6, false, 6001);
    assert(!remote_lease_active(&s) && !visible);
    assert(!strcmp(remote_lease_command(&s, &cue, keep, 6, 6, false, 6002), "RC1 DENIED"));
    assert(!strcmp(remote_lease_command(&s, &cue, start, 6, 6, false, 6003), "RC1 READY"));
    visible = false; /* warning revokes the cue */
    remote_lease_poll(&s, &cue, 6, false, 6004);
    assert(!remote_lease_active(&s));
    assert(!strcmp(remote_lease_command(&s, &cue, keep, 6, 6, false, 6005), "RC1 DENIED"));
    assert(!strcmp(remote_lease_command(&s, &cue, start, 6, 6, false, 6006), "RC1 READY"));
    remote_lease_poll(&s, &cue, 6, true, 6007);
    assert(!remote_lease_active(&s) && !visible);
    assert(!strcmp(remote_lease_command(&s, &cue, start, 6, 6, false, 6008), "RC1 READY"));
    assert(!strcmp(remote_lease_command(&s, &cue, stop, 6, 6, false, 6009), "RC1 STOPPED"));
    assert(!remote_lease_active(&s) && !visible);

    assert(!strcmp(remote_lease_command(&s, &cue, start, 6, 6, false, 7000), "RC1 READY"));
    for (uint32_t i = 1000; i < REMOTE_LEASE_MAX_MS; i += 1000)
        assert(!strcmp(remote_lease_command(&s, &cue, keep, 6, 6, false, 7000+i), "RC1 READY"));
    assert(!strcmp(remote_lease_command(&s, &cue, keep, 6, 6, false, 7000+REMOTE_LEASE_MAX_MS), "RC1 DENIED"));
    assert(!remote_lease_active(&s) && !visible);
}
