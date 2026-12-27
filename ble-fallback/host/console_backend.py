"""Single in-memory browser lease bound to one authenticated RC2 connection."""
from dataclasses import dataclass, field
from threading import Event
from time import monotonic


MOVES = {name.lower(): name.encode('ascii') for name in ('LEFT', 'RIGHT', 'UP', 'DOWN', 'HOME')}
IDLE_SECONDS = 2.0
MAX_SECONDS = 115.0


@dataclass
class Command:
    verb: bytes
    deadline: float
    done: Event = field(default_factory=Event)
    result: object = None


class ConsoleBackend:
    """HTTP never touches TLS. The TLS owner takes at most one pending action."""
    def __init__(self, control):
        self.control = control
        self.tab = None
        self.peer = None
        self.pending = None
        self.idle_at = self.end_at = 0.0

    def detach(self):
        """Called under the shared console lock before cancelling its socket."""
        self.tab = self.peer = None
        if self.pending is not None:
            req, self.pending = self.pending, None
            req.done.set()

    def expired(self):
        """Caller holds console lock; deadline covers queued and in-flight work."""
        if self.tab is None:
            return False
        limit = self.pending.deadline if self.pending is not None else self.idle_at
        return monotonic() >= min(limit, self.end_at)

    def complete(self, req, result):
        """Called only by the console owner under the lock following validation."""
        self.pending = None
        self.idle_at = monotonic() + IDLE_SECONDS
        req.result = result
        req.done.set()

    def start(self, tab):
        return self._request(tab, b'START', 2.0) is True

    def stop(self, tab):
        # Shutdown interrupts even a media body or motor request. Sending a
        # queued STOP would let an in-flight driver run to its normal deadline.
        # True acknowledges relay revocation only, not board mic shutdown.
        with self.control._console_lock:
            if self.tab == tab and self.peer is not None:
                self.control._drop_console_peer()
        return True

    # Called before the HTTP work lock to interrupt an in-flight action.
    interrupt = stop

    def media(self, tab):
        return self._request(tab, b'MEDIA', 3.0)

    def move(self, tab, direction):
        verb = MOVES.get(direction)
        return verb is not None and self._request(tab, verb, 5.7) is True

    def _request(self, tab, verb, timeout):
        c = self.control
        with c._console_lock:
            peer, offer = c._console_peer, c._console_offer
            if peer is None or not c.console_live(offer) or self.pending is not None:
                return None
            if self.expired():
                c._drop_console_peer()
                return None
            now = monotonic()
            if verb == b'START':
                if self.tab is not None:
                    return None
                self.tab, self.peer = tab, peer
                self.end_at = now + MAX_SECONDS
            elif self.tab != tab or self.peer is not peer:
                return None
            req = Command(verb, min(self.end_at, now + timeout))
            self.pending = req
        req.done.wait(max(0.0, req.deadline - monotonic()))
        with c._console_lock:
            if self.peer is not peer or self.tab != tab:
                return None
            if monotonic() >= req.deadline or not c.console_live(offer):
                c._drop_console_peer()
                return None
            return req.result
