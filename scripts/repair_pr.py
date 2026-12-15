"""Publish only reproduced, tested Voice startup repairs. No release or upload."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.request import Request, urlopen
from uuid import UUID

REPO = 'perryraskin/hermes-voice-ios'
REMOTE = 'git@github.com:' + REPO + '.git'
SOURCES = {'Shared/TalkIntent.swift', 'Sources/HermesApp.swift', 'Sources/SystemCalls.swift',
           'Sources/FishVoiceTransport.swift', 'Sources/StartupDiagnostics.swift'}
TEST = re.compile(r'Tests/StartupRegression[A-Za-z0-9]{0,60}Tests\.swift')


def output(cwd, *args):
    return subprocess.check_output(args, cwd=cwd, text=True, timeout=120).strip()


def prepare(directory):
    candidate = directory / 'candidate'
    subprocess.run(['git', 'clone', '--quiet', '--single-branch', '--branch', 'main',
                    REMOTE, candidate], check=True, timeout=180)
    subprocess.run(['git', 'clone', '--quiet', '--no-hardlinks', candidate, directory / 'source'],
                   check=True, timeout=120)


def allowed(files):
    extra = files - SOURCES
    return len(extra) == 1 and bool(files & SOURCES) and bool(TEST.fullmatch(next(iter(extra))))


def changes(source, candidate):
    base = output(candidate, 'git', 'rev-parse', 'HEAD')
    if output(source, 'git', 'rev-parse', 'HEAD') != base:
        return set()
    files = set(output(source, 'git', 'diff', '--name-only', 'HEAD').splitlines())
    files.update(output(source, 'git', 'ls-files', '--others', '--exclude-standard').splitlines())
    if not allowed(files) or (candidate / next(iter(files - SOURCES))).exists():
        return set()
    for name in files:
        path = source / name
        if (not path.is_file() or path.resolve() != source.resolve() / name or path.stat().st_size > 512000
                or path.stat().st_mode & 0o111):
            return set()
    return files


def swift(candidate, device, phase, suite):
    subprocess.run(['xcodegen', 'generate'], cwd=candidate, check=True, timeout=60)
    args = ['xcodebuild', 'test', '-project', 'HermesVoice.xcodeproj', '-scheme', 'HermesVoice',
            '-destination', 'platform=iOS Simulator,id=' + device, '-parallel-testing-enabled', 'NO',
            '-maximum-concurrent-test-simulator-destinations', '1']
    if phase == 'before':
        args += ['-only-testing:HermesVoiceTests/' + suite]
    path = candidate.parent / (phase + '.log')
    with path.open('w') as log:
        result = subprocess.run(args, cwd=candidate, stdout=log, stderr=subprocess.STDOUT, timeout=1500)
    return result.returncode, path.read_text(errors='replace')


def failed_tests(log, suite):
    return set(re.findall(rf"Test Case '([^'\n]*{suite}[^'\n]*)' failed", log))


def verify(candidate, config, files, log):
    directory = candidate.parent
    source = directory / 'source'
    shutil.copyfile(config['xcconfig'], candidate / 'Local.xcconfig')
    test = next(iter(files - SOURCES))
    suite = Path(test).stem
    shutil.copyfile(source / test, candidate / test)
    code, before = swift(candidate, config['device'], 'before', suite)
    failed = failed_tests(before, suite)
    if not code or not failed or test + ':' not in before:
        raise ValueError('Regression did not reproduce on main')
    for name in files - {test}:
        shutil.copyfile(source / name, candidate / name)
    subprocess.run(['git', 'add', '--', *sorted(files)], cwd=candidate, check=True)
    subprocess.run(['git', 'diff', '--cached', '--check'], cwd=candidate, check=True)
    tree = output(candidate, 'git', 'write-tree')
    code, after = swift(candidate, config['device'], 'after', suite)
    if code or '** TEST SUCCEEDED **' not in after or "' skipped (" in after or not all(
            "Test Case '" + case + "' passed" in after for case in failed):
        raise ValueError('Swift suite or regression failed')
    backend = subprocess.run([config['python'], '-m', 'unittest', 'discover', '-v'],
                             cwd=candidate / 'server', stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, timeout=600)
    log.write(backend.stdout)
    if backend.returncode or 'skipped=' in backend.stdout or not re.search(r'Ran [1-9]\d* tests? in ', backend.stdout):
        raise ValueError('Backend suite failed or empty')
    subprocess.run(['python3', 'scripts/package_release.py', 'build', directory / 'HermesVoice.ipa'],
                   cwd=candidate, stdout=log, stderr=subprocess.STDOUT, timeout=1500, check=True)
    if output(candidate, 'git', 'write-tree') != tree or output(candidate, 'git', 'diff', '--name-only'):
        raise ValueError('Candidate changed during verification')
    return tree


def publish(directory, config, log):
    candidate = directory / 'candidate'
    files = changes(directory / 'source', candidate)
    if not files:
        log.write('No eligible startup repair. Kept source and report locally.\n')
        return
    base = output(candidate, 'git', 'rev-parse', 'HEAD')
    tree = verify(candidate, config, files, log)
    title = 'Fix reproduced Voice startup failure'
    output(candidate, 'git', 'commit', '-m', title)
    head = output(candidate, 'git', 'rev-parse', 'HEAD')
    if output(candidate, 'git', 'rev-parse', 'HEAD^{tree}') != tree:
        raise ValueError('Commit differs from tested tree')
    branch = 'voice/repair-' + head[:12]
    output(candidate, 'git', 'push', 'origin', head + ':refs/heads/' + branch)
    body = ('Automated Voice repair. A new XCTest failed on main and passed with the fix. '
            'Full serial simulator and backend tests passed. Coot signed IPA verified locally. '
            'No upload or deployment. Tested commit ' + head + ' against ' + base + '.')
    url = output(candidate, 'gh', 'pr', 'create', '--repo', REPO, '--head', branch,
                 '--base', 'main', '--title', title, '--body', body)
    if not re.fullmatch('https://github.com/' + REPO + r'/pull/\d+', url):
        raise ValueError('Unexpected PR URL')
    job = dict(head=head, base=base, branch=branch, url=url, created=time.time())
    (directory / 'pending.json').write_text(json.dumps(job))


def decision(job, pr):
    if (pr['state'] != 'OPEN' or pr['isDraft'] or pr['baseRefName'] != 'main'
            or pr['headRefName'] != job['branch'] or pr['headRefOid'] != job['head']
            or pr['baseRefOid'] != job['base'] or pr['isCrossRepository']
            or pr['reviewDecision'] == 'CHANGES_REQUESTED'
            or any(r['state'] == 'CHANGES_REQUESTED' for r in pr['reviews'])):
        return 'review'
    for check in pr['statusCheckRollup']:
        status = check.get('conclusion') if 'conclusion' in check else check.get('state')
        if status in ('FAILURE', 'ERROR', 'CANCELLED', 'TIMED_OUT', 'ACTION_REQUIRED'):
            return 'review'
        if status != 'SUCCESS':
            return 'wait'
    if (pr['mergeStateStatus'] != 'CLEAN' or pr['mergeable'] != 'MERGEABLE'
            or pr['reviewDecision'] not in ('', None, 'APPROVED')):
        return 'wait'
    return 'merge'


PR_FIELDS = ('state,isDraft,baseRefName,headRefName,headRefOid,baseRefOid,isCrossRepository,'
             'reviewDecision,reviews,statusCheckRollup,mergeStateStatus,mergeable,mergeCommit')


def record_merge(path, job, pr):
    # A maintainer can merge between ticks or after the CLI times out.
    if (pr['state'] != 'MERGED' or not (pr.get('mergeCommit') or {}).get('oid')
            or pr['headRefOid'] != job['head'] or pr['baseRefName'] != 'main'
            or pr['isCrossRepository'] or pr['headRefName'] != job['branch']):
        return False
    receipt = dict(job, state='MERGED', mergeCommit=pr['mergeCommit'], confirmed=time.time())
    temp = path.with_name('merged.tmp')
    temp.write_text(json.dumps(receipt))
    temp.replace(path.with_name('merged.json'))
    path.unlink()
    return True


def reconcile(state):
    root = state / 'repairs'
    for path in sorted(root.glob('*/pending.json')) + sorted(root.glob('*/review.json')):
        manual = path.name == 'review.json'
        if manual and (not path.with_name('attempts.json').exists()
                       or time.time() - path.stat().st_mtime < 900):
            continue
        job = json.loads(path.read_text())
        age = time.time() - job['created']
        if age < 60:
            continue
        pr = json.loads(output(state, 'gh', 'pr', 'view', job['url'], '--json', PR_FIELDS))
        if record_merge(path, job, pr):
            continue
        if manual:
            if pr['state'] != 'OPEN' or pr['headRefOid'] != job['head']:
                path.rename(path.with_name('unlinked.json'))
            else:
                path.touch()
            continue
        action = decision(job, pr)
        if action == 'wait' and age < 86400:
            continue
        if action == 'merge' and age < 86400:
            output(state, 'gh', 'pr', 'merge', job['url'], '--squash', '--match-head-commit', job['head'])
            merged = json.loads(output(state, 'gh', 'pr', 'view', job['url'], '--json', PR_FIELDS))
            record_merge(path, job, merged)
        else:
            path.rename(path.with_name('review.json'))


def superlog(config, endpoint, body=None):
    url = config['api'] + '/api/projects/' + str(UUID(config['project'])) + '/incidents' + endpoint
    request = Request(url, headers={'Origin': config['origin'], 'Content-Type': 'application/json'},
                      method='PATCH' if body else 'GET', data=json.dumps(body).encode() if body else None)
    with urlopen(request, timeout=10) as response:
        return json.load(response)


def matches(detail, link):
    incident = detail['incident']
    issues = detail['issues']
    if (incident['service'] != 'hermes-voice-ios' or incident.get('mergedIntoId')
            or not issues or len(issues) != incident['issueCount'] or link['build'] == '0'):
        return False
    for issue in issues:
        attrs = (issue.get('lastSample') or {}).get('logAttrs') or {}
        if (issue['service'] != incident['service'] or issue['status'] != incident['status']
                or issue['exceptionType'] != 'VoiceStartup.' + link['stage']
                or attrs.get('stage') != link['stage'] or attrs.get('build') != link['build']
                or attrs.get('origin') != 'intent' or attrs.get('id') not in link['ids']
                or attrs.get('result') not in ('failed', 'interrupted')):
            return False
    return True


def resolve(config, link):
    resolved = []
    for row in superlog(config, '?status=all&limit=200'):
        item = row['incident']
        if item['service'] != 'hermes-voice-ios' or item['status'] not in ('open', 'resolved'):
            continue
        endpoint = '/' + str(UUID(item['id']))
        detail = superlog(config, endpoint)
        if not matches(detail, link):
            continue
        if detail['incident']['status'] == 'open':
            superlog(config, endpoint, {'status': 'resolved', 'resolution': 'problem_resolved'})
            detail = superlog(config, endpoint)
        if detail['incident']['status'] != 'resolved' or not matches(detail, link):
            raise ValueError('Resolution not confirmed')
        resolved.append(item['id'])
    return resolved


def sync_resolutions(state, config):
    for path in (state / 'repairs').glob('*/merged.json'):
        link = path.with_name('attempts.json')
        receipt = path.with_name('superlog.json')
        if not link.exists() or receipt.exists():
            continue
        try:
            job = json.loads(path.read_text())
            if job['state'] != 'MERGED' or not job['mergeCommit']['oid']:
                continue
            ids = resolve(config, json.loads(link.read_text()))
            if ids or time.time() - job['confirmed'] > 86400:
                result = dict(pr=job['url'], commit=job['mergeCommit']['oid'], incidents=ids,
                              status='resolved' if ids else 'needs_review')
                temp = receipt.with_suffix('.tmp')
                temp.write_text(json.dumps(result))
                temp.replace(receipt)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print('Superlog resolution will retry:', type(error).__name__, file=sys.stderr)
