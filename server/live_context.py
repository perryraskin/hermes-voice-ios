"""Read-only, bounded context for GPT Live client delegations."""
import json
from datetime import datetime, timedelta
from pathlib import Path

ROUTING = """For GPT Live, these additional capabilities are available:
For a general recap of work today (including T3), return {"intent":"today"}.
For other questions about recent work, specific T3 threads or job status return {"intent":"activity"}.
For questions requiring remembered preferences or personal facts return {"intent":"memory"}.
For a concrete request to assign background work, return {"intent":"draft"}. This only proposes work.
Never draft for a question, hypothetical, cancellation, acknowledgement or a supported phone action.
Use the regular phone intents for Maps, reminders, weather and lights, including corrections.
For ordinary conversation return {"intent":"none"}."""


def activity_snapshot(briefing, today):
    # The host briefing covers 48 hours and labels updates in the host's local timezone.
    generated = datetime.fromisoformat(briefing['generated']).astimezone()
    dates = {day.strftime('%a'): day for day in
             (generated.date() - timedelta(days=i) for i in range(3))}
    jobs = []
    for row in briefing['jobs'][:12]:
        day, clock = row['updated'].split(' ', 1)
        date = dates[day]
        label = 'today' if date == today else 'yesterday' if date == today - timedelta(days=1) else date.isoformat()
        job = {k: str(row[k])[:120] for k in ('project', 'title', 'status')}
        jobs.append(dict(job, updated=label + ' ' + clock[:12]))
    return {'today': today.isoformat(), 'snapshot_time': generated.isoformat(), 'recent_T3_jobs': jobs}


def lookup(kind, config):
    home = Path.home() / '.hermes/profiles/voice'
    try:
        if kind == 'activity' and config.get('VOICE_DIRECT_T3_ENABLED') is True:
            path = Path(config.get('VOICE_BRIEFING_JSON', home / 'briefing/briefing.json'))
            briefing = json.loads(path.read_text())
            return activity_snapshot(briefing, datetime.now().date())
        if kind == 'memory':
            return {'voice_memory': [(home / 'memories' / name).read_text()[:1500]
                                     for name in ('MEMORY.md', 'USER.md')]}
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return {'unavailable': kind}


def today_summary(snapshot):
    if 'recent_T3_jobs' not in snapshot:
        return "I couldn't read the T3 briefing."
    jobs = [job for job in snapshot['recent_T3_jobs'] if job['updated'].startswith('today ')]
    if not jobs:
        return "I don't see updates from today in the latest T3 briefing."
    items = [f"{job['title']} ({job['status']})" for job in jobs[:2]]
    return "Today's latest T3 updates include " + ' and '.join(items) + '.'
