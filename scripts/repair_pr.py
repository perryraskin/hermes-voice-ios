"""Publish only reproduced, tested Voice startup repairs. No release or upload."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import time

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


def reconcile(state):
    for path in sorted((state / 'repairs').glob('*/pending.json')):
        job = json.loads(path.read_text())
        age = time.time() - job['created']
        if age < 60:
            continue
        fields = ('state,isDraft,baseRefName,headRefName,headRefOid,baseRefOid,isCrossRepository,'
                  'reviewDecision,reviews,statusCheckRollup,mergeStateStatus,mergeable')
        pr = json.loads(output(state, 'gh', 'pr', 'view', job['url'], '--json', fields))
        action = decision(job, pr)
        if action == 'wait' and age < 86400:
            continue
        if action == 'merge' and age < 86400:
            output(state, 'gh', 'pr', 'merge', job['url'], '--squash', '--match-head-commit', job['head'])
            merged = json.loads(output(state, 'gh', 'pr', 'view', job['url'], '--json', 'state,mergeCommit'))
            if merged['state'] != 'MERGED':
                continue
            path.with_name('merged.json').write_text(json.dumps(dict(job, **merged)))
            path.unlink()
        else:
            path.rename(path.with_name('review.json'))
