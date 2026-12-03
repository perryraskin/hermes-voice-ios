"""Home Assistant lighting for finalized Fish turns. The model never sees IDs or credentials."""
import asyncio
from dataclasses import dataclass
import re
import unicodedata
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, TraceConfig


LIGHTS_INTENT_PROMPT = (
    'For an immediate home lighting request or status question, reply with '
    '{"intent":"lights","action":"on|off|dim|state|clarify|cancel","target":"<exact words from '
    'the latest owner turn naming the target>","percent":<integer, for dim only>}. '
    'Read the entire latest turn. Use its final stated target, action and level after corrections. '
    'A withdrawal is cancel. If it is unclear what the owner settled on, use clarify. '
    'Do not invent a target, expand a singular noun into a group, or use earlier mentions as a target. '
    'If pending_lights is present and the latest words answer that question without a new action, '
    'include "choice":true and quote the selection from the latest turn, including "both" or '
    '"the left one" if said. For a new instruction omit choice. Recognize lighting by meaning, including '
    'lights, lamps, bulbs, and brightness. Scheduled, conditional, quoted, hypothetical, and '
    'compound requests with independent actions are not immediate lighting commands.'
)
LIGHTS_UNDELIVERED = "I didn't get a finalized request for the lights. Please ask again."
LIGHTS_UNCERTAIN = "I couldn't confirm the lights. Please check them before asking again."
ASK_TARGET = 'Which light did you mean?'

CORRECTION = re.compile(
    r"\b(?:no|actually|rather|i mean|i meant|make that|make it|instead of|sorry|wait|scratch that)\b", re.I
)
WITHDRAWAL = re.compile(r"\b(?:never\s*mind|forget it|cancel that|don['’]?t|do not|hold off)\b", re.I)
COURTESY = re.compile(r"[\s,.!?]*(?:thanks?(?: you)?[\s,.!?]*)?(?:no rush|please|for me|thank you|thanks)[\s,.!?]*$", re.I)
SCHEDULED = re.compile(
    r"\b(?:if|unless|when|once|whenever|after|before|later|tomorrow|tonight|"
    r"next (?:week|monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
    r"this (?:evening|afternoon|morning|weekend)|"
    r"(?:in|at|around|by|until|for) (?:\d+|(?:an?|one|two|three|four|five|six|seven|eight|nine|"
    r"ten|twenty|thirty|sixty|a few|a couple of) (?:seconds?|minutes?|hours?|days?)|"
    r"noon|midnight)|(?:at|by|until) (?:half past|quarter to|quarter past|one|two|three|four|five|"
    r"six|seven|eight|nine|ten|eleven|twelve))\b", re.I
)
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
DURATION = re.compile(
    r'\b(?:\d+(?:\.\d+)?|an?|few|couple of|half an?|' + '|'.join(NUMBER_WORDS) +
    r')[- ]+(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?)\b', re.I
)
COMPOUND = re.compile(r'\b(?:and|then|also|as well as)\b')
SIDE_CHOICE = re.compile(r'(?:one on )?(left|right)(?: one| side)?')
DIM_COMMAND = re.compile(r'\b(?:dim|brighten|brightness|set|lower|reduce|raise|increase|turn)\b')
SWITCH_COMMAND = re.compile(r'\b(?:turn|switch|power|put|flip|set|shut)\b')
PROXY_PLATFORMS = {'group', 'template', 'switch', 'switch_as_x', 'light_switch', 'universal'}


def words(value):
    decomposed = unicodedata.normalize('NFKD', value.casefold())
    return ' '.join(re.findall(r'[a-z0-9]+', ''.join(c for c in decomposed if not unicodedata.combining(c))))


def spoken_percent(turn):
    levels = PERCENT.findall(turn)
    if not levels:
        return None
    parts = words(levels[-1]).split()
    if 'hundred' in parts:
        return 100
    if re.fullmatch(r'-?\d+(?:\.\d+)?', levels[-1]):
        return float(levels[-1])
    return sum(NUMBER_WORDS[part] for part in parts)


def parse_lights(value, owner_turn, pending=None):
    if value.get('intent') != 'lights':
        return None
    action = value.get('action')
    if action == 'cancel':
        return {'intent': 'lights', 'action': 'cancel'}
    selected = {'intent': 'lights', 'action': 'clarify'}
    choice = value.get('choice') is True
    if choice:
        if not pending:
            return selected
        action = pending['action']
    if action not in ('on', 'off', 'dim', 'state'):
        return selected
    target = value.get('target')
    if not isinstance(target, str) or not 0 < len(target) <= 120:
        return selected
    if action != 'state':
        timing = PERCENT.sub('', owner_turn)
        if SCHEDULED.search(timing) or DURATION.search(timing):
            return selected
    turn = COURTESY.sub('', owner_turn)
    corrections = list(CORRECTION.finditer(turn))
    last = turn[corrections[-1].end():] if corrections else turn
    target = words(target)
    speech = f' {words(last)} '
    if not target or WITHDRAWAL.search(turn):
        return selected
    quote = f' {target} '
    remainder = f' {words(turn)} '.replace(quote, ' ').replace('go ahead and ', '')
    if action != 'state' and COMPOUND.search(remainder):
        return selected
    level_only = corrections and PERCENT.fullmatch(last.strip(' ,.?!'))
    if quote not in speech:
        # A level-only correction can keep the earlier target when the final
        # clause is nothing but the new percentage.
        if action != 'dim' or not level_only or quote not in f' {words(turn)} ':
            return selected
        speech = f' {words(turn[:corrections[-1].start()])} '
    tail = re.sub(r'(?:^| )(?:(?:right )?now|instead|please)$', '',
                  speech.rsplit(quote, 1)[-1].strip()).strip()
    if action == 'dim':
        level = re.sub(r'^(?:to|at) ', '', tail)
        if level and not PERCENT.fullmatch(level.removesuffix(' percent') + ' percent'):
            return selected
    elif tail and not (tail in ('on', 'off') or action == 'state' and
                       re.fullmatch(r'(?:(?:is|are) )?(?:still )?(?:on|off)', tail)):
        return selected
    operation = speech.replace(quote, ' ').strip()
    explicit_switch = re.findall(r'\b(?:on|off)\b', operation)
    if not explicit_switch and corrections:
        operation = words(turn[:corrections[-1].start()])
        explicit_switch = re.findall(r'\b(?:on|off)\b', operation)
    if action in ('on', 'off') and not choice:
        if explicit_switch != [action] or (operation != action and not SWITCH_COMMAND.search(operation)):
            return selected
    if choice and (explicit_switch or spoken_percent(last) is not None):
        # An explicit new operation needs its own target and authorization.
        return selected
    result = {'intent': 'lights', 'action': action, 'target': target}
    if action == 'dim':
        percent = pending.get('percent') if choice else value.get('percent')
        if type(percent) is not int or not 0 <= percent <= 100:
            return selected
        if not choice:
            level_clause = turn if level_only or not PERCENT.search(last) else last
            absolute = any(PERCENT.match(level_clause, marker.end())
                           for marker in re.finditer(r'\b(?:to|at)\s+', level_clause, re.I))
            if (not absolute or len(PERCENT.findall(last)) > 1 or spoken_percent(turn) != percent
                    or re.search(r'\bby\b', last, re.I) or not DIM_COMMAND.search(words(turn))):
                return selected
        result['percent'] = percent
    if choice:
        result['scope'] = pending['scope']
    return result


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
        if action == 'cancel':
            return 'Okay.', None
        if action == 'clarify':
            return ASK_TARGET, []
        if action not in ('on', 'off', 'dim', 'state'):
            return ASK_TARGET, []
        if not self.ready:
            return 'Home Assistant lights are unavailable.', None
        try:
            return await asyncio.wait_for(self.execute(intent, is_current), timeout=6)
        except (ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
            return LIGHTS_UNCERTAIN, None

    async def execute(self, intent, is_current):
        trace = TraceConfig()
        trace.on_request_redirect.append(refuse_redirect)
        async with ClientSession(timeout=ClientTimeout(total=3), trace_configs=[trace]) as http:
            catalog = await self.discover(http)
            action, target = intent['action'], intent['target']
            scope = intent.get('scope')
            if scope:
                catalog = [light for light in catalog if light.entity_id in scope]
            selection = ' '.join(name_words(target))
            side = SIDE_CHOICE.fullmatch(selection)
            both = selection in ('both', 'both one')
            if not scope and (side or both or selection in ('one', 'it', 'that one', 'this one')):
                return ASK_TARGET, []
            if both:
                lights = catalog if len(catalog) == len(scope) == 2 else []
            else:
                lights = resolve(catalog, side[1] if side else target)
            if not lights:
                return ASK_TARGET, scope or []
            plural = both or bool(re.search(r'\b(?:lamps|lights|bulbs)\b', target))
            if len(lights) > 1 and (not plural or len({light.domain for light in lights}) != 1):
                choices = [light.entity_id for light in lights]
                if len(lights) <= 3:
                    return 'Which light: ' + ' or '.join(light.name for light in lights) + '?', choices
                return ASK_TARGET, choices
            label = lights[0].name if len(lights) == 1 else target
            if any(light.state not in ('on', 'off') for light in lights):
                return f'I can\'t reach {label}.', None
            if action == 'state':
                states = {light.state for light in lights}
                return (f'{label}: {next(iter(states))}.' if len(states) == 1 else f'Some {label} are on.'), None
            percent = intent.get('percent')
            if action == 'dim' and any(not light.dimmable for light in lights):
                return f'{label} can only turn on or off.', None
            if not is_current():
                return LIGHTS_UNDELIVERED, None
            domain = lights[0].domain
            expected = 'off' if action == 'off' or percent == 0 else 'on'
            body = {'entity_id': [light.entity_id for light in lights]}
            if action == 'dim' and expected == 'on':
                body['brightness_pct'] = percent
            headers = {'Authorization': 'Bearer ' + self.token}
            async with http.post(f'{self.base}/api/services/{domain}/turn_{expected}', headers=headers,
                                 json=body, allow_redirects=False) as response:
                if response.status != 200:
                    return LIGHTS_UNCERTAIN, None
            for _ in range(5):
                verified = await asyncio.gather(*(self.verify(http, headers, light.entity_id, expected,
                                                              body.get('brightness_pct')) for light in lights))
                if all(verified):
                    if 'brightness_pct' in body:
                        return f'{label}: {percent} percent.', None
                    return f'{label}: {expected}.', None
                await asyncio.sleep(.2)
            return LIGHTS_UNCERTAIN, None

    async def verify(self, http, headers, entity_id, state, percent):
        async with http.get(f'{self.base}/api/states/{entity_id}', headers=headers,
                            allow_redirects=False) as response:
            if response.status != 200:
                return False
            result = await response.json()
        brightness = result['attributes'].get('brightness')
        return result['state'] == state and (percent is None or
            (type(brightness) is int and abs(brightness - round(percent * 255 / 100)) <= 2))
