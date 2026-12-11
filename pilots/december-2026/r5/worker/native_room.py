"""Worker-side per-turn native Hermes jail; no bridge-side subprocess."""
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile

from room_ipc import SLUGS


class NativeRoomProfile:
    def __init__(self, release, root, policy, key):
        self.entry = Path(__file__).resolve().parent
        self.release, self.root = release, root
        self.policy, self.key = policy, key

    def __call__(self, agent, history, question, session):
        slug = SLUGS[agent]
        messages = [dict(role=role, content=value) for q, a in history
                    for role, value in (('user', q), ('assistant', a))]
        payload = json.dumps(dict(key=self.key, policy=self.policy, question=question,
                                  history=messages, session=session)).encode()
        with tempfile.TemporaryDirectory(prefix='ns-', dir=self.root) as ns:
            cmd = ['/usr/bin/unshare', '-Urmp', '--fork', '--kill-child', '/bin/bash',
                   str(self.entry/'room_jail.sh'), ns, str(self.release), str(self.entry), slug]
            with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, start_new_session=True,
                                  env={'PATH':'/usr/sbin:/usr/bin:/bin','LANG':'C.UTF-8'}) as proc:
                try:
                    result, _ = proc.communicate(payload, timeout=27)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.communicate()
                    raise ValueError('native room turn timed out') from None
                if proc.returncode or len(result) > 5000:
                    raise ValueError('native room turn failed')
        reply = json.loads(result)
        if not isinstance(reply, dict) or set(reply) != {'profile','session','history_count','tools','text'}:
            raise ValueError('native room malformed reply')
        return reply
