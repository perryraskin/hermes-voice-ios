"""Opt-in billable lookup evaluation. Synthetic turns only, no tool execution."""
import asyncio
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


async def main():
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

            results = await asyncio.gather(*(evaluate(i, *row) for i, row in
                                             enumerate(cases(datetime.now(actions.zone)))))
            print('Passed', sum(ok for ok, _ in results), '/', len(results),
                  'median ms', statistics.median(ms for _, ms in results))
            return int(not all(ok for ok, _ in results))
    finally:
        actions.close()
        trial.db.close()


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
