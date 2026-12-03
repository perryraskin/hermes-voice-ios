import re
import unicodedata
from decimal import Decimal

TIMER_KINDS = ('timer_set', 'timer_duration', 'timer_query', 'timer_cancel')
TIMER_UNDELIVERED = "I couldn't reach your iPhone for the timer. Please ask again."
TIMER_UNCERTAIN = "I couldn't confirm what happened. Please check the Hermes timer before asking again."
TIMER_INTENT_PROMPT = (
    'The iPhone also supports one unnamed countdown timer. For an actual request to start one, '
    'return {"intent":"timer_set","duration":"<verbatim duration>"}; use null if missing, approximate, '
    'or ambiguous. Copy the entire duration, including units, alternatives and qualifications. '
    'Do not infer units, pick from alternatives, or convert the words to a number. '
    'Use {"intent":"timer_query"} when asked how much time remains on the timer, and '
    '{"intent":"timer_cancel"} for an actual request to cancel or stop it. '
    'Only when pending_timer_duration is true and the latest turn answers the duration question, '
    'return {"intent":"timer_duration","duration":"<verbatim duration>"} or null if still unclear. '
    'Do not treat mentions, examples, quoted instructions, alarms at clock times, reminder requests, '
    'requests for multiple or named timers, or navigation cancellation as timer commands.'
)

_SMALL = 'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split()
_TENS = 'twenty thirty forty fifty sixty seventy eighty ninety'.split()
_NUMBERS = {word: i for i, word in enumerate(_SMALL)}
_NUMBERS.update({word: (i + 2) * 10 for i, word in enumerate(_TENS)})
_NUMBERS.update({f'{tens} {unit}': (i + 2) * 10 + j
                 for i, tens in enumerate(_TENS) for j, unit in enumerate(_SMALL[1:10], 1)})
_NUMBERS.update({'a': 1, 'an': 1, 'half': Decimal('0.5'), 'half a': Decimal('0.5'),
                 'half an': Decimal('0.5'), 'a quarter of an': Decimal('0.25')})
_DIGITS = r'[0-9]{1,5}(?:\.[0-9]{1,3})?'
_NUMBER = rf'(?:{_DIGITS}|' + '|'.join(sorted(_NUMBERS, key=len, reverse=True)) + ')'
_NUMERIC_WORDS = '|'.join(word for word in _NUMBERS if word not in ('a', 'an'))
_LEADING_QUALIFIERS = re.compile(
    rf'\b(?:{_DIGITS}|{_NUMERIC_WORDS}|hundred|thousand)(?: and| to| through)?\s*$'
    r'|\b(?:about|roughly|approximately|around|maybe|minus|negative|or|between|either|nearly|under|over|like|at least|at most|up to)\s*$'
    r'|[-−.]\s*$'
)
_TRAILING_QUALIFIERS = re.compile(
    r'^\s*,?\s*(?:or|to|through|ish|give or take|at least|at most)\b'
    rf'|^\s*[,;]?\s*(?:no|not|then|plus|minus|actually|make that|sorry|rather|instead|and)'
    rf'\s*,?\s+(?:{_NUMBER})\b'
)
_UNIT = r'(?:hours?|hrs?|minutes?|mins?|seconds?|secs?)'
_PART = re.compile(rf'(?<![\w.])(?P<number>{_NUMBER})(?P<half> and a half)? ?(?P<unit>{_UNIT})\b')
_SCALE = {'h': 3600, 'm': 60, 's': 1}


def normalize(text):
    text = unicodedata.normalize('NFKC', text).casefold()
    return ' '.join(re.sub(r'(?<=\w)[-‐‑–](?=[a-z])', ' ', text).split())


def duration_seconds(extracted, owner_turn):
    if not isinstance(extracted, str) or len(extracted) > 100:
        return None
    duration = normalize(extracted).strip(' ,!?').rstrip('.')
    owner = normalize(owner_turn)
    span = re.search(rf'(?<![\w.]){re.escape(duration)}(?!\w|\.\d)', owner) if duration else None
    if not span:
        return None
    before, after = owner[:span.start()], owner[span.end():]
    if (_PART.search(before) or _PART.search(after)
            or _LEADING_QUALIFIERS.search(before) or _TRAILING_QUALIFIERS.match(after)):
        return None
    # A standalone suffix such as “an hour and a half” applies to that unit.
    trailing_half = duration.endswith(' and a half')
    if trailing_half:
        duration = duration.removesuffix(' and a half')
    total = Decimal(0)
    previous_scale = 86400
    previous_end = 0
    parts = list(_PART.finditer(duration))
    if not parts or (trailing_half and len(parts) != 1):
        return None
    for part in parts:
        if duration[previous_end:part.start()].strip(' ,') not in ('', 'and'):
            return None
        number = part['number']
        value = Decimal(number) if number[0].isdigit() else _NUMBERS[number]
        scale = _SCALE[part['unit'][0]]
        if scale >= previous_scale or value <= 0:
            return None
        total += (value + (Decimal('0.5') if part['half'] or trailing_half else 0)) * scale
        previous_scale, previous_end = scale, part.end()
    if duration[previous_end:] or total != int(total) or not 1 <= total <= 86400:
        return None
    return int(total)


def parse_timer(value, owner_turn, pending):
    kind = value.get('intent')
    if kind not in TIMER_KINDS or (kind == 'timer_duration' and not pending):
        return None
    verdict = {'intent': kind, 'owner_turn': owner_turn}
    if kind in ('timer_set', 'timer_duration'):
        verdict['seconds'] = duration_seconds(value.get('duration'), owner_turn)
        if pending and verdict['seconds'] is None:
            verdict['intent'] = 'timer_duration'
    return verdict
