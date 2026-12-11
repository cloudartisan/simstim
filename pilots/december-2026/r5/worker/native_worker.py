"""Entrypoint only inside native_sandbox.sh. JSON over inherited pipes only."""
import json
import logging
import os
from pathlib import Path
import resource
import shutil
import sys


def main():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Keep one dedicated result fd; native stdout/stderr cannot emit room data.
    out = os.fdopen(os.dup(1), 'w')
    with open('/dev/null', 'wb') as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    logging.disable(logging.CRITICAL)
    sys.path[:0] = ['/core', '/deps']
    import hermes_bootstrap
    from hermes_cli.profiles import get_active_profile_name, resolve_profile_env
    slug = sys.argv[1]
    if slug not in ('default', 'flatline'):
        raise ValueError('profile denied')
    expected = Path('/home/room/.hermes')
    if slug == 'flatline':
        expected /= 'profiles/flatline'
    selected = Path(resolve_profile_env(slug))
    if selected != expected:
        raise ValueError('native resolution mismatch')
    os.environ['HERMES_HOME'] = str(selected)
    if get_active_profile_name() != slug:
        raise ValueError('native active profile mismatch')
    os.chdir('/work')
    if (list(Path('/home').iterdir()) != [Path('/home/room')] or Path('/run').exists()
            or Path('/proc').exists() or shutil.which('sh') or shutil.which('git')
            or os.environ.get('PATH') != '/empty'):
        raise ValueError('non-room filesystem or tool surface')
    try:
        (selected/'write-probe').touch()
    except OSError as exc:
        if exc.errno != 30:  # EROFS
            raise
    else:
        raise ValueError('writable home')
    if set(p.name for p in selected.iterdir()) - {'SOUL.md', 'config.yaml', 'profiles', 'sessions', 'cron', 'logs', 'memories',
                                                      'pairing', 'hooks', 'image_cache', 'audio_cache', 'skills'}:
        raise ValueError('unexpected profile files')
    turn = json.loads(sys.stdin.buffer.read(14000))
    identity = (selected/'SOUL.md').read_text()
    import hermes_logging
    # Native default opens disk handlers before a turn; room logging stays closed.
    hermes_logging.setup_logging = lambda *args, **kwargs: None
    from run_agent import AIAgent
    # Hermes supports an explicit small context on its local OpenAI-compatible LM Studio wire mode.
    agent = AIAgent(model='room-local', provider='lmstudio', api_mode='chat_completions',
                    base_url='http://127.0.0.1:18765/v1', api_key=turn['key'],
                    max_iterations=1, enabled_toolsets=[], quiet_mode=True, max_tokens=58,
                    skip_context_files=True, skip_memory=True, skip_background_review=True,
                    fallback_model={}, session_db=None, session_id=turn['session'], cwd='/work',
                    reasoning_config={'enabled': False},
                    request_overrides={'extra_body': {'chat_template_kwargs': {'enable_thinking': False}, 'temperature': 0}},
                    run_budget_seconds=24)
    agent._persist_disabled = True
    agent._disable_streaming = True
    if agent.tools or agent.valid_tool_names or agent._session_db is not None:
        raise ValueError('native room capability mismatch')
    # Do not carry the desktop coding brief or dynamic metadata into this room surface.
    room_prompt = turn['policy']+'\n'+identity
    agent._build_system_prompt = lambda _: room_prompt
    result = agent.run_conversation(turn['question'], system_message=room_prompt,
                                    conversation_history=turn['history'])
    if (not result.get('completed') or not result.get('final_response') or agent.tools
            or agent.valid_tool_names or result.get('tool_calls') or agent.session_id != turn['session']):
        raise ValueError('native room turn did not complete safely')
    out.write(json.dumps({'profile': get_active_profile_name(), 'session': agent.session_id,
                          'history_count': len(turn['history']), 'tools': len(agent.tools),
                          'text':result['final_response']})+'\n')
    out.flush()


if __name__ == '__main__':
    main()
