"""Read-only consultations over the native iMessage profile API."""

import json
import urllib.request
import uuid

PROFILE = 'imessage'
PREFIX = 'voice-consult-'
POLICY = {'action': 'block', 'message': 'Voice consultations have no tools. Answer from available knowledge.'}


def restrict_consultation(session_id='', **_):
    if session_id.startswith(PREFIX):
        return POLICY
    return None


def ask_agent(args):
    from agent.secret_scope import get_secret
    from hermes_cli.plugins import get_plugin_manager
    from hermes_constants import get_hermes_home
    from tools.delegate_tool_routes import delegated_profile_scope

    question = args.get('question')
    if (args.get('profile') != PROFILE or not isinstance(question, str)
            or not question.strip() or len(question) > 12000):
        return {'error': 'Choose the iMessage profile and provide a read-only question.'}
    with delegated_profile_scope(get_hermes_home().parent / PROFILE):
        guarded = any(p['name'] == 'voice_delegation' and p['enabled'] and p['hooks'] and not p['error']
                      for p in get_plugin_manager().list_plugins())
        key = get_secret('API_SERVER_KEY', '') if guarded else ''
    if not key:
        return {'error': 'The read-only consultation route is unavailable.'}
    content = (
        'Read-only knowledge consultation from Perry’s voice agent. Answer the question from your available '
        'knowledge. Do not send messages, execute actions or modify state. If you cannot establish a fact, '
        'say so. Question: ' + question
    )
    body = {'model': 'hermes-agent', 'stream': False, 'messages': [{'role': 'user', 'content': content}]}
    request = urllib.request.Request(
        f'http://127.0.0.1:8642/p/{PROFILE}/v1/chat/completions', data=json.dumps(body).encode(),
        headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
                 'X-Hermes-Session-Id': PREFIX + str(uuid.uuid4())},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            answer = json.load(response)['choices'][0]['message']['content']
        return {'profile': PROFILE, 'answer': answer[:10000]}
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return {'profile': PROFILE, 'error': 'Consultation failed or timed out; no answer was verified.'}


def register(ctx):
    if ctx.profile_name == PROFILE:
        ctx.register_hook('pre_tool_call', restrict_consultation)
    elif ctx.profile_name == 'voice':
        description = 'Ask the iMessage Hermes profile a read-only question from its available knowledge.'
        ctx.register_tool(
            name='ask_agent', toolset='voice_consult', description=description,
            schema={'name': 'ask_agent', 'description': description, 'parameters': {
                'type': 'object', 'properties': {'profile': {'type': 'string', 'enum': [PROFILE]},
                                                  'question': {'type': 'string'}},
                'required': ['profile', 'question'],
            }},
            handler=lambda args: json.dumps(ask_agent(args)),
        )
