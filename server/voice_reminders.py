import re
import unicodedata


REMINDER_INTENT_PROMPT = (
    'This phone also supports creating one new Apple Reminder in the default list. '
    'When the latest owner turn actually requests this, output '
    '{"intent":"reminder","title":"<exact words for the task>","timing":null}. '
    'For timing use a verbatim contiguous span of the latest turn, in place of null, '
    'including all the scheduling words and any AM/PM qualifiers. Use null only when no schedule was requested. '
    'Supported are today, tonight, tomorrow, weekdays, a clock time and a relative duration. '
    'Never treat dictation, quoted speech, hypothetical examples, an edit, completion, deletion, or '
    'a reference to a past reminder as a new reminder. For a request to create multiple reminders, '
    'recurrence, a named list, a location trigger, or another unsupported schedule, output '
    '{"intent":"reminder_unsupported"}. A task can contain directions or weather words without '
    'being a request to navigate or get a forecast. '
    'Only when pending_reminder_time is true and the latest turn answers the AM/PM question, '
    'output {"intent":"reminder_time"}. Never use earlier conversation to invent a new reminder.'
)
REMINDER_UNDELIVERED = "I couldn't reach your iPhone to save the reminder. Please ask again."
REMINDER_KINDS = ('reminder', 'reminder_time', 'reminder_unsupported')


def parse_reminder(value, owner_turn, pending):
    kind = value.get('intent')
    if kind not in REMINDER_KINDS:
        return None
    if kind == 'reminder_time' and not pending:
        return None
    if kind != 'reminder':
        return {'intent': kind, 'owner_turn': owner_turn}

    def words(text):
        return ' '.join(re.findall(r'\w+', unicodedata.normalize('NFKC', text).casefold()))

    def grounded(text, limit):
        return (isinstance(text, str) and 0 < len(text.strip()) <= limit and bool(words(text))
                and f' {words(text)} ' in f' {words(owner_turn)} ')

    title, timing = value.get('title'), value.get('timing')
    if 'timing' not in value or not grounded(title, 200) or (timing is not None and not grounded(timing, 100)):
        return {'intent': 'reminder_unsupported', 'owner_turn': owner_turn}
    return {'intent': kind, 'owner_turn': owner_turn, 'title': ' '.join(title.split()),
            'timing': ' '.join(timing.split()) if timing is not None else None}
