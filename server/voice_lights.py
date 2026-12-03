"""Home Assistant lighting for finalized Fish turns. The model never sees IDs or credentials."""
import asyncio
from dataclasses import dataclass
import re
import unicodedata
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, TraceConfig


LIGHTS_INTENT_PROMPT = (
    'Classify the whole latest turn. For lighting reply with '
    '{"intent":"lights","action":"on|off|dim|state|schedule|unsupported|cancel",'
    '"target":"<exact words naming the target in the latest turn>","percent":<integer, for dim only>}. '
    'Use schedule for any request to operate lights at another time or repeatedly. Use unsupported '
    'for a correction, compound, conditional, relative brightness change, reported or quoted speech, '
    'hypothetical or ability question, an ambiguous fragment, or any unclear lighting request. '
    'Use cancel for a withdrawal. A simple question about current light state is state. '
    'For Apple Reminders creation use the reminders intent, including reminders about lights.'
)
LIGHTS_UNDELIVERED = "I didn't get a finalized request for the lights. Please ask again."
LIGHTS_UNCERTAIN = "I couldn't confirm the lights. Please check them before asking again."
ASK_TARGET = 'Which light? Please repeat the full command.'
SPOKEN_REFUSALS = {
    'schedule': "I can't schedule lights yet.",
    'unsupported': "I can only act on one direct light command. Please say it on its own.",
    'cancel': 'Okay.',
}

ENTITY = re.compile(r'(light|switch)\.[a-z0-9_]+')
EXCLUDED = re.compile(r'\b(?:hot plate|ep40\w*|led indicator|indicator led|status light|backlight)\b')
ONES = ('zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine',
        'ten', 'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen', 'sixteen', 'seventeen',
        'eighteen', 'nineteen')
TENS = ('twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety')
NUMBER_WORDS = {word: i for i, word in enumerate(ONES)}
NUMBER_WORDS.update({word: i * 10 for i, word in enumerate(TENS, 2)})
PERCENT = re.compile(
    r'(?<![\w.])(-?\d+(?:\.\d+)?|(?:one|a) hundred|hundred|(?:' + '|'.join(TENS) +
    r')[- ](?:' + '|'.join(ONES[1:10]) + r')|' + '|'.join(NUMBER_WORDS) + r')\s*(?:%|percent\b)', re.I
)
# The model routes speech to lighting and can refuse it. Only these
# whole-transcript forms can authorize a write. Punctuation is significant.
LIGHT_NAME = r'(?P<target>[a-z0-9]+(?:[- ][a-z0-9]+)*?)'
OPEN = r'(?:please )?'
CLOSE = r'(?: now)?(?: please)?\.?'
SWITCH_FIRST = re.compile(OPEN + r'(?:turn|switch) (?P<action>on|off) ' + LIGHT_NAME + CLOSE, re.I)
SWITCH_LAST = re.compile(OPEN + r'(?:turn|switch) ' + LIGHT_NAME + r' (?P<action>on|off)' + CLOSE, re.I)
ABSOLUTE_DIM = re.compile(OPEN + r'(?:dim|set) ' + LIGHT_NAME + r' to (?P<level>[a-z0-9% -]+?)' + CLOSE, re.I)
# A target is a name, without command, correction, condition, time or list
# syntax. The catalog still has to resolve the entire accepted name.
NAME_SYNTAX = re.compile(
    r'\b(?:and|or|then|also|as well as|at|in|on|off|by|for|after|before|until|around|'
    r'every|each|when|if|unless|not|no|actually|instead|sorry|wait|rather|i|you|it|them|'
    r'this|that|those|these|both|now|soon|later|tonight|tomorrow|tonite|overnight|'
    r'sometime|morning|evening|night|noon|midnight|dawn|dusk|sunset|bedtime|'
    r'monday|tuesday|wednesday|thursday|friday|saturday|sunday|'
    r'minutes?|seconds?|hours?|days?|weeks?|am|pm|turn|switch|dim|set|said|please)\b'
)
# This is for the spoken refusal only. Unrecognized forms still cannot write.
SCHEDULE_WORDING = re.compile(
    r'\b(?:at|by|until|after|before|later|tomorrow|tonight|tonite|overnight|soon|sometime|'
    r'every|each|next|sunset|sunrise|dusk|dawn|bedtime|noon|midnight|'
    r'monday|tuesday|wednesday|thursday|friday|saturday|sunday|'
    r'morning|evening|minutes?|seconds?|hours?|days?|weeks?|for a bit|for a while)\b', re.I
)
PROXY_PLATFORMS = {'group', 'template', 'switch', 'switch_as_x', 'light_switch', 'universal'}


def words(value):
    decomposed = unicodedata.normalize('NFKD', value.casefold())
    return ' '.join(re.findall(r'[a-z0-9]+', ''.join(c for c in decomposed if not unicodedata.combining(c))))


def lighting_name(value):
    return words(value).removeprefix('the ')


def spoken_percent(value):
    level = PERCENT.fullmatch(value.strip())
    if not level:
        return None
    amount = level[1]
    if amount.isdecimal():
        return int(amount)
    parts = words(amount).split()
    if 'hundred' in parts:
        return 100
    return sum(NUMBER_WORDS.get(part, -101) for part in parts)


def parse_lights(value, owner_turn):
    if value.get('intent') != 'lights':
        return None
    action = value.get('action')
    if action in ('schedule', 'cancel'):
        return {'intent': 'lights', 'action': action}
    if action == 'unsupported':
        return {'intent': 'lights', 'action': 'schedule' if SCHEDULE_WORDING.search(owner_turn) else action}
    refused = {'intent': 'lights', 'action': 'unsupported'}
    target = value.get('target')
    if not isinstance(target, str) or not 0 < len(target) <= 120:
        return refused
    target = lighting_name(target)
    if action == 'state':
        if target and f' {target} ' in f' {words(owner_turn)} ':
            return {'intent': 'lights', 'action': 'state', 'target': target}
        return {'intent': 'lights', 'action': 'clarify'}

    transcript = ' '.join(owner_turn.split())
    match = SWITCH_FIRST.fullmatch(transcript) or SWITCH_LAST.fullmatch(transcript) or ABSOLUTE_DIM.fullmatch(transcript)
    if not match or not target or NAME_SYNTAX.search(target) or lighting_name(match['target']) != target:
        return {'intent': 'lights', 'action': 'schedule'} if SCHEDULE_WORDING.search(transcript) else refused
    form = match.groupdict()
    requested = form.get('action', 'dim').lower()
    if action != requested:
        return refused
    verdict = {'intent': 'lights', 'action': requested, 'target': target}
    if requested == 'dim':
        percent = value.get('percent')
        if type(percent) is not int or not 0 <= percent <= 100 or spoken_percent(form['level']) != percent:
            return refused
        verdict['percent'] = percent
    return verdict


def name_words(name):
    names = {'lamps': 'lamp', 'lights': 'light', 'bulbs': 'bulb', 'bars': 'bar', 'l': 'left', 'r': 'right'}
    return tuple(names.get(w, w) for w in words(name).split() if w != 'the')


@dataclass(frozen=True)
class Light:
    entity_id: str
    name: str
    room: str
    state: str
    dimmable: bool

    @property
    def domain(self):
        return self.entity_id.split('.')[0]

    @property
    def names(self):
        return {name_words(self.name), name_words(self.entity_id.split('.')[1]),
                name_words(self.room + ' ' + self.name)}

    def matches(self, query):
        # A contiguous name fragment can omit a modifier such as "master".
        # Never drop arbitrary supplied words to manufacture a match.
        return any(query == name[i:i + len(query)] for name in self.names
                   for i in range(len(name) - len(query) + 1))


def resolve(catalog, target):
    query = name_words(target)
    if not query or query in (('light',), ('lamp',), ('bulb',), ('all', 'light')):
        return []
    exact = [light for light in catalog if query in light.names]
    if exact:
        return exact
    # Accept the room before or after the equipment name. Generic "lights"
    # means the room's light fixtures and its approved lamp switches.
    if len(query) >= 3 and query[0] in ('light', 'lamp', 'bulb') and 'in' in query:
        noun, room = query[0], query[query.index('in') + 1:]
        query = room + (noun,)
    if len(query) > 1 and query[-1] == 'light':
        query = query[:-1]
    return [light for light in catalog if light.matches(query)]


async def refuse_redirect(*_):
    raise ValueError('Home Assistant must not redirect')


class HomeLights:
    def __init__(self, config):
        self.base = str(config.get('FISH_LIGHTS_HA_URL', '')).rstrip('/')
        self.token = config.get('FISH_LIGHTS_HA_TOKEN')
        switches = config.get('FISH_LIGHTS_LAMP_SWITCHES', ())
        self.switches = frozenset(switches) if isinstance(switches, list) and all(
            isinstance(s, str) and s.startswith('switch.') and ENTITY.fullmatch(s) for s in switches
        ) else frozenset()

    @property
    def ready(self):
        parts = urlsplit(self.base)
        return bool(self.token and parts.scheme in ('http', 'https') and parts.hostname and
                    not (parts.username or parts.password or parts.path or parts.query or parts.fragment))

    async def discover(self, http):
        commands = ('get_states', 'config/entity_registry/list', 'config/device_registry/list',
                    'config/area_registry/list')
        async with http.ws_connect(self.base + '/api/websocket') as ws:
            if (await ws.receive_json())['type'] != 'auth_required':
                raise ValueError('Unexpected Home Assistant greeting')
            await ws.send_json({'type': 'auth', 'access_token': self.token})
            if (await ws.receive_json())['type'] != 'auth_ok':
                raise ValueError('Home Assistant authentication failed')
            results = []
            for number, command in enumerate(commands, 1):
                await ws.send_json({'id': number, 'type': command})
                reply = await ws.receive_json()
                if reply.get('id') != number or reply.get('success') is not True:
                    raise ValueError('Home Assistant discovery failed')
                results.append(reply['result'])
        states, entries, devices, areas = results
        registry = {entry['entity_id']: entry for entry in entries}
        device_by_id = {device['id']: device for device in devices}
        area_by_id = {area['area_id']: area['name'] for area in areas}
        lights = []
        for state in states:
            entity_id = state['entity_id']
            match = ENTITY.fullmatch(entity_id)
            entry = registry.get(entity_id)
            if not match or not entry:
                continue
            if any(entry.get(key) for key in ('entity_category', 'hidden_by', 'disabled_by')):
                continue
            attributes = state['attributes']
            device = device_by_id.get(entry.get('device_id'), {})
            name = attributes.get('friendly_name') or entity_id.split('.')[1].replace('_', ' ')
            labels = words(' '.join((entity_id, name, device.get('model') or '')))
            if EXCLUDED.search(labels) or entry.get('platform') in PROXY_PLATFORMS or 'entity_id' in attributes:
                continue
            domain = match[1]
            if domain == 'switch' and (entity_id not in self.switches or not re.search(r'\blamp\b', words(name))
                                       or 'led' in words(entity_id).split()):
                continue
            room = area_by_id.get(entry.get('area_id') or device.get('area_id'), '')
            modes = attributes.get('supported_color_modes') or ()
            lights.append(Light(entity_id, name, room, state['state'],
                                domain == 'light' and any(mode not in ('onoff', 'unknown') for mode in modes)))
        return sorted(lights, key=lambda light: light.entity_id)

    async def answer(self, intent, is_current):
        action = intent['action']
        if action in SPOKEN_REFUSALS:
            return SPOKEN_REFUSALS[action]
        if action not in ('on', 'off', 'dim', 'state'):
            return ASK_TARGET
        if not self.ready:
            return 'Home Assistant lights are unavailable.'
        try:
            return await asyncio.wait_for(self.execute(intent, is_current), timeout=6)
        except (ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
            return LIGHTS_UNCERTAIN

    async def execute(self, intent, is_current):
        trace = TraceConfig()
        trace.on_request_redirect.append(refuse_redirect)
        async with ClientSession(timeout=ClientTimeout(total=3), trace_configs=[trace]) as http:
            catalog = await self.discover(http)
            action, target = intent['action'], intent['target']
            selection = ' '.join(name_words(target))
            if re.fullmatch(r'(?:(?:one on )?(?:left|right)(?: one| side)?|both|one|it|(?:that|this) one)', selection):
                return ASK_TARGET
            lights = resolve(catalog, target)
            if not lights:
                return ASK_TARGET
            plural = bool(re.search(r'\b(?:lamps|lights|bulbs)\b', target))
            if len(lights) > 1 and (not plural or len({light.domain for light in lights}) != 1):
                if len(lights) <= 3:
                    return 'Which light? Please repeat the command with ' + ' or '.join(light.name for light in lights) + '.'
                return ASK_TARGET
            label = lights[0].name if len(lights) == 1 else target
            if any(light.state not in ('on', 'off') for light in lights):
                return f'I can\'t reach {label}.'
            if action == 'state':
                states = {light.state for light in lights}
                return (f'{label}: {next(iter(states))}.' if len(states) == 1 else f'Some {label} are on.')
            percent = intent.get('percent')
            if action == 'dim' and any(not light.dimmable for light in lights):
                return f'{label} can only turn on or off.'
            if not is_current():
                return LIGHTS_UNDELIVERED
            domain = lights[0].domain
            expected = 'off' if action == 'off' or percent == 0 else 'on'
            body = {'entity_id': [light.entity_id for light in lights]}
            if action == 'dim' and expected == 'on':
                body['brightness_pct'] = percent
            headers = {'Authorization': 'Bearer ' + self.token}
            async with http.post(f'{self.base}/api/services/{domain}/turn_{expected}', headers=headers,
                                 json=body, allow_redirects=False) as response:
                if response.status != 200:
                    return LIGHTS_UNCERTAIN
            for _ in range(5):
                verified = await asyncio.gather(*(self.verify(http, headers, light.entity_id, expected,
                                                              body.get('brightness_pct')) for light in lights))
                if all(verified):
                    if 'brightness_pct' in body:
                        return f'{label}: {percent} percent.'
                    return f'{label}: {expected}.'
                await asyncio.sleep(.2)
            return LIGHTS_UNCERTAIN

    async def verify(self, http, headers, entity_id, state, percent):
        async with http.get(f'{self.base}/api/states/{entity_id}', headers=headers,
                            allow_redirects=False) as response:
            if response.status != 200:
                return False
            result = await response.json()
        brightness = result['attributes'].get('brightness')
        return result['state'] == state and (percent is None or
            (type(brightness) is int and abs(brightness - round(percent * 255 / 100)) <= 2))
