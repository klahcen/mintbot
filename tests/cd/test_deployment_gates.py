"""Focused offline tests: no SSH, Docker, credentials, or production access."""
import copy
import importlib.util
import json
import hashlib
import os
import subprocess
from contextlib import ExitStack
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT/path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


client = load('cd_client', 'scripts/ci/request-production-deploy.py')
host = load('cd_host', 'scripts/cloud/deploy-approved.py')
SHA = 'a' * 40
IMAGE = 'ghcr.io/klahcen/mintbot@sha256:' + 'b' * 64
OLD = 'ghcr.io/klahcen/mintbot@sha256:' + 'c' * 64


class DeploymentGates(unittest.TestCase):
    def setUp(self):
        self.env = dict(PRODUCTION_DEPLOY_ENABLED='true', GITHUB_REPOSITORY='klahcen/mintbot',
            GITHUB_REF='refs/heads/main', GITHUB_EVENT_NAME='workflow_dispatch',
            DEPLOY_AUTHORIZATION='DEPLOY_PAPER_ONLY', GITHUB_SHA=SHA, DEPLOY_IMAGE=IMAGE,
            CI_RUN_ID='123', GITHUB_RUN_ID='456', APPROVED_PRODUCTION_SHA=SHA,
            APPROVED_PRODUCTION_IMAGE=IMAGE)
        self.responses = {
            'git/ref/heads/main': {'object': {'sha': SHA}},
            'actions/workflows/ci.yml': {'id': 1},
            'actions/runs/123': dict(workflow_id=1, path='.github/workflows/ci.yml',
                head_repository={'full_name': 'klahcen/mintbot'}, head_sha=SHA,
                head_branch='main', event='push', status='completed', conclusion='success'),
            'actions/runs/123/jobs?per_page=100': {'total_count': 1,
                'jobs': [{'name': 'verify', 'conclusion': 'success'}]}}
        self.request = client.verify(self.env, self.responses.__getitem__)
        self.approval = dict(request=self.request, approved_at=1000, expires_at=2000,
            previous_image=OLD, installed_files={f: 'd'*64 for f in host.FILES},
            gates={g: dict(result='passed', file=g+'.json', sha256='e'*64) for g in host.GATES},
            backup_files={f: 'f'*64 for f in ['database.cms', 'evidence.cms', 'manifest.json']},
            backup_set='20261130T010000Z-abcdef12', backup_at=900)

    def test_exact_ci_and_approval_accepted(self):
        host.validate(self.request, self.approval, 1500)

    def test_missing_or_wrong_client_controls_rejected_before_api(self):
        for field, value in [('PRODUCTION_DEPLOY_ENABLED', 'false'),
                ('PRODUCTION_DEPLOY_ENABLED', ''), ('GITHUB_REPOSITORY', 'fork/mintbot'),
                ('GITHUB_REF', 'refs/heads/other'), ('GITHUB_EVENT_NAME', 'pull_request'),
                ('DEPLOY_AUTHORIZATION', ''), ('DEPLOY_IMAGE', 'mintbot:latest'),
                ('APPROVED_PRODUCTION_SHA', '0'*40), ('APPROVED_PRODUCTION_IMAGE', OLD),
                ('CI_RUN_ID', '../123')]:
            with self.subTest(field=field, value=value):
                env = self.env | {field: value}
                with self.assertRaises(ValueError):
                    client.verify(env, lambda _: self.fail('API must not be called'))

    def test_untrusted_failed_or_wrong_ci_rejected(self):
        for field, value in [('workflow_id', 2), ('path', '.github/workflows/other.yml'),
                ('head_repository', {'full_name': 'fork/mintbot'}), ('head_sha', '0'*40),
                ('head_branch', 'other'), ('event', 'pull_request'), ('status', 'in_progress'),
                ('conclusion', 'failure'), ('conclusion', 'cancelled')]:
            with self.subTest(field=field, value=value):
                responses = copy.deepcopy(self.responses)
                responses['actions/runs/123'][field] = value
                with self.assertRaises(ValueError):
                    client.verify(self.env, responses.__getitem__)

    def test_skipped_missing_or_truncated_jobs_rejected(self):
        for jobs in [{'total_count': 0, 'jobs': []},
                     {'total_count': 2, 'jobs': [{'name': 'verify', 'conclusion': 'success'}]},
                     {'total_count': 1, 'jobs': [{'name': 'verify', 'conclusion': 'skipped'}]}]:
            responses = self.responses | {'actions/runs/123/jobs?per_page=100': jobs}
            with self.assertRaises(ValueError):
                client.verify(self.env, responses.__getitem__)

    def test_main_advance_rejected(self):
        responses = self.responses | {'git/ref/heads/main': {'object': {'sha': '0'*40}}}
        with self.assertRaises(ValueError):
            client.verify(self.env, responses.__getitem__)

    def test_host_stale_future_or_expired_approval_rejected(self):
        for now in [999, 2000, 5000]:
            with self.assertRaises(ValueError):
                host.validate(self.request, self.approval, now)

    def test_host_missing_or_failed_gates_rejected(self):
        for name in host.GATES:
            approval = copy.deepcopy(self.approval)
            del approval['gates'][name]
            with self.assertRaises(ValueError):
                host.validate(self.request, approval, 1500)
            approval = copy.deepcopy(self.approval)
            approval['gates'][name]['result'] = 'blocked'
            with self.assertRaises(ValueError):
                host.validate(self.request, approval, 1500)

    def test_host_wrong_subject_and_backup_rejected(self):
        for field, value in [('previous_image', 'mintbot:latest'), ('backup_at', -100000),
                ('backup_at', 1600), ('backup_set', '../../private'), ('installed_files', {}),
                ('backup_files', {}), ('request', self.request | {'sha': '0'*40})]:
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    host.validate(self.request, self.approval | {field: value}, 1500)

    def test_disabled_host_cannot_invoke_docker(self):
        with patch.object(host.os, 'geteuid', return_value=0), \
             patch.object(host.sys, 'argv', ['broker']), \
             patch.object(host, 'maintenance_lock', return_value=ExitStack()), \
             patch.object(host, 'trusted', return_value=b'false'), \
             patch.object(host, 'command', side_effect=AssertionError('No Docker permitted')):
            with self.assertRaises(ValueError):
                host.deploy(self.request)

    def test_public_image_pointer_preserves_other_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = '# public config\nMINTBOT_IMAGE=' + OLD + '\nOTHER=keep\n'
            path = root/'cloud.env'
            path.write_text(source)
            path.chmod(0o600)
            with patch.object(host, 'ROOT', root), \
                 patch.object(host, 'trusted', side_effect=lambda p: p.read_bytes()):
                host.persist_image(IMAGE, OLD)
            self.assertEqual(path.read_text(), source.replace(OLD, IMAGE))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(root.iterdir()), [path])


class BrokerFailures(unittest.TestCase):
    # All host ownership checks and backup verification below are synthetic.
    # This fixture exercises later paths without claiming production readiness.
    def setUp(self):
        DeploymentGates.setUp(self)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(directory)/'stack'
        self.control = Path(directory)/'control'
        self.root.mkdir()
        (self.root/'private').mkdir()
        (self.root/'private/cloud-maintenance.lock').touch()
        (self.control/'evidence').mkdir(parents=True)
        self.stack.enter_context(patch.object(host, 'ROOT', self.root))
        self.stack.enter_context(patch.object(host, 'CONTROL', self.control))
        self.stack.enter_context(patch.object(host, 'trusted', side_effect=lambda p: p.read_bytes()))
        self.stack.enter_context(patch.object(host.os, 'geteuid', return_value=0))
        self.stack.enter_context(patch.object(host.sys, 'argv', ['broker']))
        self.stack.enter_context(patch.object(host.time, 'time', return_value=1500))
        (self.control/'enabled').write_bytes(b'true')
        for name in self.approval['installed_files']:
            path = self.root/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(('MINTBOT_IMAGE=' + OLD + '\n').encode())
            path.chmod(0o640)
            self.approval['installed_files'][name] = hashlib.sha256(path.read_bytes()).hexdigest()
        for name, gate in self.approval['gates'].items():
            report = dict(gate=name, result='passed', sha=SHA, image=IMAGE,
                backup_set=self.approval['backup_set'], backup_files=self.approval['backup_files'], previous_image=OLD)
            data = json.dumps(report).encode()
            (self.control/'evidence'/gate['file']).write_bytes(data)
            gate['sha256'] = hashlib.sha256(data).hexdigest()
        self.save_approval()
        self.calls = []
        self.updated = False
        self.after = 'candidate'
        self.failure = None
        self.health_failure = False
        self.candidate_id = 'sha256:' + '1'*64
        self.old_id = 'sha256:' + '2'*64
        self.references = dict(app=OLD, postgres='postgres@sha256:'+'d'*64, caddy='caddy@sha256:'+'e'*64)
        self.stack.enter_context(patch.object(host, 'command', side_effect=self.fake_command))

    def save_approval(self):
        (self.control/'approval.json').write_text(json.dumps(self.approval))

    def fake_command(self, args, env, timeout=180):
        self.calls.append(args)
        if 'config' in args:
            return json.dumps({'services': {
                'app': {'image': IMAGE, 'command': ['node', 'dist/scripts/cloud-runtime.js', 'server'],
                        'environment': {'MODE': 'paper', 'REAL_MARKET_PAPER': 'false', 'MONITOR_PROGRAMS': ''}},
                'postgres': {'image': self.references['postgres']},
                'caddy': {'image': self.references['caddy']}}}).encode()
        if 'ps' in args:
            if args[-1] == 'research':
                return b''
            if self.updated and args[-1] == 'app':
                if self.after == 'missing':
                    return b''
                if self.after == 'multiple':
                    return b'app other'
            return args[-1].encode()
        if args[:2] == ['docker', 'inspect']:
            name = args[-1]
            reference = self.references[name]
            image_id = self.old_id
            if name == 'app' and self.updated and self.after != 'old':
                reference = IMAGE
                image_id = self.candidate_id
                if self.after == 'wrong-id':
                    image_id = self.old_id
                if self.after == 'unknown':
                    reference = 'unapproved:latest'
            return json.dumps([{'Id': name, 'Image': image_id,
                'State': {'Running': self.after != 'stopped' or not self.updated,
                          'Health': {'Status': 'unhealthy' if self.updated and self.after == 'unhealthy' else 'healthy'}},
                'Config': {'Image': reference, 'Labels': {
                    'com.docker.compose.project': 'mintbot-cloud',
                    'com.docker.compose.service': name, 'com.docker.compose.oneoff': 'False'}}}]).encode()
        if args[:3] == ['docker', 'image', 'inspect']:
            return json.dumps([{'Id': self.candidate_id if args[-1] == IMAGE else self.old_id,
                'Config': {'Labels': {'org.opencontainers.image.revision': SHA}}}]).encode()
        if 'up' in args:
            self.updated = True
            if self.failure:
                raise self.failure
        if args[:2] == ['docker', 'exec'] and self.health_failure:
            raise subprocess.CalledProcessError(1, args)
        return b''

    def run_simulated(self):
        with patch.object(host, 'verify_backup'):
            host.deploy(self.request)

    def assert_incomplete(self):
        self.assertTrue((self.control/'in-progress.json').exists())
        self.assertFalse((self.control/'completed-456.json').exists())

    def test_unverified_backup_blocks_before_any_docker(self):
        with self.assertRaisesRegex(ValueError, 'not been independently verified'):
            host.deploy(self.request)
        self.assertEqual(self.calls, [])
        self.assertFalse((self.control/'consumed-456.json').exists())

    def test_claimed_backup_schema_encryption_and_names_cannot_enable_verifier(self):
        for claim in [dict(schemaVersion=1, encryption='CMS AES-256-GCM'),
                      dict(schemaVersion=999, encryption='unknown', verified=True),
                      dict(backup_files={'real-production-name.enc': 'f'*64})]:
            with self.subTest(claim=claim), self.assertRaises(ValueError):
                host.verify_backup(self.approval | claim)

    def test_missing_corrupt_or_wrong_subject_evidence_blocks_before_docker(self):
        path = self.control/'evidence/security.json'
        original = path.read_bytes()
        for data in [None, b'corrupt', json.dumps(dict(gate='security', result='passed',
                                                    sha='0'*40, image=IMAGE)).encode()]:
            with self.subTest(data=data):
                if data is None:
                    path.unlink()
                    error = FileNotFoundError
                else:
                    path.write_bytes(data)
                    self.approval['gates']['security']['sha256'] = hashlib.sha256(data).hexdigest()
                    self.save_approval()
                    error = ValueError
                with self.assertRaises(error):
                    self.run_simulated()
                self.assertEqual(self.calls, [])
                path.write_bytes(original)

    def test_simulated_success_consumes_once_app_only(self):
        self.run_simulated()
        self.assertFalse((self.control/'in-progress.json').exists())
        record = host.read_json((self.control/'completed-456.json').read_bytes())
        self.assertEqual(record['image_id'], self.candidate_id)
        before = len(self.calls)
        with self.assertRaises(ValueError):
            self.run_simulated()
        self.assertEqual(len(self.calls), before)
        updates = [c for c in self.calls if 'up' in c]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0][-1], 'app')
        for flag in ['--no-deps', '--no-build', '--pull', 'never', '--wait']:
            self.assertIn(flag, updates[0])
        self.assertIn(['docker', 'exec', 'app', 'node', 'dist/scripts/cloud-health.js'], self.calls)

    def test_compose_success_with_old_container_is_failure(self):
        self.after = 'old'
        with self.assertRaises(ValueError):
            self.run_simulated()
        self.assert_incomplete()
        self.assertIn(OLD, (self.root/'cloud.env').read_text())

    def test_unknown_missing_multiple_or_wrong_actual_image_is_failure(self):
        for state in ['unknown', 'missing', 'multiple', 'wrong-id']:
            with self.subTest(state=state):
                self.after = state
                with patch.object(host, 'persist_image') as persist:
                    with self.assertRaises(ValueError):
                        self.run_simulated()
                    persist.assert_not_called()
                self.assert_incomplete()
                # Test-only reset of synthetic temporary state for the next case.
                (self.control/'in-progress.json').unlink()
                (self.control/'consumed-456.json').unlink()
                self.updated = False

    def test_unhealthy_candidate_never_completed_but_pointer_reconciled(self):
        self.after = 'unhealthy'
        with self.assertRaises(ValueError):
            self.run_simulated()
        self.assert_incomplete()
        self.assertIn(IMAGE, (self.root/'cloud.env').read_text())

    def test_wait_timeout_reconciles_candidate_and_retains_failure(self):
        self.failure = subprocess.TimeoutExpired('synthetic compose', 240)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_simulated()
        self.assert_incomplete()
        self.assertIn(IMAGE, (self.root/'cloud.env').read_text())

    def test_compose_error_with_old_image_remains_failed(self):
        self.after = 'old'
        self.failure = subprocess.CalledProcessError(1, 'synthetic compose')
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_simulated()
        self.assert_incomplete()
        self.assertIn(OLD, (self.root/'cloud.env').read_text())

    def test_interruption_after_replacement_leaves_pending(self):
        self.failure = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_simulated()
        self.assert_incomplete()

    def test_authenticated_health_failure_leaves_pending(self):
        self.health_failure = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_simulated()
        self.assert_incomplete()

    def test_pending_blocks_even_a_different_run_before_docker(self):
        (self.control/'in-progress.json').write_bytes(b'{partial')
        self.request['deployment_run_id'] = '789'
        self.save_approval()
        with self.assertRaises(ValueError):
            self.run_simulated()
        self.assertEqual(self.calls, [])

    def test_partial_consumption_or_symlink_blocks_before_docker(self):
        receipt = self.control/'consumed-456.json'
        for data in [b'', b'{partial']:
            receipt.write_bytes(data)
            with self.assertRaises(ValueError):
                self.run_simulated()
            self.assertEqual(self.calls, [])
        receipt.unlink()
        receipt.symlink_to(self.control/'missing')
        with self.assertRaises(ValueError):
            self.run_simulated()
        self.assertEqual(self.calls, [])

    def test_receipt_durability_failure_prevents_compose(self):
        with patch.object(host, 'sync_directory', side_effect=OSError('synthetic fsync failure')):
            with self.assertRaises(OSError):
                self.run_simulated()
        self.assertFalse(self.updated)
        self.assert_incomplete()
        self.calls.clear()
        with self.assertRaises(ValueError):
            self.run_simulated()
        self.assertEqual(self.calls, [])

    def test_consumed_record_file_fsync_failure_prevents_compose(self):
        original = host.os.fsync
        count = 0
        def fail_consumed(fd):
            nonlocal count
            count += 1
            # pending: directory, file, directory; consumed: directory, file.
            if count == 5:
                raise OSError('synthetic consumed file fsync failure')
            return original(fd)
        with patch.object(host.os, 'fsync', side_effect=fail_consumed):
            with self.assertRaises(OSError):
                self.run_simulated()
        self.assertFalse(self.updated)
        self.assert_incomplete()
        self.assertTrue((self.control/'consumed-456.json').exists())

    def test_completion_write_failure_retains_pending(self):
        original = host.create_receipt
        def fail_completion(path, record):
            if path.name.startswith('completed-'):
                raise OSError('synthetic completion failure')
            original(path, record)
        with patch.object(host, 'create_receipt', side_effect=fail_completion):
            with self.assertRaises(OSError):
                self.run_simulated()
        self.assert_incomplete()

    def test_lock_rejects_concurrent_process_before_docker(self):
        with host.maintenance_lock():
            pid = os.fork()
            if pid == 0:
                try:
                    host.deploy(self.request)
                except BlockingIOError:
                    os._exit(0)
                except BaseException:
                    os._exit(2)
                os._exit(1)
            _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        self.assertEqual(self.calls, [])

    def test_changed_approval_during_pull_refused_before_consumption(self):
        original = self.fake_command
        def change(args, env, timeout=180):
            result = original(args, env, timeout)
            if args[:2] == ['docker', 'pull']:
                (self.control/'approval.json').write_text('{}')
            return result
        with patch.object(host, 'command', side_effect=change):
            with self.assertRaises(ValueError):
                self.run_simulated()
        self.assertFalse(self.updated)
        self.assertFalse((self.control/'consumed-456.json').exists())


class AtomicFiles(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.root/'cloud.env'
        self.source = ('# public config\r\nMINTBOT_IMAGE=' + OLD + '\r\nOTHER=keep\r\n').encode()
        self.path.write_bytes(self.source)
        self.path.chmod(0o640)
        self.stack.enter_context(patch.object(host, 'ROOT', self.root))
        self.stack.enter_context(patch.object(host, 'trusted', side_effect=lambda p: p.read_bytes()))

    def test_preserves_bytes_mode_and_ownership(self):
        original = self.path.stat()
        host.persist_image(IMAGE, OLD)
        self.assertEqual(self.path.read_bytes(), self.source.replace(OLD.encode(), IMAGE.encode()))
        info = self.path.stat()
        self.assertEqual((info.st_uid, info.st_gid, info.st_mode & 0o777),
                         (original.st_uid, original.st_gid, 0o640))
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_chown_chmod_or_rename_failure_preserves_original(self):
        for target in ['os.fchown', 'os.fchmod', 'Path.replace']:
            obj, attr = (host.os, target[3:]) if target.startswith('os.') else (Path, 'replace')
            with self.subTest(target=target), patch.object(obj, attr, side_effect=OSError('synthetic failure')):
                with self.assertRaises(OSError):
                    host.persist_image(IMAGE, OLD)
                self.assertEqual(self.path.read_bytes(), self.source)
                self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_file_fsync_failure_preserves_original(self):
        with patch.object(host.os, 'fsync', side_effect=OSError('synthetic failure')):
            with self.assertRaises(OSError):
                host.persist_image(IMAGE, OLD)
        self.assertEqual(self.path.read_bytes(), self.source)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_directory_fsync_failure_after_rename_reports_failure(self):
        with patch.object(host, 'sync_directory', side_effect=OSError('synthetic failure')):
            with self.assertRaises(OSError):
                host.persist_image(IMAGE, OLD)
        # Replacement happened; failure must remain visible, never reported complete.
        self.assertIn(IMAGE.encode(), self.path.read_bytes())

    def test_ambiguous_pointer_or_unexpected_mode_rejected(self):
        for suffix in [b'MINTBOT_IMAGE=other\n', b'export MINTBOT_IMAGE=other\n', b' MINTBOT_IMAGE =other\n']:
            self.path.write_bytes(self.source + suffix)
            with self.assertRaises(ValueError):
                host.persist_image(IMAGE, OLD)
            self.assertEqual(self.path.read_bytes(), self.source + suffix)
        self.path.write_bytes(self.source)
        self.path.chmod(0o666)
        with self.assertRaises(ValueError):
            host.persist_image(IMAGE, OLD)

    def test_extended_attributes_refused_without_replacing_file(self):
        with patch.object(host.os, 'listxattr', return_value=['system.posix_acl_access']):
            with self.assertRaises(ValueError):
                host.persist_image(IMAGE, OLD)
        self.assertEqual(self.path.read_bytes(), self.source)

    def test_changed_source_before_rename_is_not_overwritten(self):
        original = host.os.fsync
        other = b'# concurrent operator update\n'
        def change(fd):
            original(fd)
            self.path.write_bytes(other)
        with patch.object(host.os, 'fsync', side_effect=change):
            with self.assertRaises(ValueError):
                host.persist_image(IMAGE, OLD)
        self.assertEqual(self.path.read_bytes(), other)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_receipt_partial_write_is_never_reused(self):
        path = self.root/'receipt.json'
        with self.assertRaises(ValueError):
            host.create_receipt(path, {'invalid': float('nan')})
        self.assertTrue(path.exists())
        with self.assertRaises(FileExistsError):
            host.create_receipt(path, {})

    def test_duplicate_json_and_nonfinite_timestamps_refused(self):
        for data in [b'{"sha":"a","sha":"b"}', b'{"at":NaN}', b'{"at":Infinity}']:
            with self.assertRaises(ValueError):
                host.read_json(data)


if __name__ == '__main__':
    unittest.main()
