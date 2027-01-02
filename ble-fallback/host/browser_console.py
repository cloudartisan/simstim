"""Unix-only HTTP backend for the private RC2 browser console.

Deploy only behind the configured authenticated proxy in a trusted socket
parent directory. The socket is owner-only (a privileged proxy may connect).
"""
from base64 import b64encode
from hashlib import sha256
from http.client import HTTPMessage
from http import HTTPStatus
import os
import re
import secrets
import socket
import threading
from time import monotonic

from browser_ingress import BrowserIngress, _peer_uid

_MAX_HEADERS = 8192
_IO_SECONDS = 2.0
_MAX_CONNECTIONS = 8
_TAB_SECONDS = 900
_MAX_TABS = 64
_SENDER_IDLE = 5.0  # mirrors the firmware lease; backend independently owns expiry
_SENDER_MAX = 120.0
_FRAME_BYTES = 160 * 120 * 2
_MAX_PCM_BYTES = 25600  # RC2_AUDIO_MAX in firmware
_MOVES = frozenset({'up', 'down', 'left', 'right', 'home'})
_REQUEST = re.compile(rb'([A-Z]{1,16}) (/[^\x00-\x20\x7f-\xff]*) HTTP/1\.1')
_FIELD = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):[ \t]*([\x20-\x7e]*)")

_PAGE = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="simstim-csrf" content="{proof}">
<title>SIMSTIM console</title></head>
<body><main>
<h1>SIMSTIM console</h1>
<p id="status" role="status">Not streaming in this tab</p>
<p><button type="button" id="start" disabled>Start</button>
<button type="button" id="stop" disabled>Stop</button></p>
<canvas width="160" height="120" aria-label="Live SIMSTIM camera"></canvas>
<p aria-label="Pan and tilt">
<button type="button" data-move="left" aria-label="Pan left" disabled>←</button>
<button type="button" data-move="up" aria-label="Tilt up" disabled>↑</button>
<button type="button" data-move="down" aria-label="Tilt down" disabled>↓</button>
<button type="button" data-move="right" aria-label="Pan right" disabled>→</button>
<button type="button" data-move="home" disabled>Home</button>
</p>
<p><a href="/">Reload console</a> for a new session.</p>
</main><script>{script}</script></body></html>
'''

_SCRIPT = '''
(() => {
  'use strict';
  const size = 160 * 120 * 2;
  const maxPCM = 25600, rate = 16000, deadline = 7000, prebuffer = 0.4;
  const start = document.querySelector('#start');
  const stop = document.querySelector('#stop');
  const status = document.querySelector('#status');
  const ctx = document.querySelector('canvas').getContext('2d');
  const moves = document.querySelectorAll('[data-move]');
  const meta = document.querySelector('meta[name="simstim-csrf"]');
  let proof = meta.content, current = null;
  meta.remove();

  const currentRun = run => current === run && !document.hidden;
  function post(action, signal, keepalive = false) {
    return fetch('/api/' + action, {
      method: 'POST', headers: {'X-Simstim-CSRF': proof},
      mode: 'same-origin', credentials: 'omit', cache: 'no-store',
      redirect: 'error', signal, keepalive
    });
  }
  function clearSource(run, source) {
    source.onended = null;
    source.disconnect();
    source.buffer.getChannelData(0).fill(0);
    run.sources.delete(source);
  }
  function clearAudio(run) {
    run.sources.forEach(source => {
      source.stop();
      clearSource(run, source);
    });
    run.audioEnd = 0;
  }
  function finish(message) {
    const run = current;
    current = null; // fence queued continuations before clearing media
    start.disabled = stop.disabled = true;
    moves.forEach(button => { button.disabled = true; });
    if (run) {
      clearTimeout(run.poll);
      clearTimeout(run.openTimer);
      run.request?.abort();
      clearAudio(run);
      run.audio?.close().catch(() => {});
    }
    ctx?.clearRect(0, 0, 160, 120);
    status.textContent = message + ' — reload to start again.';
    if (proof) {
      // A keepalive POST can set the CSRF header; sendBeacon cannot.
      post('stop', undefined, true).catch(() => {});
      proof = null;
    }
  }
  async function request(run, action) {
    const controller = new AbortController();
    run.request = controller;
    const timer = setTimeout(() => controller.abort(), deadline);
    try {
      const response = await post(action, controller.signal);
      if (action !== 'media') {
        if (response.status !== 204) throw new Error('command refused');
        return;
      }
      const length = Number(response.headers.get('Content-Length'));
      if (response.status !== 200 || response.headers.get('Content-Type') !== 'application/octet-stream'
          || !Number.isInteger(length) || length < size || length > size + maxPCM || length % 2)
        throw new Error('bad media response');
      const bytes = await response.arrayBuffer();
      if (bytes.byteLength !== length) throw new Error('bad media length');
      return bytes;
    } finally {
      clearTimeout(timer);
      run.request = null;
    }
  }
  function present(run, packet) {
    const data = new DataView(packet);
    const image = ctx.createImageData(160, 120);
    for (let i = 0; i < size; i += 2) {
      const pixel = data.getUint16(i, false), offset = i * 2;
      const r = pixel >> 11, g = (pixel >> 5) & 63, b = pixel & 31;
      image.data[offset] = (r << 3) | (r >> 2);
      image.data[offset + 1] = (g << 2) | (g >> 4);
      image.data[offset + 2] = (b << 3) | (b >> 2);
      image.data[offset + 3] = 255;
    }
    ctx.putImageData(image, 0, 0);
    image.data.fill(0);
    const count = (data.byteLength - size) / 2;
    if (count) {
      const now = run.audio.currentTime;
      const when = run.audioEnd >= now && run.audioEnd > 0 ? run.audioEnd : now + prebuffer;
      if (when + count / rate - now > 1.25 || run.sources.size >= 24)
        throw new Error('live audio queue exceeded');
      const node = run.audio.createBufferSource();
      const buffer = run.audio.createBuffer(1, count, rate);
      const samples = buffer.getChannelData(0);
      for (let i = 0; i < count; i++) samples[i] = data.getInt16(size + 2 * i, true) / 32768;
      node.buffer = buffer;
      node.connect(run.audio.destination);
      node.onended = () => clearSource(run, node);
      node.start(when);
      run.sources.add(node);
      run.audioEnd = when + buffer.duration;
    }
  }
  async function pump(run) {
    if (!currentRun(run)) return;
    try {
      const direction = run.move;
      run.move = null;
      if (direction) {
        clearAudio(run);
        status.textContent = 'Moving — audio paused';
        await request(run, 'move/' + direction);
      }
      if (!currentRun(run)) return;
      const packet = await request(run, 'media');
      try {
        if (!currentRun(run)) return;
        present(run, packet);
        status.textContent = 'Live';
      } finally {
        new Uint8Array(packet).fill(0);
      }
      // Capture is running while the reply is in flight: request promptly
      // instead of waiting for each audio buffer to finish playing.
      run.poll = setTimeout(() => pump(run), 20);
    } catch (_) {
      if (current === run) finish('Connection or media failed; device mic off not confirmed');
    }
  }
  start.addEventListener('click', async () => {
    if (!proof || current || document.hidden) return;
    const run = {sources: new Set(), audioEnd: 0, move: null, live: false};
    current = run;
    start.disabled = true;
    stop.disabled = false;
    status.textContent = 'Starting';
    try {
      run.openTimer = setTimeout(() => finish('Audio unavailable; device mic off not confirmed'), deadline);
      run.audio = new AudioContext();
      await run.audio.resume();
      clearTimeout(run.openTimer);
      if (!currentRun(run)) return;
      if (run.audio.state !== 'running') throw new Error('audio unavailable');
      run.audio.addEventListener('statechange', () => {
        if (current === run && run.audio.state !== 'running')
          finish('Audio unavailable; device mic off not confirmed');
      });
      await request(run, 'start');
      if (!currentRun(run)) return;
      run.live = true;
      status.textContent = 'Live';
      moves.forEach(button => { button.disabled = false; });
      pump(run);
    } catch (_) {
      if (current === run) finish('Start failed; device mic off not confirmed');
    }
  });
  stop.addEventListener('click', () => finish('Browser media cleared; device mic off not confirmed'));
  moves.forEach(button => button.addEventListener('click', () => {
    if (current?.live && !document.hidden) current.move = button.dataset.move;
  }));
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && current) finish('Tab hidden; device mic off not confirmed');
  });
  window.addEventListener('pagehide', () => finish('Browser media cleared; device mic off not confirmed'));
  start.disabled = !ctx || typeof AudioContext === 'undefined';
})();
'''
_SCRIPT_HASH = b64encode(sha256(_SCRIPT.encode('utf-8')).digest()).decode('ascii')


def _request(conn):
    deadline = monotonic() + _IO_SECONDS
    wire = bytearray()
    while b'\r\n\r\n' not in wire:
        remaining = deadline - monotonic()
        if remaining <= 0 or len(wire) >= _MAX_HEADERS:
            return None
        conn.settimeout(remaining)
        chunk = conn.recv(min(4096, _MAX_HEADERS - len(wire)))
        if not chunk:
            return None
        wire.extend(chunk)
    header, _, extra = wire.partition(b'\r\n\r\n')
    if extra:  # no request body, pipelining, or upgrade
        return None
    line, *fields = header.split(b'\r\n')
    request = _REQUEST.fullmatch(line)
    if not request or len(fields) > 48:
        return None
    headers = HTTPMessage()
    for line in fields:
        field = _FIELD.fullmatch(line)
        if not field:
            return None
        name, value = (item.decode('ascii') for item in field.groups())
        headers[name] = value
    if (headers.get_all('Content-Length') not in (None, ['0'])
            or any(name in headers for name in ('Transfer-Encoding', 'Expect', 'Trailer'))):
        return None
    return *(item.decode('ascii') for item in request.groups()), headers


def _respond(conn, status, body=b'', kind='text/plain; charset=utf-8', *, head=False):
    csp = ("default-src 'none'; base-uri 'none'; form-action 'none'; "
           f"frame-ancestors 'none'; connect-src 'self'; script-src 'sha256-{_SCRIPT_HASH}'")
    headers = [
        f'HTTP/1.1 {status} {HTTPStatus(status).phrase}',
        f'Content-Type: {kind}', 'Connection: close',
        'Cache-Control: no-store, private, max-age=0',
        f'Content-Security-Policy: {csp}',
        'Referrer-Policy: same-origin', 'X-Content-Type-Options: nosniff',
        'X-Frame-Options: DENY', 'Cross-Origin-Resource-Policy: same-origin',
        'Cross-Origin-Opener-Policy: same-origin',
        'Permissions-Policy: camera=(), microphone=(), geolocation=(), display-capture=()',
    ]
    if status != 204:
        headers.append(f'Content-Length: {len(body)}')
    conn.settimeout(_IO_SECONDS)
    conn.sendall(('\r\n'.join(headers) + '\r\n\r\n').encode('ascii'))
    if body and not head:
        conn.sendall(body)


def _media_bytes(result):
    if type(result) is not tuple or len(result) != 2:
        return None
    frame, pcm = result
    if (type(frame) is not bytes or len(frame) != _FRAME_BYTES
            or type(pcm) is not bytes or len(pcm) > _MAX_PCM_BYTES or len(pcm) % 2):
        return None
    return frame + pcm


class BrowserConsole:
    """Backend is explicit. Its four methods must have bounded runtime.

    The backend must expire abandoned controller leases independently of HTTP.
    Stop revokes the tab before waiting for an in-flight backend call, and the
    calls themselves are serialized. A page proof authorizes at most one Start.
    """

    def __init__(self, path, policy: BrowserIngress, backend):
        self.path = os.fspath(path)
        if not isinstance(self.path, str) or not os.path.isabs(self.path) or '\0' in self.path:
            raise ValueError('expected an absolute filesystem Unix socket path')
        self.policy = policy
        self.backend = backend
        self._state = threading.Lock()
        self._work = threading.Lock()
        self._tabs = {}
        self._owner = None
        self._idle_at = self._end_at = 0.0
        self._released = threading.Event()
        self._released.set()
        self._slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        self._closed = threading.Event()
        self._listener = None
        self._thread = None
        self._inode = None

    def start(self):
        """Bind a new AF_UNIX socket; never replace an existing path."""
        if self._listener is not None or self._closed.is_set():
            raise RuntimeError('browser console already started or closed')
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(self.path)
            st = os.lstat(self.path)
            self._inode = st.st_dev, st.st_ino
            os.chmod(self.path, 0o600)
            listener.listen(_MAX_CONNECTIONS)
            listener.settimeout(0.2)
        except BaseException:
            listener.close()
            self._unlink()
            raise
        self._listener = listener
        self._thread = threading.Thread(target=self._accept, daemon=True, name='rc2-browser')
        self._thread.start()

    def _unlink(self):
        if self._inode is not None:
            try:
                st = os.lstat(self.path)
                if (st.st_dev, st.st_ino) == self._inode:
                    os.unlink(self.path)
            except FileNotFoundError:
                pass
            self._inode = None

    def close(self):
        """Close ingress and remove only the socket this instance created."""
        self._closed.set()
        if self._listener is not None:
            self._listener.close()
            self._thread.join()
        self._unlink()
        with self._state:
            owner = self._owner
        if owner is not None:
            self._stop(owner)
            self._released.wait()  # another handler may already own Stop
        with self._state:
            self._tabs.clear()

    def _accept(self):
        while not self._closed.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if (_peer_uid(conn) != self.policy.trusted_proxy_uid
                    or not self._slots.acquire(blocking=False)):
                conn.close()
                continue
            try:
                threading.Thread(target=self._handle, args=(conn,), daemon=True,
                                 name='rc2-http').start()
            except RuntimeError:
                conn.close()
                self._slots.release()

    def _mint(self):
        with self._state:
            now = monotonic()
            self._tabs = {tab: expiry for tab, expiry in self._tabs.items()
                          if now < expiry or tab == self._owner}
            if self._closed.is_set() or len(self._tabs) >= _MAX_TABS:
                return None
            proof = secrets.token_urlsafe(32)
            self._tabs[proof] = now + _TAB_SECONDS
            return proof

    def _current(self, tab):
        # Caller holds _state.
        return not self._closed.is_set() and monotonic() < self._tabs.get(tab, 0)

    def _proof_is_current(self, tab):
        with self._state:
            return self._current(tab)

    def _stop(self, tab):
        with self._state:
            if self._tabs.pop(tab, None) is None or self._owner != tab:
                return True
        interrupt = getattr(self.backend, 'interrupt', None)
        if interrupt is not None:
            # The real backend can revoke a pinned pair without waiting for
            # its TLS request. Final Stop remains serialised with Start.
            interrupt(tab)
        with self._work:
            return self._release_sender(tab)

    def _release_sender(self, tab):
        # Caller revoked the proof and holds _work. Only it may stop this sender.
        try:
            return self.backend.stop(tab) is True
        except Exception:
            return False
        finally:
            with self._state:
                self._owner = None
                self._released.set()

    def _retire_expired_sender(self):
        # Sole backend worker. Stop may already have revoked this proof.
        # This releases the HTTP-side reservation on subsequent activity;
        # with no traffic the backend must expire its own controller lease.
        with self._state:
            owner = self._owner
            if (owner is None or monotonic() < min(self._idle_at, self._end_at, self._tabs.get(owner, 0))
                    or self._tabs.pop(owner, None) is None):
                return
        self._release_sender(owner)

    def _dispatch(self, tab, target):
        if target == '/api/stop':
            return (204 if self._stop(tab) else 503), b''
        direction = target.removeprefix('/api/move/')
        if target not in ('/api/start', '/api/media') and not (
                target.startswith('/api/move/') and direction in _MOVES):
            return 404, b''
        if not self._work.acquire(blocking=False):
            return 409, b''
        try:
            self._retire_expired_sender()
            with self._state:
                if not self._current(tab):
                    return 403, b''
                if target == '/api/start':
                    if self._owner is not None:
                        return 409, b''
                    self._owner = tab
                    self._end_at = monotonic() + _SENDER_MAX
                    self._released.clear()
                elif self._owner != tab:
                    return 409, b''
            try:
                if target == '/api/start':
                    reply = (204, b'') if self.backend.start(tab) is True else None
                elif target == '/api/media':
                    body = _media_bytes(self.backend.media(tab))
                    reply = (200, body) if body is not None else None
                else:
                    reply = (204, b'') if self.backend.move(tab, direction) is True else None
            except Exception:
                reply = None
            with self._state:
                if not self._current(tab) or monotonic() >= self._end_at:
                    reply = None
                if reply is not None:
                    self._idle_at = monotonic() + _SENDER_IDLE
                # On a backend failure do not open a window for a new sender
                # operation before revoking this proof.
                finish = reply is None and self._tabs.pop(tab, None) is not None
            if finish:
                self._release_sender(tab)
            return (503, b'') if reply is None else reply
        finally:
            self._work.release()

    def _handle(self, conn):
        try:
            with conn:
                req = _request(conn)
                if req is None:
                    _respond(conn, 400)
                    return
                method, target, headers = req
                if not self.policy.allows(conn, method, headers, verify_csrf=self._proof_is_current):
                    _respond(conn, 403, head=(method == 'HEAD'))
                elif method == 'POST':
                    status, body = self._dispatch(headers['X-Simstim-CSRF'], target)
                    _respond(conn, status, body, 'application/octet-stream')
                elif target != '/':
                    _respond(conn, 404, head=(method == 'HEAD'))
                elif method == 'HEAD':
                    _respond(conn, 200, kind='text/html; charset=utf-8', head=True)
                else:
                    proof = self._mint()
                    if proof is None:
                        _respond(conn, 503)
                    else:
                        _respond(conn, 200, _PAGE.format(proof=proof, script=_SCRIPT).encode('utf-8'),
                                 'text/html; charset=utf-8')
        except OSError:
            pass
        finally:
            self._slots.release()
