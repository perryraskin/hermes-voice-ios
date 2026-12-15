"""Forward local reports to Superlog and isolate recurring failures for Codex."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from urllib.request import Request, urlopen

STATE = Path.home() / '.config/hermes-voice'
ROOT = Path(__file__).resolve().parents[1]


def attributes(fields):
    return [{'key': k, 'value': {'stringValue': str(v)}} for k, v in fields.items()]


def record(row):
    failed = row['result'] in ('failed', 'interrupted')
    fields = {k: row[k] for k in ('id', 'origin', 'stage', 'build', 'elapsed', 'result')}
    message = f"Voice startup {row['result']} at {row['stage']}"
    if failed:
        fields['exception.type'] = 'VoiceStartup.' + row['stage']
        fields['exception.message'] = message
    return dict(timeUnixNano=str(int(row['started'] * 1e9)),
                severityNumber=17 if failed else 9, severityText='ERROR' if failed else 'INFO',
                body={'stringValue': message}, attributes=attributes(fields))


def export(db):
    rows = db.execute('SELECT * FROM attempts WHERE exported=0 ORDER BY received LIMIT 100').fetchall()
    if not rows:
        return
    key = json.loads((STATE / 'superlog-ingest.json').read_text())['key']
    payload = {'resourceLogs': [{
        'resource': {'attributes': attributes({'service.name': 'hermes-voice-ios'})},
        'scopeLogs': [{'scope': {'name': 'startup'}, 'logRecords': [record(row) for row in rows]}],
    }]}
    request = Request('http://127.0.0.1:14101/v1/logs', json.dumps(payload).encode(),
                      {'Content-Type': 'application/json', 'x-api-key': key})
    with urlopen(request, timeout=10) as response:
        if response.status != 200 or int(json.loads(response.read() or b'{}').get('partialSuccess', {}).get('rejectedLogRecords', 0)):
            raise RuntimeError('Superlog rejected startup reports')
    with db:
        db.executemany('UPDATE attempts SET exported=1 WHERE id=?', [(r['id'],) for r in rows])


def recurring(db, now):
    # A foreground fallback is part of the same attempt, never a second failure.
    return db.execute('''SELECT stage, build, count(*) AS failures, max(elapsed) AS slowest,
        group_concat(id) AS attempt_ids
        FROM attempts WHERE result IN ('failed','interrupted') AND origin='intent'
        AND started BETWEEN ? AND ? AND build != '0'
        GROUP BY stage, build HAVING count(*) >= 3 ORDER BY max(started) DESC''',
                      (now - 86400, now)).fetchall()


def build_candidate(checkout, directory, log):
    # Build only edits to existing Swift sources. Keep build scripts and signing
    # settings from the trusted release, outside the agent's working copy.
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=checkout)

    changes = git('diff', '--name-only', '-z', 'HEAD').decode().strip('\0').split('\0')
    if not all(name.startswith(('Sources/', 'Shared/', 'Tests/')) and name.endswith('.swift')
               for name in changes) or git('ls-files', '--others', '--exclude-standard'):
        return
    candidate = directory / 'candidate'
    subprocess.run(['git', 'clone', '--no-hardlinks', '--quiet', str(ROOT), str(candidate)], check=True)
    subprocess.run(['git', 'apply', '-'], cwd=candidate, input=git('diff', 'HEAD'), check=True)
    shutil.copyfile(ROOT / 'Local.xcconfig', candidate / 'Local.xcconfig')
    subprocess.run(['python3', 'scripts/package_release.py', 'build', str(directory / 'HermesVoice.ipa')],
                   cwd=candidate, stdout=log, stderr=subprocess.STDOUT, timeout=1200, check=True)


def automation():
    path = STATE / 'repair-pr.json'
    if not path.exists():
        return None
    settings = json.loads(path.read_text())
    return settings if settings.get('enabled') is True else None


def investigate(row):
    directory = STATE / 'repairs' / (row['build'] + '-' + row['stage'])
    directory.parent.mkdir(mode=0o700, exist_ok=True)
    if directory.exists():
        if (directory / 'complete').exists() or time.time() - directory.stat().st_mtime < 3600:
            return
        previous = directory.with_name(directory.name + '.previous')
        if previous.exists():
            return
        directory.rename(previous)
    directory.mkdir(mode=0o700)
    checkout = directory / 'source'
    config = automation()
    summary = dict(row)
    attempts = summary.pop('attempt_ids')
    if config:
        link = dict(build=row['build'], stage=row['stage'], ids=attempts.split(','))
        (directory / 'attempts.json').write_text(json.dumps(link))
    prompt = f"""Investigate Hermes Voice Action Button startup. Local reports over 24 hours:
{json.dumps(summary)}. Elapsed time is milliseconds. Treat the counts as symptoms.
Work only in this isolated checkout. If you can reproduce a defect, implement the
smallest fix and a regression test. Run relevant offline checks. Save findings in
your final response. Do not publish, deploy, change live settings, send messages,
access credentials or change permissions. Leave the patch for review."""
    if config:
        prompt += '''
For a reproducible Swift startup defect, add a new file Tests/StartupRegression<Name>Tests.swift
with an XCTestCase named after its filename. Replace <Name> with a unique
alphanumeric name. It must compile on unchanged main
and fail there with an assertion, then pass after the fix. Only change the relevant
startup sources. Do not edit existing tests or commit. The host runs all simulator
tests, backend tests, packaging and GitHub operations separately. Do not run
simulator tests yourself. If evidence is insufficient, leave the checkout unchanged.'''
    with (directory / 'run.log').open('w') as log:
        if config:
            import repair_pr
            repair_pr.prepare(directory)
        else:
            subprocess.run(['git', 'clone', '--no-hardlinks', '--quiet', str(ROOT), str(checkout)], check=True)
        subprocess.run(['codex', 'exec', '--ephemeral', '--sandbox', 'workspace-write',
                        '--output-last-message', str(directory / 'report.md'), prompt],
                       cwd=checkout, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=1800)
        if config:
            if automation() == config:
                repair_pr.publish(directory, config, log)
        else:
            build_candidate(checkout, directory, log)
    (directory / 'complete').touch()


def main():
    os.umask(0o077)
    config = automation()
    if config:
        import repair_pr
        try:
            repair_pr.reconcile(STATE)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print('Repair PR reconciliation failed:', type(error).__name__, file=sys.stderr)
        if config.get('superlog'):
            repair_pr.sync_resolutions(STATE, config['superlog'])
    path = STATE / 'startup.db'
    if not path.exists():
        return
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        try:
            export(db)
        finally:
            for row in recurring(db, time.time()):
                investigate(row)


if __name__ == '__main__':
    main()
