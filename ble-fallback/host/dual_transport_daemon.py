"""Same-process SIMSTIM Wi-Fi and BlueZ BLE fallback host.

The listener is intentionally not a systemd unit: the parent owns cutover.
The existing Control, PSK, operator socket, and ELF pin are reused unchanged.
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import ipaddress
import json
import os
import re
import select
import signal
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
import sys
sys.path.insert(0, str(PROJECT / "wireless-control"))
sys.path.insert(0, str(PROJECT / "tools"))
import service
import look_room
import bluez_gatt
from browser_console import BrowserConsole
from browser_ingress import BrowserIngress
from console_backend import ConsoleBackend

WIFI_BIND = service.BIND
WIFI_PORT = service.PORT
ADAPTER = "/org/bluez/hci0"


def abort_socket(raw):
    """Wake a TCP/TLS owner without changing its Python SSL wrapper."""
    try:
        raw.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class SharedControl(service.Control):
    """Existing operator protocol plus bounded local transport diagnostics."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._owner_lock = threading.Lock()
        self._owner = None
        self._transport_local = threading.local()
        self.generation = 0
        self.wifi_accept_enabled = True
        self.wifi_accept_event = threading.Event()
        self.wifi_accept_event.set()
        self._wifi_resume_timer = None
        self.console_enabled = False
        self._console_lock = threading.Lock()
        self._console_offer = None
        self._console_peer = None
        self.browser_backend = ConsoleBackend(self)
        self._primary_busy = 0
        self.diagnostics = {"ble_mtu": 23, "ble_fragment_limit": bluez_gatt.payload_limit_for_mtu(23),
                            "ble_last_error": None, "reconnect_backoff_s": 1}

    def set_transport(self, transport: str):
        if transport not in {"wifi", "ble"}:
            raise ValueError("invalid transport")
        self._transport_local.name = transport

    def session(self, stream):
        # One Control session at a time, regardless of transport. The adapter
        # sets thread-local transport immediately before the existing protocol.
        if not self._owner_lock.acquire(blocking=False):
            raise service.WirelessError("another authenticated transport owns Control")
        try:
            self.generation += 1
            self._owner = getattr(self._transport_local, "name", "wifi")
            super().session(stream)
        finally:
            self.retire_console()
            self._owner = None
            self._owner_lock.release()

    def _consume_startup_preface(self, stream, raw):
        if not raw.startswith(b'RC2 OFFER'):
            return False
        if self.console_enabled and getattr(self._transport_local, 'name', None) == 'wifi':
            match = re.fullmatch(rb'RC2 OFFER ([0-9a-f]{32})\n', raw)
            with self._console_lock:
                if match is None or self._console_offer is not None:
                    self._console_offer = False  # Bad optional preface disables only RC2.
                else:
                    self._console_offer = (self.generation, stream, match[1])
        return True

    def retire_console(self):
        with self._console_lock:
            self._console_offer = None
            self._drop_console_peer()

    def _drop_console_peer(self):
        peer, self._console_peer = self._console_peer, None
        self.browser_backend.detach()
        if peer is not None:
            abort_socket(peer)

    @contextmanager
    def _primary_transaction(self):
        if not self.console_enabled or self._owner != 'wifi':
            yield
            return
        # While the primary owner handles framed/local work it cannot reliably
        # observe TLS EOF. Retire, don't pause, any console lease before that
        # work begins; never peek/read from the owner's TLS stream.
        with self._console_lock:
            self._primary_busy += 1
            self._drop_console_peer()
        try:
            yield
        finally:
            with self._console_lock:
                self._primary_busy -= 1

    def console_live(self, offer):
        if not (offer and self.console_enabled and self.wifi_accept_enabled and not self._primary_busy
                and self.connected and self._owner == 'wifi'
                and self.expected is not None and self.device_id == self.expected
                and offer[0] == self.generation and offer[1] is self.current):
            return False
        # Reject a known TCP FIN/reset even before the primary TLS owner wakes.
        # A successful poll here is not proof of liveness; only the owner may
        # process TLS records. Legacy blocking work retires RC2 before entry.
        fd = offer[1].sock.fileno()
        if fd < 0:
            return False
        poll = select.poll()
        poll.register(fd, select.POLLRDHUP)
        return not poll.poll(0)

    def status(self):
        result = super().status()
        authenticated = self.connected
        result["transport"] = (self._owner or "disconnected") if authenticated else "disconnected"
        result["generation"] = self.generation
        result["diagnostics"] = dict(self.diagnostics)
        bridge = getattr(getattr(self, "_ble_owner", None), "bridge", None)
        if bridge is not None:
            result["diagnostics"].update(bridge.safe_diagnostics())
        return result

    def _resume_wifi(self):
        self._wifi_resume_timer = None
        self.wifi_accept_enabled = True
        self.wifi_accept_event.set()

    def _submit(self, command, timeout=None):
        if command == "wifi-suspend" or command.startswith("wifi-suspend "):
            fields = command.split()
            if len(fields) > 2:
                raise service.WirelessError("usage: wifi-suspend [seconds]")
            duration = float(fields[1]) if len(fields) == 2 else None
            if duration is not None and not 0.1 <= duration <= 3600:
                raise service.WirelessError("wifi-suspend duration must be 0.1..3600 seconds")
            self.wifi_accept_enabled = False
            self.wifi_accept_event.clear()
            self.retire_console()
            timer = self._wifi_resume_timer
            if timer is not None:
                timer.cancel()
            if duration is not None:
                self._wifi_resume_timer = threading.Timer(duration, self._resume_wifi)
                self._wifi_resume_timer.daemon = True
                self._wifi_resume_timer.start()
            # Retire only this process's authenticated Wi-Fi stream. No route,
            # interface, NetworkManager, or systemd network state is touched.
            if self._owner == "wifi":
                current = self.current
                if current is not None:
                    current.close()
            return {"ok": True, "wifi_accept": "suspended", "scope": "this process listener only",
                    "restore_after_s": duration}
        if command == "wifi-resume":
            self._resume_wifi()
            return {"ok": True, "wifi_accept": "enabled", "scope": "this process listener only"}
        if command == "diagnostics":
            diagnostics = dict(self.diagnostics)
            bridge = getattr(getattr(self, "_ble_owner", None), "bridge", None)
            if bridge is not None:
                diagnostics.update(bridge.safe_diagnostics())
            return {"owner": self._owner, "generation": self.generation,
                    "wifi_accept": "enabled" if self.wifi_accept_enabled else "suspended",
                    "diagnostics": diagnostics}
        if timeout is None:
            timeout = service.OPERATION_TIMEOUTS.get(command, 35) if self._owner == "ble" else 35
        return super()._submit(command, timeout)


def make_wifi_listener(port=None, *, bind=None):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((WIFI_BIND if bind is None else bind, WIFI_PORT if port is None else port))
    listener.listen(4)
    listener.settimeout(.25)
    return listener


def accept_wifi(control: SharedControl, listener, tls):
    while True:
        if not control.wifi_accept_event.wait(timeout=.25):
            continue
        try:
            peer, _ = listener.accept()
        except socket.timeout:
            continue
        if not control.wifi_accept_enabled:
            peer.close()
            continue
        threading.Thread(target=wifi_session, args=(control, tls, peer), daemon=True,
                         name="simstim-wifi-session").start()


def wifi_session(control, tls, peer):
    stream = None
    try:
        peer.settimeout(5)
        stream = tls.wrap(peer)
        if hasattr(control, "set_transport"):
            control.set_transport("wifi")
        control.session(stream)
    except (service.WirelessError, OSError, ValueError, TimeoutError) as exc:
        print(f"wireless-control: wifi peer closed ({type(exc).__name__})", file=sys.stderr, flush=True)
    finally:
        try:
            (stream or peer).close()
        except OSError:
            pass


def console_session(control, tls, peer):
    """One PSK-authenticated secondary stream. It cannot use the primary queue."""
    with peer, peer.dup() as cancel:
        _console_session(control, tls, peer, cancel)


def _console_session(control, tls, peer, cancel):
    stream = None
    try:
        stream = tls.wrap(peer)
        stream.write_stall_timeout = 1
        match = re.fullmatch(rb'RC2 PAIR ([0-9a-f]{32})\n', stream.readline(limit=48, timeout=2))
        with control._console_lock:
            offer = control._console_offer
            if (match is None or control._console_peer is not None or not control.console_live(offer)
                    or not hmac.compare_digest(match[1], offer[2])):
                return
            control._console_peer = cancel
        stream.write(b'RC2 PAIRED\n')
        while stream.readline(limit=16, timeout=3) == b'RC2 POLL\n':
            backend = control.browser_backend
            with control._console_lock:
                if (control._console_peer is not cancel or not control.console_live(offer)
                        or backend.expired()):
                    return
                request = backend.pending
            if request is None:
                stream.write(b'RC2 IDLE\n')
                continue
            result = _console_exchange(stream, request)
            with control._console_lock:
                if (control._console_peer is not cancel or not control.console_live(offer)
                        or backend.pending is not request or backend.expired()):
                    return
                backend.complete(request, result)
    except (OSError, ValueError, service.WirelessError):
        pass
    finally:
        if stream is not None:
            with control._console_lock:
                if control._console_peer is cancel:
                    control._drop_console_peer()
        (stream or peer).close()


def _console_exchange(stream, request):
    stream.command_deadline = request.deadline
    try:
        stream.write(b'RC2 ' + request.verb + b'\n')
        line = stream.readline(limit=40, deadline=request.deadline)
        if request.verb != b'MEDIA':
            if line != b'RC2 OK\n':
                raise service.WirelessError('invalid RC2 receipt')
            return True
        match = re.fullmatch(rb'RC2 DATA 38400 ([1-9][0-9]{0,4})\n', line)
        if match is None or not 2 <= (audio := int(match[1])) <= 25600 or audio % 2:
            raise service.WirelessError('invalid RC2 media header')
        remaining = request.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('RC2 body exceeded deadline')
        data = stream.read_exact(38400 + audio, timeout=remaining)
        return bytes(data[:38400]), bytes(data[38400:])
    finally:
        stream.command_deadline = None


def console_bind_address(value):
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        raise ValueError('RC2 bind requires a literal IPv4 address') from None
    lan = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')
    if not address.is_loopback and not any(address in ipaddress.IPv4Network(n) for n in lan):
        raise ValueError('RC2 bind requires a private LAN or isolated loopback address')
    return str(address)


class ConsoleListener:
    """One accept/handshake worker; own accepted sockets until teardown."""
    def __init__(self, control, tls, port, *, bind='127.0.0.1'):
        self.control = control
        self.tls = tls
        self.listener = make_wifi_listener(port, bind=console_bind_address(bind))
        self.address = self.listener.getsockname()
        self.stopping = threading.Event()
        self.accepted = threading.Event()
        self.lock = threading.Lock()
        self.peer = None
        self.thread = threading.Thread(target=self._run, daemon=True, name='simstim-console')
        self.thread.start()

    def _run(self):
        while not self.stopping.is_set():
            try:
                peer, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with peer:
                try:
                    with peer.dup() as cancel:
                        with self.lock:
                            if self.stopping.is_set():
                                return
                            self.peer = cancel
                            self.accepted.set()
                        try:
                            _console_session(self.control, self.tls, peer, cancel)
                        finally:
                            with self.lock:
                                self.peer = None
                                self.accepted.clear()
                except OSError:
                    continue

    def stop(self):
        self.stopping.set()
        self.listener.close()
        with self.lock:
            if self.peer is not None:
                abort_socket(self.peer)
        self.thread.join(2)
        if self.thread.is_alive():
            raise RuntimeError('RC2 listener did not stop')


async def serve(adapter: str, *, key_path: Path, operator_path: Path, state_path: Path | None,
                wifi_enabled=True, console_port=None, browser_socket=None):
    elf_path = service.release_elf_path()
    expected = os.environ.get("SIMSTIM_ELF_SHA256", "") or None
    key = service.load_key(key_path)
    control = SharedControl(state_path)
    browser = None
    if browser_socket is not None:
        if console_port is None:
            raise service.WirelessError('browser requires an explicit RC2 port')
        try:
            policy = BrowserIngress(int(os.environ['SIMSTIM_BROWSER_PROXY_UID']),
                                    os.environ['SIMSTIM_BROWSER_LOGIN'],
                                    os.environ['SIMSTIM_BROWSER_ORIGIN'])
        except (KeyError, ValueError):
            raise service.WirelessError('invalid or missing browser ingress policy') from None
        browser = BrowserConsole(browser_socket, policy, control.browser_backend)
    control.room = service.room_voice.configured_room()
    if control.room is not None:
        if not expected:
            raise service.WirelessError('room voice requires an exact configured ELF pin')
        expected = look_room.verify_board_elf(elf_path, expected)
    if console_port is not None:
        if not wifi_enabled or not 1 <= console_port <= 65535 or console_port == WIFI_PORT:
            raise service.WirelessError('console requires Wi-Fi and a distinct TCP port')
        console_bind = console_bind_address(os.environ.get('SIMSTIM_CONSOLE_BIND', '127.0.0.1'))
        if not expected:
            raise service.WirelessError('console requires an exact configured ELF pin')
        expected = look_room.verify_board_elf(elf_path, expected)
        control.console_enabled = True
    # Match the incumbent media warm-up when room voice is enabled.
    if control.room is not None:
        control.voice = control.room.recognise.__self__.wintermute
    control.elf_path = elf_path
    control.expected = expected
    tls = service.OpenSSLPSK(key, service.IDENTITY)
    control.startup_pin = expected
    control.diagnostics["elf_pin"] = expected
    operator = threading.Thread(target=service.run_operator,
        args=(control, operator_path), daemon=True, name="simstim-operator")
    operator.start()
    listener = make_wifi_listener() if wifi_enabled else None
    workers = []
    if listener is not None:
        workers.append(threading.Thread(target=accept_wifi, args=(control, listener, tls),
                                        daemon=True, name="simstim-wifi-accept"))
        workers[-1].start()
    from dbus_next import BusType
    from dbus_next.aio import MessageBus
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)
    objects = None
    ad_exported = False
    ad_registered = False
    app_registered = False
    disconnect_handler = None
    console_listener = None
    ad_path = "/org/portable/device_gateway/advertisement0"
    try:
        if console_port is not None:
            console_tls = service.OpenSSLPSK(key, service.IDENTITY + '-rc2')
            console_listener = ConsoleListener(control, console_tls, console_port, bind=console_bind)
        if browser is not None:
            browser.start()
        objects, owner, up_q, down_q, notify_worker = bluez_gatt.create_application(control=control, tls=tls)
        control._ble_owner = owner
        disconnect_handler = await bluez_gatt.install_disconnect_watcher(bus, owner, owner.bridge)
        advertisement = bluez_gatt.create_advertisement()
        bus.export(ad_path, advertisement)
        ad_exported = True
        await bluez_gatt.register_advertisement(bus, adapter, advertisement)
        ad_registered = True
        await bluez_gatt.register_application(bus, adapter, objects)
        app_registered = True
        notifier = asyncio.create_task(notify_worker())
        try:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=1)
                except asyncio.TimeoutError:
                    pass
                if control._owner is None:
                    if owner.bridge.last_failed is not None:
                        control.diagnostics["ble_last_failed"] = dict(owner.bridge.last_failed)
                        control.diagnostics["ble_last_error"] = owner.bridge.last_failed["first_cause"]
                    control.diagnostics["reconnect_backoff_s"] = owner.backoff_s
        finally:
            notifier.cancel()
            await asyncio.gather(notifier, return_exceptions=True)
    finally:
        if console_listener is not None:
            control.console_enabled = False
            control.retire_console()
            console_listener.stop()
        if browser is not None:
            browser.close()
        bluez_gatt.remove_disconnect_watcher(bus, disconnect_handler)
        if app_registered:
            await bluez_gatt.unregister_application(bus, adapter, objects)
        elif objects:
            for path in objects:
                bus.unexport(path)
        if ad_registered:
            await bluez_gatt.unregister_advertisement(bus, adapter, ad_path)
        if ad_exported:
            bus.unexport(ad_path)
        bus.disconnect()
        if listener:
            listener.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", default=ADAPTER)
    parser.add_argument("--key", type=Path, default=service.KEYFILE)
    parser.add_argument("--operator-socket", type=Path, default=service.OPSOCK)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--no-wifi-listener", action="store_true")
    parser.add_argument("--console-port", type=int, help="opt into the RC2 device link")
    parser.add_argument("--browser-socket", type=Path, help="opt into private Unix HTTPS-proxy ingress")
    args = parser.parse_args()
    asyncio.run(serve(args.adapter, key_path=args.key, operator_path=args.operator_socket,
                      state_path=args.state, wifi_enabled=not args.no_wifi_listener,
                      console_port=args.console_port, browser_socket=args.browser_socket))

if __name__ == "__main__":
    main()
