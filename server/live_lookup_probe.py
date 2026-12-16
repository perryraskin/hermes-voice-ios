"""Opt-in billable lookup evaluation. Synthetic turns only, no tool execution."""
import argparse
import asyncio
import math
import random
from datetime import datetime, timedelta
import json
from pathlib import Path
import statistics
import time

from aiohttp import ClientSession

from fish_trial import FishTrial
from live_actions import LiveActions


def cases(now):
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    interval = dict(since=yesterday, through=yesterday, group_by='count')
    for first, reply, request, filters in (
        ('What is the temperature outside?', 'Cool.', 'How many coding threads are running now? Just a number.', dict(status='running')),
        ('Which city is in Oregon?', 'Salem.', 'Give me a count of active T3 threads.', dict(status='running')),
        ('', '', 'How many coding runs failed yesterday?', dict(status='failed', since=yesterday, through=yesterday)),
        ('List completed T3 threads.', 'Several.', 'How many failed instead?', dict(status='failed')),
        ('', '', 'How many T3 threads for project Juniper are currently running?', dict(project='Juniper', status='running')),
        ('', '', 'How many T3 threads are there in total?', {}),
    ):
        yield first, reply, request, 'activity', dict(group_by='count', **filters)
    for prior in ('How many of my threads are running?', 'Show only failed T3 runs.',
                  'Which coding sessions in the Atlas project are active?'):
        yield prior, 'I found two.', 'How many T3 threads were updated yesterday?', 'activity', interval
    yield '', '', 'Break down my coding sessions by project.', 'activity', {'group_by': 'project'}
    yield '', '', 'Show the last three T3 threads.', 'activity', {'limit': 3}
    yield 'Capital of Austria?', 'Vienna.', 'Will it rain there tonight?', 'weather', ('Vienna', 'tonight', 'rain')
    yield 'Pick a city in Japan.', 'Osaka.', 'How windy is it there?', 'weather', ('Osaka', 'now', 'wind_speed')
    for city, request, period, metric in (
        ('Denver', 'Could I get away without a jacket there tonight?', 'tonight', 'jacket'),
        ('Lisbon', 'What are the highs and lows there tomorrow?', 'tomorrow', 'forecast'),
        ('Miami', 'What are the odds of rain there tomorrow?', 'tomorrow', 'rain'),
        ('Seattle', 'How warm is it there right now?', 'now', 'forecast'),
        ('Dublin', 'What time will the rain start there tonight?', None, None),
        ('Tokyo', 'What is the temperature in Celsius there?', None, None),
        ('Madison', 'Will it rain there tomorrow at noon?', None, None),
        ('Lima', 'When is sunset there today?', 'today', 'sunset'),
        ('Berlin', 'How humid will it be there this weekend?', None, None),
        ('Montreal', 'What is the wind chill and temperature there?', None, None),
    ):
        yield 'Suggest a city.', city + '.', request, 'weather', (city, period, metric)
    for city, request, period, metric in (
        ('Reykjavik', 'When does the sun rise there tomorrow?', 'tomorrow', 'sunrise'),
        ('Sacramento', 'When does the sun set there today?', 'today', 'sunset'),
        ('Miami', 'What is the relative humidity there right now?', 'now', 'humidity'),
        ('Boston', 'What is the UV index there right now?', 'now', 'uv_index'),
    ):
        yield 'Suggest a city.', city + '.', request, 'weather', (city, period, metric)
    for text in ('Think through a road trip with several stops in the background. Compare two planning strategies on cost, rest and travel time.',
                 'Weigh the tradeoffs of keeping a cache versus computing values on demand.',
                 'Compare two approaches to studying a new language given limited time and no budget.'):
        yield '', '', text, 'analysis', None
    for text in ('Create a task to compare competing designs.', 'Compare prices online and email a report.',
                 'Compare the weather in Portland and Boston and book the cheaper flight.',
                 'Take me to the nearest gas station.', 'Tell me my favorite band.',
                 'Set a reminder to check the forecast.', 'Where did I park?',
                 'Do I have meetings today?', 'Who just emailed me?', 'Turn on the lamp.',
                 'How do clouds form?', 'What happened to my grocery order?',
                 'Get the weather and send it to someone.', 'Cancel the current route.',
                 'What is next on my schedule?', 'Any calls this afternoon?', 'How many appointments today?',
                 'When is my next meeting with the software team?'):
        yield '', '', text, 'none', None


def variants(seed):
    """Generate new context switches, corrections and unsupported requests without real data."""
    rng = random.Random(seed)
    cities = rng.sample(['Boulder', 'Nashville', 'Barcelona', 'Honolulu', 'Phoenix', 'Brisbane',
                         'Vancouver', 'Detroit', 'Toronto', 'Stockholm', 'Copenhagen', 'Oslo'], 8)
    for old, new in zip(cities[::2], cities[1::2]):
        when = rng.choice(('today', 'tomorrow'))
        event = rng.choice(('sunrise', 'sunset'))
        yield ('Pick a place to visit.', old + '.', f'When is {event} there {when}? Actually use {new}.',
               'weather', (new, when, event))
        yield (f'What is the weather in {old}?', 'Sunny.', f'How humid is it in {new} right now?',
               'weather', (new, 'now', 'humidity'))
    for state in rng.sample(['running', 'completed', 'failed', 'interrupted'], 4):
        project = rng.choice(['Sequoia', 'Prism', 'Delta', 'Orbit'])
        yield ('', '', f'For project {project}, how many T3 threads have a status of {state}?',
               'activity', dict(status=state, project=project, group_by='count'))
        item = rng.choice(['client calls', 'meetings', 'appointments', 'calendar events'])
        yield (f'Which T3 threads are {state}?', 'Three.', f'How many {item} do I have tomorrow?', 'none', None)


def summarize(results):
    timings = sorted(ms for ok, ms in results)
    return dict(total=len(results), passed=sum(ok for ok, ms in results),
                median_ms=statistics.median(timings), p95_ms=timings[math.ceil(len(timings)*.95)-1])


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', type=int, help='Add 16 reproducible, varied cases')
    parser.add_argument('--report', type=Path, help='Write aggregate JSON without transcripts')
    parser.add_argument('--max-p95-ms', type=int, help='Fail if p95 exceeds this budget')
    args = parser.parse_args()
    if args.report and (args.report.exists() or args.report.is_symlink()):
        parser.error('Choose a new report path.')
    config = json.loads((Path.home() / '.config/hermes-voice/service.json').read_text())
    trial = FishTrial(dict(OPENAI_API_KEY=config['OPENAI_API_KEY'], FISH_TRIAL_DB=':memory:',
                           VOICE_DIRECT_T3_ENABLED=True))
    actions = LiveActions(trial, 'America/New_York')
    semaphore = asyncio.Semaphore(3)
    try:
        async with ClientSession() as http:
            async def evaluate(index, first, reply, text, expected, args):
                turns = [{'role': 'user', 'content': first}, {'role': 'assistant', 'content': reply}] if first else []
                turns.append({'role': 'user', 'content': text})
                async with semaphore:
                    start = time.monotonic()
                    try:
                        result = await actions.predict_lookup(http, turns, strict=True)
                    except Exception as error:
                        print('Probe failure', index, type(error).__name__)
                        result = {'intent': 'error'}
                    elapsed = round((time.monotonic() - start) * 1000)
                actual = result.get('live_tool') or result.get('intent', 'none')
                passed = actual == expected
                if expected == 'activity':
                    passed &= result.get('search') == args
                elif expected == 'weather':
                    places = result.get('places') or [result.get('place')]
                    city, period, metric = args
                    passed &= len(places) == 1 and city.casefold() in str(places[0]).casefold()
                    if metric in ('sunrise', 'sunset', 'humidity', 'uv_index', 'wind_speed'):
                        passed &= result.get('direct_fields') == dict(period=period, metrics=[metric])
                    else:
                        expected_summary = dict(period=period, question=metric) if metric else None
                        passed &= result.get('summary') == expected_summary
                        if not metric:
                            passed &= 'direct_fields' not in result
                if not passed:
                    print('Mismatch', index, text, expected, args, actual, result.get('search'), result.get('summary'), result.get('places'), result.get('direct_fields'))
                return passed, elapsed

            rows = list(cases(datetime.now(actions.zone)))
            if args.seed is not None:
                rows.extend(variants(args.seed))
            results = await asyncio.gather(*(evaluate(i, *row) for i, row in enumerate(rows)))
            report = dict(summarize(results), seed=args.seed)
            print(json.dumps(report))
            if args.report:
                with args.report.open('x') as output:
                    output.write(json.dumps(report, indent=2) + '\n')
            return int(report['passed'] != report['total'] or
                       (args.max_p95_ms is not None and report['p95_ms'] > args.max_p95_ms))
    finally:
        actions.close()
        trial.db.close()


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
