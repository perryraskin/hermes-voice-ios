import re
import unicodedata
from decimal import Decimal

TIMER_KINDS = ('timer_set', 'timer_duration', 'timer_query', 'timer_cancel', 'timer_keep')
TIMER_UNDELIVERED = "I couldn't reach your iPhone for the timer. Please ask again."
TIMER_UNCERTAIN = "I couldn't confirm what happened. Please check the Hermes timer before asking again."
TIMER_INTENT_PROMPT = (
    'The iPhone also supports one unnamed countdown timer. For an actual request to start one, '
    'return {"intent":"timer_set","duration":"<verbatim duration>"}; use null if missing, approximate, '
    'or ambiguous. Read the entire turn. If the owner restates the duration, copy the last stated '
    'duration, even if its unit is omitted. Do not pick from alternatives or convert words to a number. '
    'Use {"intent":"timer_query"} when asked how much time remains on the timer, and '
    '{"intent":"timer_cancel"} for an actual request to cancel or stop it. If the owner withdraws '
    'a timer request within the turn, return {"intent":"timer_keep"} so nothing changes. '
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
_NUMERIC_WORDS = '|'.join(sorted(_NUMBERS.keys() - {'a', 'an'}, key=lambda word: (-len(word), word)))
_NUMBER_OUTSIDE = re.compile(rf'\b(?:[0-9]+|{_NUMERIC_WORDS}|hundred|thousand)\b')
_BARE_NUMBER = re.compile(rf'(?:{_DIGITS}|{_NUMERIC_WORDS})')
_CORRECTION = re.compile(r'\b(?:no(?!\s+(?:more|less|fewer) than\b)|actually|i mean(?:t)?|wait|make (?:it|that|this)|sorry)\b')
_RETRACTION = re.compile(
    r"\b(?:don't|do not|nevermind|never mind|forget (?:it|that)|scratch that|leave "
    r"(?:it|the timer)|keep (?:it|the timer)|let it (?:run|finish)|changed my mind|hold off|not yet|no need)\b"
)
_CANCEL_WORD = re.compile(r'\b(?:cancel|stop|dismiss|clear|end|turn off)\b')
_CANCEL_REQUEST = re.compile(
    r'(?:please )?(?:cancel|stop|dismiss|clear|end|turn off)(?: (?:it|(?:the|my|that) timer))?(?: please)?'
)
_CLAUSE_BREAK = re.compile(r'[,;!?—–]|(?<!\d)\.|\.(?!\d)')
_COURTESY = re.compile(r'^(?:please|thanks|thank you)$')
_DURATION_LEAD = re.compile(r'^(?:please )?(?:(?:set|start|make) (?:me )?(?:a|the) timer for |for |please )')
_DURATION_TAIL = re.compile(r'[,.\s]+(?:please|instead|thanks|thank you)$')
_DURATION_NOUN = re.compile(r'^(?:(?:set|start|make) (?:me )?)?(?:a|an) (.+) (?:timer|one)$')
_REFERENTIAL_ONE = re.compile(r'^\s+one(?=[\s,.!?]|$)')
_LEADING_QUALIFIERS = re.compile(
    rf'\b(?:{_DIGITS}|{_NUMERIC_WORDS}|hundred|thousand)(?: and| to| through)?\s*$'
    r'|\b(?:about|roughly|approximately|around|maybe|minus|negative|or|between|either|nearly|almost|'
    r'under|over|like|at least|at most|up to|close to|just about|no more than|no less than)\s*$'
    r'|[-−.]\s*$'
)
_TRAILING_QUALIFIERS = re.compile(r'^\s*,?\s*(?:or|to|through|ish|give or take|at least|at most|if)\b')
_UNIT = r'(?:hours?|hrs?|minutes?|mins?|seconds?|secs?)'
_PART = re.compile(rf'(?<![\w.])(?P<number>{_NUMBER})(?P<half> and a half)? ?(?P<unit>{_UNIT})\b')
_SCALE = {'h': 3600, 'm': 60, 's': 1}


def normalize(text):
    text = unicodedata.normalize('NFKC', text).casefold().replace("’", "'").replace("…", "...")
    return ' '.join(re.sub(r'(?<=\w)[-‐‑](?=[a-z])', ' ', text).split())


def phrase(text):
    return normalize(text).strip(' ,.;!?—–:')


def grounded_duration(extracted, owner):
    if not isinstance(extracted, str) or len(extracted) > 100:
        return None
    duration = phrase(extracted)
    span = re.search(rf'(?<![\w.]){re.escape(duration)}(?!\w|\.\d)', owner) if duration else None
    if not span:
        return None
    before, after = owner[:span.start()], owner[span.end():]
    # “A ten-minute one” ends with a reference to the timer, not a second amount.
    if (_PART.search(before) or _NUMBER_OUTSIDE.search(_REFERENTIAL_ONE.sub('', after))
            or _LEADING_QUALIFIERS.search(before) or _TRAILING_QUALIFIERS.match(after)):
        return None
    return exact_duration(duration)


def exact_duration(duration):
    """Parse every word in a duration, returning seconds and an unambiguous unit if any."""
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
    return int(total), parts[0]['unit'] if len(parts) == 1 else None


def restated_duration(text, previous=None):
    text = _DURATION_TAIL.sub('', _DURATION_LEAD.sub('', phrase(text)))
    noun_phrase = _DURATION_NOUN.fullmatch(text)
    if noun_phrase:
        text = noun_phrase[1]
    if previous and previous[1] and _BARE_NUMBER.fullmatch(text):
        text += ' ' + previous[1]
    return exact_duration(text)


def last_explicit_duration(text):
    # An uninterrupted compound duration is one quantity, even with several units.
    first = _PART.search(text)
    if not first or _LEADING_QUALIFIERS.search(text[:first.start()]):
        return None
    stated = _DURATION_TAIL.sub('', phrase(text[first.start():]))
    stated = re.sub(r'\s+(?:timer|one)$', '', stated)
    return exact_duration(stated)


def corrected_duration(owner, clauses):
    """Resolve a restatement from the transcript, independently of the model's extraction."""
    if len(clauses) > 1:
        result = last_explicit_duration(clauses[0])
        for clause in clauses[1:]:
            # “No, wait, make it fifteen” has empty intermediate clauses.
            if phrase(clause):
                result = restated_duration(clause, result)
        return result if phrase(clauses[-1]) else None

    segments = [part for raw in _CLAUSE_BREAK.split(owner) if (part := phrase(raw)) and not _COURTESY.fullmatch(part)]
    if len(segments) > 1 and (result := last_explicit_duration(segments[0])):
        # A separate numeric phrase may restate the amount. Every intervening
        # segment must be a duration, so unrelated context can't replace it.
        for segment in segments[1:]:
            result = restated_duration(segment, result)
            if result is None:
                break
        if result:
            return result

    # Speech recognition can leave two repeated single-unit amounts adjacent
    # without a comma. Don't treat a valid compound or an alternative as that case.
    parts = list(_PART.finditer(owner))
    if (len(parts) > 1 and all(part['unit'][0] == parts[0]['unit'][0] for part in parts)
            and all(not owner[a.end():b.start()].strip() for a, b in zip(parts, parts[1:]))
            and not _LEADING_QUALIFIERS.search(owner[:parts[0].start()])):
        return restated_duration(owner[parts[-1].start():])
    return None


def parse_timer(value, owner_turn, pending):
    kind = value.get('intent')
    if kind not in TIMER_KINDS or (kind == 'timer_duration' and not pending):
        return None
    owner = normalize(owner_turn)
    clauses = _CORRECTION.split(owner)
    # Ignore discourse markers before the first substantive clause.
    first = next((i for i, clause in enumerate(clauses) if phrase(clause)), len(clauses) - 1)
    clauses = clauses[first:]
    duration = None
    if kind == 'timer_cancel':
        if len(clauses) > 1 and _CANCEL_WORD.search(' '.join(clauses[:-1])):
            # A later explicit cancellation can reauthorize the operation.
            if not _CANCEL_REQUEST.fullmatch(phrase(clauses[-1])):
                kind = 'timer_keep'
        elif _RETRACTION.search(owner):
            kind = 'timer_keep'
    elif kind in ('timer_set', 'timer_duration'):
        duration = corrected_duration(owner, clauses)
        if _RETRACTION.search(owner) and (len(clauses) == 1 or duration is None):
            kind = 'timer_keep'
        elif duration is None and len(clauses) == 1:
            duration = grounded_duration(value.get('duration'), owner)

    verdict = {'intent': kind, 'owner_turn': owner_turn}
    if kind in ('timer_set', 'timer_duration'):
        verdict['seconds'] = duration[0] if duration else None
        if pending and verdict['seconds'] is None:
            verdict['intent'] = 'timer_duration'
    return verdict
