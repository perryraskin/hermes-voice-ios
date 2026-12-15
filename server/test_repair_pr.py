from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = spec_from_file_location('repair_pr', Path(__file__).parents[1] / 'scripts/repair_pr.py')
repair = module_from_spec(spec)
spec.loader.exec_module(repair)


class RepairTest(unittest.TestCase):
    def setUp(self):
        self.job = dict(head='abc', base='def', branch='voice/repair-abc', created=100,
                        url='https://github.com/' + repair.REPO + '/pull/123')
        self.pr = dict(state='OPEN', headRefOid='abc', baseRefOid='def', baseRefName='main',
                       headRefName=self.job['branch'], isCrossRepository=False, isDraft=False,
                       reviews=[], reviewDecision='', statusCheckRollup=[],
                       mergeStateStatus='CLEAN', mergeable='MERGEABLE')

    def test_requires_source_and_new_regression(self):
        pair = {'Sources/SystemCalls.swift', 'Tests/StartupRegressionTimeoutTests.swift'}
        self.assertTrue(repair.allowed(pair))
        for other in ['Tests/VoiceTests.swift', 'server/app.py', 'scripts/package_release.py',
                      'Local.xcconfig', 'Sources/../X.swift', '.github/workflows/ci.yml']:
            self.assertFalse(repair.allowed(pair | {other}))
        for item in pair:
            self.assertFalse(repair.allowed({item}))

    def test_only_tested_pair_can_merge(self):
        self.assertEqual(repair.decision(self.job, self.pr), 'merge')
        for field, value in [('headRefOid', 'new'), ('baseRefOid', 'new'), ('baseRefName', 'other'),
                             ('headRefName', 'other'), ('isCrossRepository', True), ('isDraft', True),
                             ('state', 'CLOSED'), ('reviewDecision', 'REVIEW_REQUIRED'),
                             ('reviews', [{'state': 'CHANGES_REQUESTED'}]),
                             ('mergeStateStatus', 'BLOCKED'), ('mergeable', 'CONFLICTING')]:
            with self.subTest(field=field):
                self.assertNotEqual(repair.decision(self.job, {**self.pr, field: value}), 'merge')

    def test_every_reported_check_must_pass(self):
        for status in ['SUCCESS', 'PENDING', 'FAILURE', 'ERROR', 'SKIPPED', 'CANCELLED', None]:
            for key in ['state', 'conclusion']:
                self.pr['statusCheckRollup'] = [{'state': 'SUCCESS'}, {key: status}]
                self.assertEqual(repair.decision(self.job, self.pr) == 'merge', status == 'SUCCESS')

    def test_reconcile_waits_then_merges_exact_commit_once(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(repair, 'output') as run, \
                patch.object(repair.time, 'time') as clock:
            root = Path(tmp)
            directory = root / 'repairs/123-transport'
            directory.mkdir(parents=True)
            pending = directory / 'pending.json'
            pending.write_text(json.dumps(self.job))
            clock.return_value = 140
            repair.reconcile(root)
            run.assert_not_called()
            clock.return_value = 180
            run.side_effect = [json.dumps({**self.pr, 'statusCheckRollup': [{'state':'PENDING'}]}),
                               json.dumps(self.pr), '', '{"state":"MERGED","mergeCommit":{"oid":"ghi"}}']
            repair.reconcile(root)
            self.assertTrue(pending.exists())
            repair.reconcile(root)
            repair.reconcile(root)
            self.assertEqual(run.call_count, 4)
            self.assertEqual(run.call_args_list[2].args[1:], ('gh','pr','merge',self.job['url'],
                                                              '--squash','--match-head-commit','abc'))
            self.assertTrue((directory / 'merged.json').exists())
            self.assertFalse(pending.exists())

    def test_no_push_when_verification_fails(self):
        with patch.object(repair, 'changes', return_value={'Sources/SystemCalls.swift'}), \
                patch.object(repair, 'verify', side_effect=subprocess.CalledProcessError(1, 'test')), \
                patch.object(repair, 'output', return_value='abc') as run:
            with self.assertRaises(subprocess.CalledProcessError):
                repair.publish(Path('/tmp/test'), {}, None)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[1:], ('git', 'rev-parse', 'HEAD'))

    def test_publish_pushes_only_verified_tree_to_local_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate = root / 'candidate'
            source = root / 'source'
            remote = root / 'test.git'

            def git(*args, cwd=root):
                return subprocess.check_output(['git', *args], cwd=cwd, text=True).strip()

            git('init', '--bare', '-q', str(remote))
            git('init', '-q', '-b', 'main', str(candidate))
            git('config', 'user.email', 'test@example.invalid', cwd=candidate)
            git('config', 'user.name', 'Test', cwd=candidate)
            git('remote', 'add', 'origin', str(remote), cwd=candidate)
            name = 'Sources/SystemCalls.swift'
            test = 'Tests/StartupRegressionTimeoutTests.swift'
            (candidate / 'Sources').mkdir()
            (candidate / name).write_text('// before\n')
            git('add', name, cwd=candidate)
            git('commit', '-qm', 'initial', cwd=candidate)
            git('clone', '-q', str(candidate), str(source))
            (source / 'Tests').mkdir()
            (source / test).write_text('// new test\n')
            (source / name).write_text('// after\n')
            base = git('rev-parse', 'HEAD', cwd=candidate)
            original = repair.output

            def fake_gh(cwd, *args):
                if args[0] == 'gh':
                    self.assertEqual(args[1:3], ('pr', 'create'))
                    self.assertIn(repair.REPO, args)
                    return self.job['url']
                return original(cwd, *args)

            case = '-[HermesVoiceTests.StartupRegressionTimeoutTests testRetry]'
            red = (65, f"{test}:12: error: XCTAssert failed\nTest Case '{case}' failed")
            green = (0, f"Test Case '{case}' passed\n** TEST SUCCEEDED **")
            real_run = subprocess.run

            def fake_build(args, **kwargs):
                if args[0] == 'python3':
                    return subprocess.CompletedProcess(args, 0, 'Ran 10 tests in 0.1s\nOK')
                return real_run(args, **kwargs)

            with patch.object(repair, 'output', side_effect=fake_gh), \
                    patch.object(repair, 'swift', side_effect=[red, green]), \
                    patch.object(repair.subprocess, 'run', side_effect=fake_build), \
                    (root / 'test.log').open('w') as log:
                (candidate / 'Tests').mkdir()
                (candidate / 'server').mkdir()
                repair.publish(root, dict(device='test', python='python3', xcconfig=source / name), log)
            job = json.loads((root / 'pending.json').read_text())
            self.assertEqual(job['base'], base)
            self.assertEqual(git('rev-parse', job['branch'], cwd=remote), job['head'])
            self.assertEqual(git('show', job['head'] + ':' + name, cwd=remote), '// after')
