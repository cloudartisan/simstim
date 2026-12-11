"""One bounded request per private, systemd-owned Unix connection."""
import json
import os
import re
import socket
import struct
import time
from uuid import uuid4

SLUGS = {'wintermute': 'default', 'flatline': 'flatline'}
REQUEST, REPLY = 13000, 5000
SOCKET = '/run/simstim-room/turn.sock'


def peer(sock):
    return struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))


def send(sock, value, limit):
    data = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode('ascii')
    if not 0 < len(data) <= limit:
        raise ValueError('room IPC frame size')
    sock.sendall(struct.pack('!I', len(data)) + data)
    sock.shutdown(socket.SHUT_WR)


def receive(sock, limit, seconds):
    end = time.monotonic() + seconds
    def read(n):
        chunks = bytearray()
        while len(chunks) < n:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError('room IPC deadline')
            sock.settimeout(left)
            data = sock.recv(n - len(chunks))
            if not data:
                break
            chunks.extend(data)
        return chunks
    header = read(4)
    if len(header) != 4:
        raise ValueError('room IPC missing header')
    length, = struct.unpack('!I', header)
    if not 0 < length <= limit:
        raise ValueError('room IPC frame size')
    data = read(length)
    if len(data) != length or read(1):
        raise ValueError('room IPC incomplete or trailing frame')
    return json.loads(data)


def valid_text(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()


def serve_one(sock, identity, answer):
    try:
        if peer(sock)[1:] != identity:
            return False
        req = receive(sock, REQUEST, 1)
        if not isinstance(req, dict) or set(req) != {'agent','question','history','session'}:
            return False
        agent, history, q, session = (req[k] for k in ('agent','history','question','session'))
        if (not isinstance(agent, str) or agent not in SLUGS or not valid_text(q, 500)
                or not isinstance(session, str) or not re.fullmatch('[a-f0-9]{32}', session)
                or not isinstance(history, list) or len(history) > 4
                or any(not isinstance(h, list) or len(h) != 2 or not valid_text(h[0], 500)
                       or not valid_text(h[1], 250) for h in history)):
            return False
        sock.settimeout(1)
        send(sock, answer(agent, history, q, session), REPLY)
        return True
    except (OSError, ValueError, RecursionError, UnicodeError):
        return False


class Client:
    def __init__(self, path=SOCKET, *, server_pid=1, server_uid=0):
        self.path = os.fspath(path)
        self.server = (server_pid, server_uid)
        self.reset()

    def reset(self):
        self.sessions = {agent: uuid4().hex for agent in SLUGS}
        self.last_receipt = None

    def __call__(self, agent, history, question):
        self.last_receipt = None
        session = self.sessions[agent]
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(1)
                sock.connect(self.path)
                if peer(sock)[:2] != self.server:
                    raise ValueError('unexpected room IPC listener')
                send(sock, dict(agent=agent, history=history, question=question, session=session), REQUEST)
                reply = receive(sock, REPLY, 29)
            expected = dict(profile=SLUGS[agent], session=session, history_count=2*len(history), tools=0)
            if (not isinstance(reply, dict) or set(reply) != set(expected) | {'text'}
                    or any(type(reply[k]) is not type(v) or reply[k] != v for k, v in expected.items())
                    or not isinstance(reply['text'], str) or not reply['text'].strip()):
                raise ValueError('room IPC invalid receipt')
        except (OSError, ValueError, RecursionError):
            self.reset()
            raise ValueError('private room worker unavailable or invalid') from None
        self.last_receipt = expected
        return reply['text']
