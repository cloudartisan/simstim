"""Identity and origin policy for the separate browser console listener.

Designed for tailnet-only Tailscale Serve over a permission-restricted Linux
Unix socket, using the request shape in Tailscale 1.106.6 (30c547a20).
Candidate command, not a deployment instruction:
    tailscale serve --https=8443 unix:/run/simstim-console/browser.sock

Configure the real proxy UID, login and canonical HTTPS origin outside source
control. A shared UID is not a process boundary: every process able to connect
as that UID is trusted. Do not add a TCP backend or enable Funnel.
"""
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPMessage
import re
import socket
import struct
import sys


_UCRED = struct.Struct('=iII')  # Linux pid_t, uid_t, gid_t
_IDENTITY = 'tailscale-user-login'
_PROOF = 'x-simstim-csrf'
_GUARDED = frozenset({'host', 'x-forwarded-host', 'x-forwarded-proto', 'origin', _IDENTITY, _PROOF})
_BLOCKED = frozenset({'upgrade', 'tailscale-funnel-request'})
_HTTPS = 'https://'
_DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
_VISIBLE_VALUE = re.compile(r'[!-+\x2d-~]+')  # printable ASCII without comma or space


def _peer_uid(conn: socket.socket) -> int | None:
    if (sys.platform != 'linux' or not hasattr(socket, 'SO_PEERCRED')
            or not isinstance(conn, socket.socket) or conn.family != socket.AF_UNIX
            or conn.type != socket.SOCK_STREAM):
        return None
    try:
        pid, uid, _gid = _UCRED.unpack(
            conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _UCRED.size)
        )
    except (OSError, struct.error):
        return None
    return uid if pid > 0 and uid != 0xffffffff else None


def _guarded_headers(headers: HTTPMessage) -> dict[str, str] | None:
    if not isinstance(headers, HTTPMessage) or headers.defects:
        return None
    result = {}
    for name, value in headers.raw_items():
        key = name.lower()
        normalized = key.replace('_', '-')
        if normalized in _BLOCKED:
            return None
        if normalized not in _GUARDED:
            continue
        if key not in _GUARDED or key in result:
            return None
        result[key] = value
    return result


@dataclass(frozen=True)
class BrowserIngress:
    trusted_proxy_uid: int
    login: str = field(repr=False)
    https_origin: str

    def __post_init__(self) -> None:
        if type(self.trusted_proxy_uid) is not int or not 0 <= self.trusted_proxy_uid < 0xffffffff:
            raise ValueError('invalid trusted proxy UID')
        if not isinstance(self.login, str) or not _VISIBLE_VALUE.fullmatch(self.login):
            raise ValueError('invalid configured login')
        if not isinstance(self.https_origin, str) or not self.https_origin.startswith(_HTTPS):
            raise ValueError('expected a canonical HTTPS origin')
        host, colon, port = self.https_origin[len(_HTTPS):].partition(':')
        if colon and (not re.fullmatch(r'[1-9][0-9]{0,4}', port)
                      or int(port) > 65535 or port == '443'):
            raise ValueError('expected canonical non-default HTTPS port')
        labels = host.split('.')
        if (len(host) > 253 or len(labels) < 2
                or not all(_DNS_LABEL.fullmatch(label) for label in labels)
                or not labels[-1][0].isalpha()):
            raise ValueError('expected canonical HTTPS DNS host')

    def allows(self, conn: socket.socket, method: str, headers: HTTPMessage, *,
               verify_csrf: Callable[[str], bool] | None = None) -> bool:
        """Check the original method and intact headers on the accepted socket.

        The HTTP caller owns strict parsing/framing and must preserve duplicate
        headers, keep GET/HEAD read-only, and not honor method-override headers.
        A POST verifier must bind the supplied proof to the current authorized
        session/tab and intended scope. Only literal True passes; no verifier
        means no POST. True is not authorization to perform an action.
        """
        uid = _peer_uid(conn)
        if uid != self.trusted_proxy_uid:
            return False
        checked = _guarded_headers(headers)
        if (checked is None or checked.get(_IDENTITY) != self.login
                or checked.get('host') != 'localhost'
                or checked.get('x-forwarded-host') != self.https_origin[len(_HTTPS):]
                or checked.get('x-forwarded-proto') != 'https'):
            return False
        origin = checked.get('origin')
        if method in ('GET', 'HEAD'):
            return origin is None or origin == self.https_origin
        if method != 'POST' or origin != self.https_origin or verify_csrf is None:
            return False
        proof = checked.get(_PROOF)
        if not proof or len(proof) > 512 or not _VISIBLE_VALUE.fullmatch(proof):
            return False
        try:
            return verify_csrf(proof) is True
        except Exception:
            return False
