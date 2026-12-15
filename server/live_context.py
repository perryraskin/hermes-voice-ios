"""Read-only, bounded context for GPT Live client delegations."""
import json
from pathlib import Path

ROUTING = """For GPT Live, these additional capabilities are available:
For questions about recent work, today's activity, T3 threads or job status return {"intent":"activity"}.
For questions requiring remembered preferences or personal facts return {"intent":"memory"}.
For a concrete request to assign background work, return {"intent":"draft"}. This only proposes work.
Never draft for a question, hypothetical, cancellation, acknowledgement or a supported phone action.
Use the regular phone intents for Maps, reminders, weather and lights, including corrections.
For ordinary conversation return {"intent":"none"}."""


def lookup(kind, config):
    home = Path.home() / '.hermes/profiles/voice'
    try:
        if kind == 'activity' and config.get('VOICE_DIRECT_T3_ENABLED') is True:
            path = Path(config.get('VOICE_BRIEFING_JSON', home / 'briefing/briefing.json'))
            briefing = json.loads(path.read_text())
            jobs = [{k: str(row[k])[:120] for k in ('project', 'title', 'status', 'updated')}
                    for row in briefing['jobs'][:12]]
            return {'snapshot_time': briefing['generated'], 'recent_T3_jobs': jobs}
        if kind == 'memory':
            return {'voice_memory': [(home / 'memories' / name).read_text()[:1500]
                                     for name in ('MEMORY.md', 'USER.md')]}
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return {'unavailable': kind}
