"""Socket-activated local inference only. No hardware, speech or history storage."""
from http.client import HTTPConnection
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time

from native_room import NativeRoomProfile
from room_ipc import serve_one
from room_voice import POLICY


HOST, PORT = '127.0.0.1', 18765

def ready(proc):
    until = time.monotonic() + 45
    while proc.poll() is None and time.monotonic() < until:
        con = HTTPConnection(HOST, PORT, timeout=1)
        try:
            con.request('GET', '/health')
            if con.getresponse().status == 200:
                return
        except OSError:
            pass
        finally:
            con.close()
        time.sleep(.25)
    raise ValueError('private model failed readiness')


def main(release, bridge_uid, bridge_gid):
    if int(os.environ.get('LISTEN_PID', '0')) != os.getpid() or os.environ.get('LISTEN_FDS') != '1':
        raise ValueError('room listener must be provided by systemd')
    with socket.socket(fileno=3) as listener, tempfile.TemporaryDirectory(prefix='room-', dir='/tmp') as d:
        if (listener.family != socket.AF_UNIX or listener.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
                or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
            raise ValueError('invalid room listener')
        listener.set_inheritable(False)
        listener.settimeout(.5)
        # Verify no external route and no host loopback listener before spawning the model.
        with socket.socket(socket.AF_INET) as probe:
            probe.settimeout(.25)
            try:
                probe.connect(('192.0.2.1', 9))
            except OSError as exc:
                import errno
                if exc.errno != errno.ENETUNREACH:
                    raise ValueError('expected isolated model network') from None
            else:
                raise ValueError('unexpected model egress')
            probe.bind((HOST, PORT))
        root = Path(d)
        key = secrets.token_hex(32)
        credential = root/'key'
        credential.write_text(key+'\n')
        proc = subprocess.Popen([str(release/'llama/llama-server'), '--host', HOST, '--port', str(PORT),
                                 '--no-webui', '--log-disable', '--api-key-file', str(credential),
                                 '-ngl', '0', '--parallel', '1', '-c', '2048', '-t', '3', '-tb', '3',
                                 '-m', str(release/'gemma.gguf'), '--alias', 'room-local'],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env={'HOME':'/nonexistent','PATH':'/usr/bin','LANG':'C.UTF-8','OMP_NUM_THREADS':'2','OPENBLAS_NUM_THREADS':'1'})
        try:
            ready(proc)
            credential.unlink()
            print('room-worker ready: private loopback; dedicated local model', flush=True)
            answer = NativeRoomProfile(release, root, POLICY, key)
            while proc.poll() is None:
                try:
                    sock, _ = listener.accept()
                except TimeoutError:
                    continue
                with sock:
                    serve_one(sock, (bridge_uid, bridge_gid), answer)
            raise ValueError('private model exited')
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

if __name__ == '__main__':
    try:
        main(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]))
    except (OSError, ValueError, RecursionError) as exc:
        print(f'room-worker closed ({type(exc).__name__})', file=sys.stderr)
        sys.exit(1)
