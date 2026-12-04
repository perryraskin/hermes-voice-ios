"""Finalize Fish turns from its authenticated session transcript."""
from dataclasses import dataclass
from datetime import datetime
import hashlib
from typing import Optional


@dataclass(frozen=True)
class FishSpeech:
    key: str
    number: int
    finished_at: float
    previous_key: Optional[str]
    history: list


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def speech_identity(session, item):
    if item.get('type') != 'message' or item.get('role') != 'user':
        return None
    if item.get('input_medium') not in (None, 'audio', 'voice') or item.get('interrupted') is True:
        return None
    started, finished = timestamp(item.get('started_at')), timestamp(item.get('ended_at'))
    number, identifier = item.get('turn_id'), item.get('id')
    if (started is None or finished is None or started >= finished or
            type(number) is not int or number < 1 or not isinstance(identifier, str) or
            not 0 < len(identifier) <= 256):
        return None
    key = hashlib.sha256((session + '\0' + identifier).encode()).hexdigest()
    return key, number, finished


def finalized_speech(session, snapshot):
    if not isinstance(snapshot, dict) or snapshot.get('session_id') != session:
        return None
    items = snapshot.get('items')
    if not isinstance(items, list):
        return None

    history = []
    latest = previous = None
    current_end = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        role, content = item.get('role'), item.get('content')
        if role == 'user':
            latest = speech_identity(session, item)
            if latest is None or not isinstance(content, str) or not 0 < len(content.strip()) <= 12000:
                latest = None
                continue
            prior_key, previous = previous, latest[0]
        elif (role != 'assistant' or item.get('interrupted') is True or
              not item.get('ended_at') or not isinstance(content, str) or not content.strip()):
            continue
        history.append({'role': role, 'content': content.strip()})
        if role == 'user':
            current_end = len(history)

    # A typed/partial latest user item is never replaced with an older
    # audio event, even if the text happens to match that older event.
    if latest:
        return FishSpeech(*latest, prior_key, history[max(0, current_end-9):current_end])
    return None
