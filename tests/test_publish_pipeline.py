import base64
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from seo_blog_workflow.config import load_config
from seo_blog_workflow.publish_pipeline import publish
from seo_blog_workflow.runtime import connect, run
from seo_blog_workflow.site_bundle import prepare, settings
from test_runtime import FakeAPI


class Writer(FakeAPI):
    def structured(self, prompt):
        result = super().structured(prompt)
        if 'body' in result:
            result['body'] = result['body'].replace('# Booking\n', '# Booking\n\nA booking website helps customers choose available appointments and complete a useful business workflow.')
        return result


class Remote:
    def __init__(self):
        self.pulls = []
        self.branches = {}
        self.changes = {}
        self.merges = 0
        self.check_state = 'success'
        self.timeout_after_pr = False

    def call(self, method, path, payload=None):
        if path.startswith('/git/ref/heads/'):
            return {'object': {'sha': 'base'}}
        if path.startswith('/git/commits/'):
            return {'tree': {'sha': 'base-tree'}}
        if path.startswith('/contents/app/data/blogs.ts'):
            return {'content': base64.b64encode(b'export const blogs = [\n];\n').decode()}
        if path.startswith('/pulls?'):
            from urllib.parse import parse_qs, urlsplit
            branch = parse_qs(urlsplit(path).query)['head'][0].split(':', 1)[1]
            return [copy.deepcopy(p) for p in self.pulls if p['branch'] == branch]
        if path.startswith('/git/matching-refs/'):
            return [{'ref': 'refs/heads/' + b, 'object': {'sha': sha}} for b, sha in self.branches.items()]
        if path.startswith('/compare/'):
            return {'files': [{'filename': path, 'sha': sha} for path, sha in self.changes.items()]}
        if path == '/git/blobs':
            data = base64.b64decode(payload['content'])
            return {'sha': hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()}
        if path == '/git/trees':
            self.changes = {item['path']: item['sha'] for item in payload['tree']}
            return {'sha': 'tree'}
        if path == '/git/commits':
            return {'sha': 'commit-' + str(len(self.pulls) + 1)}
        if path == '/git/refs':
            self.branches[payload['ref'].removeprefix('refs/heads/')] = payload['sha']
            return {}
        if method == 'POST' and path == '/pulls':
            number = len(self.pulls) + 1
            pull = {'number': number, 'html_url': 'https://github.com/example/site/pull/' + str(number),
                    'head': {'sha': self.branches[payload['head']]}, 'branch': payload['head'],
                    'draft': payload['draft'], 'state': 'open', 'merged': False}
            self.pulls.append(pull)
            if self.timeout_after_pr:
                self.timeout_after_pr = False
                raise TimeoutError('response lost after remote success')
            return copy.deepcopy(pull)
        if method == 'PUT' and path.endswith('/merge'):
            self.merges += 1
            pull = self.pulls[int(path.split('/')[2]) - 1]
            assert payload['sha'] == pull['head']['sha']
            pull.update(merged=True, state='closed')
            return {'merged': True, 'sha': 'merged'}
        if path.startswith('/pulls/'):
            return copy.deepcopy(self.pulls[int(path.split('/')[2]) - 1])
        if path.startswith('/commits/'):
            return {'state': self.check_state, 'statuses': [{'context': 'Vercel', 'state': self.check_state}]}
        raise AssertionError((method, path))


class PublishingTests(unittest.TestCase):
    def setup_case(self, directory, count=1, auto=False):
        config = load_config('config.example.json')
        config['publication'].update(output_directory=directory, daily_target=count)
        config['publication']['github'] = {'repository': 'example/site', 'site_url': 'https://example.com',
                                          'auto_merge': auto, 'required_status_contexts': ['Vercel']}
        db = connect(':memory:')
        for index in range(count):
            keyword = 'booking ' + str(index)
            db.execute('INSERT INTO keywords(keyword,payload) VALUES (?,?)',
                       (keyword, json.dumps({'keyword': keyword, 'search_volume': 500, 'kd': 20})))
        db.commit()
        run(db, config, Writer())
        return db, config

    def test_manual_merge_and_live_verification_count_once(self):
        with tempfile.TemporaryDirectory() as directory:
            db, config = self.setup_case(directory)
            remote = Remote()
            self.assertEqual(publish(db, config)['mode'], 'plan')
            first = publish(db, config, True, remote, lambda receipt: False)
            self.assertEqual(first['results'][0]['status'], 'awaiting_manual_merge')
            self.assertIsNone(db.execute('SELECT published_at FROM keywords').fetchone()[0])
            publish(db, config, True, remote, lambda receipt: False)
            self.assertEqual(len(remote.pulls), 1)
            remote.pulls[0].update(merged=True, state='closed')
            self.assertEqual(publish(db, config, True, remote, lambda receipt: False)['results'][0]['status'], 'awaiting_deployment')
            self.assertEqual(publish(db, config, True, remote, lambda receipt: True)['results'][0]['status'], 'published')
            publish(db, config, True, remote, lambda receipt: True)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM publications WHERE status='published'").fetchone()[0], 1)
            self.assertEqual(len(remote.pulls), 1)

    def test_unknown_pr_response_recovers_existing_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            db, config = self.setup_case(directory)
            remote = Remote()
            remote.timeout_after_pr = True
            self.assertEqual(len(publish(db, config, True, remote)['failed']), 1)
            second = publish(db, config, True, remote, lambda receipt: False)
            self.assertEqual(second['results'][0]['status'], 'awaiting_manual_merge')
            self.assertEqual(len(remote.pulls), 1)

    def test_auto_merge_waits_for_checks_and_live_content(self):
        with tempfile.TemporaryDirectory() as directory:
            db, config = self.setup_case(directory, auto=True)
            remote = Remote()
            remote.check_state = 'pending'
            self.assertEqual(publish(db, config, True, remote)['results'][0]['status'], 'awaiting_checks')
            self.assertEqual(remote.merges, 0)
            remote.check_state = 'success'
            self.assertEqual(publish(db, config, True, remote, lambda receipt: False)['results'][0]['status'], 'awaiting_deployment')
            self.assertEqual(remote.merges, 1)
            self.assertEqual(publish(db, config, True, remote, lambda receipt: True)['results'][0]['status'], 'published')

    def test_outstanding_delivery_occupies_daily_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            db, config = self.setup_case(directory, count=2)
            config['publication']['daily_target'] = 1
            remote = Remote()
            publish(db, config, True, remote, lambda receipt: False)
            self.assertEqual(len(remote.pulls), 1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM publications').fetchone()[0], 1)

    def test_nextjs_adapter_injects_data_import_and_serializes_shared_registry(self):
        with tempfile.TemporaryDirectory() as directory:
            db, config = self.setup_case(directory, count=2)
            config['publication']['github']['adapter'] = 'nextjs-data'
            remote = Remote()
            result = publish(db, config, True, remote, lambda receipt: False)
            self.assertFalse(result['failed'])
            self.assertEqual(len(remote.pulls), 1)
            receipt = json.loads(db.execute('SELECT receipt FROM publications').fetchone()[0])
            registry = Path(receipt['bundle']) / 'app/data/blogs.ts'
            self.assertIn('import post_', registry.read_text())
            self.assertIn('app/data/blogs.ts', receipt['manifest'])
            publish(db, config, True, remote, lambda receipt: False)
            self.assertEqual(len(remote.pulls), 1)

    def test_auto_merge_requires_explicit_status_contexts(self):
        with tempfile.TemporaryDirectory() as directory:
            _, config = self.setup_case(directory)
            config['publication']['github'].update(auto_merge=True, required_status_contexts=[])
            with self.assertRaises(ValueError):
                settings(config)
