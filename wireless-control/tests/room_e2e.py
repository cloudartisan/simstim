"""Offline hardware-free acceptance. Only state/PCM statistics leave this process."""
from pathlib import Path
import array, json, os, socket, ssl, struct, subprocess, sys, threading, time, zlib
root = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(root/'ble-fallback/host'), str(root/'wireless-control')]
import dual_transport_daemon as daemon
import service
from room_voice import LocalSpeech, LocalRoomProfile, Room

HOME = Path.home()

def say(text):
    return subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i',f'flite=text={text}:voice=slt',
                           '-ar','16000','-ac','1','-f','s16le','pipe:1'],check=True,capture_output=True,timeout=5).stdout

def main():
    backend = LocalSpeech(HOME/'Projects/simstim/voice-lab/.models/vosk-model-small-en-us-0.15',HOME/'.local/share/simstim/voice')
    profiles = {name:(root/'wireless-control/room-profiles'/f'{name}.txt').read_text() for name in ('wintermute','flatline')}
    endpoint = LocalRoomProfile(int(os.environ.get('ROOM_TEST_PORT','19176')), profiles)
    routed = []; answers = []; stt = []
    def recognise(data):
        result = backend.recognise(data); stt.append(result); return result
    def generate(agent, history, question):
        routed.append((agent,len(history)))
        result = endpoint(agent,history,question); answers.append(result); return result
    c = daemon.SharedControl(); c.expected='a'*64; c.room=Room(recognise,generate,backend.speak)
    key=os.urandom(32); a,b=socket.socketpair()
    tls=service.OpenSSLPSK(key,service.IDENTITY)
    client=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.check_hostname=False; client.verify_mode=ssl.CERT_NONE
    client.minimum_version=client.maximum_version=ssl.TLSVersion.TLSv1_2
    client.set_ciphers('PSK-AES128-GCM-SHA256'); client.set_psk_client_callback(lambda hint: (service.IDENTITY,key))
    thread=threading.Thread(target=daemon.wifi_session,args=(c,tls,a),daemon=True); thread.start()
    b.settimeout(40)
    with client.wrap_socket(b) as conn:
        dev=service.TLSStream(conn)
        dev.write(f'SIMSTIM_STANDALONE sha256={c.expected} uptime_s=1 board_ready=1\n'.encode())
        def turn(i, pcm, expected, semantics=None, cancel=False):
            ident=f'{i:08x}'
            trace=[]
            def read_op():
                line=dev.readline(timeout=39).decode().split()
                assert line[1]==ident, line[:2]
                trace.append(line[0]); return line
            dev.write(f'ROOM_BEGIN {ident}\n'.encode())
            if i==99:
                assert read_op()[0]=='ROOM_DENY'; return
            assert read_op()[0]=='ROOM_GRANT'
            if pcm is None:
                dev.write(f'ROOM_ABORT {ident}\n'.encode()); print(json.dumps(dict(case=i,states=trace+['ROOM_ABORT']))); return
            dev.write(f'ROOM_PCM {ident} {len(pcm)} {zlib.crc32(pcm):08x}\n'.encode()); dev.write(pcm)
            first=read_op()
            if expected in ('AGAIN','STOP','QUIET'):
                assert first[0]=='ROOM_'+expected, (i,first,stt[-1]); print(json.dumps(dict(case=i,states=trace))); return
            if first[0]=='ROOM_WORK':
                assert first[2]==expected, (i,first,stt[-1]); first=read_op()
            assert first==['ROOM_SAY',ident,expected],(i,first,stt[-1])
            if cancel:
                dev.write(f'ROOM_ABORT {ident}\n'.encode()); print(json.dumps(dict(case=i,states=trace+['ROOM_ABORT']))); return
            dev.write(f'ROOM_READY {ident}\n'.encode())
            n,crc=struct.unpack('<II',dev.read_exact(8,4)); data=dev.read_exact(n,6)
            decoded=array.array('h'); decoded.frombytes(data)
            if sys.byteorder!='little': decoded.byteswap()
            assert zlib.crc32(data)==crc and 1600 < len(decoded) <= 160000 and max(decoded)>1000
            if semantics is not None:
                recognised=backend.recognise(data)
                assert any(w in answers[-1].lower() for w in semantics),(i,answers[-1])
                heard=recognised.split()
                assert any(w in recognised or (w=='four' and 'for' in heard) or (w=='eight' and 'ate' in heard) for w in semantics),(i,recognised)
            dev.write(f'ROOM_PLAYED {ident}\n'.encode()); trace+=['ROOM_READY','PCM_S16LE','ROOM_PLAYED']
            print(json.dumps(dict(case=i,agent=expected,states=trace,samples=len(decoded),peak=max(decoded),crc=f'{crc:08x}')),flush=True)
        turn(1,say('What color is the sky'),'wintermute',('blue',))
        turn(2,say('Dixie what is two plus two'),'flatline',('four',))
        turn(3,say('What number did you say'),'flatline',('four',))
        turn(4,say('Stop listening'),'STOP')
        turn(5,say('How can I verify a source'),'flatline',('source','credib','check','author','evidence'))
        turn(6,say('Hey Wintermute'),'AGAIN')
        turn(7,say('What shape is a ball'),'wintermute',('sphere','round'))
        turn(8,None,None)
        turn(9,say('What is ice'),'wintermute',cancel=True)
        # Replay of an already consumed ID must never grant another capture.
        dev.write(b'ROOM_BEGIN 00000001\n'); assert dev.readline(timeout=5)==b'ROOM_DENY 00000001\n'
        assert routed==[('wintermute',0),('flatline',1),('flatline',2),('flatline',0),('wintermute',1),('wintermute',2)],routed
        print(json.dumps(dict(replay='denied',profile_history=routed,synthetic_only=True)))
    thread.join(3)
    assert not thread.is_alive() and not c.room.history and c.room.foreground is None

if __name__=='__main__': main()
