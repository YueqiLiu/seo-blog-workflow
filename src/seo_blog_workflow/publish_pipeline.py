"""Reconcile PR delivery, optional merge, deployment verification and daily quota."""
import json
from urllib.parse import quote, urlencode

from . import publication
from .github_publish import GitHub, create_review
from .live_verify import verify
from .runtime import generation_guard
from .site_bundle import prepare, settings


def persist(db, keyword, receipt):
    with db:
        db.execute('UPDATE publications SET receipt=? WHERE article_id=?', (json.dumps(receipt), keyword))


def deliver(db, client, value, receipt):
    keyword = receipt['keyword']
    branch = receipt['branch']
    owner = value['repository'].split('/')[0]
    query = urlencode({'head': owner + ':' + branch, 'base': receipt['base'], 'state': 'all', 'per_page': 100})
    pulls = client.call('GET', '/pulls?' + query)
    if pulls:
        pull = pulls[0]
        if receipt.get('commit') and receipt['commit'] != pull['head']['sha']:
            raise ValueError('PR head changed since delivery')
        receipt.update(pr_number=pull['number'], pr_url=pull['html_url'], commit=pull['head']['sha'])
    else:
        refs = client.call('GET', '/git/matching-refs/heads/' + quote(branch, safe='/'))
        exact = [ref for ref in refs if ref['ref'] == 'refs/heads/' + branch]
        if exact:
            commit = exact[0]['object']['sha']
            comparison = client.call('GET', '/compare/' + receipt['expected_head'] + '...' + commit)
            actual = {file['filename']: file['sha'] for file in comparison['files']}
            if actual != receipt['manifest']:
                raise ValueError('Existing branch differs from the prepared release')
            pull = client.call('POST', '/pulls', {'title': receipt['title'], 'head': branch,
                'base': receipt['base'], 'draft': not value['auto_merge'],
                'body': 'Article and cover delivery. Publication is counted after live verification.'})
            receipt.update(pr_number=pull['number'], pr_url=pull['html_url'], commit=commit)
        else:
            result = create_review(client, receipt['bundle'], branch, receipt['base'], receipt['title'],
                                   expected_head=receipt['expected_head'], draft=not value['auto_merge'])
            receipt.update(result)
    # Recovered PRs are verified against the original bundle before accounting.
    comparison = client.call('GET', '/compare/' + receipt['expected_head'] + '...' + receipt['commit'])
    if {file['filename']: file['sha'] for file in comparison['files']} != receipt['manifest']:
        raise ValueError('Delivered files do not match prepared release')
    publication.record_delivery(db, keyword, json.dumps(receipt))
    with db:
        db.execute("UPDATE keywords SET status='delivered' WHERE keyword=?", (keyword,))
    return receipt


def reconcile(db, client, value, row, verifier):
    receipt = json.loads(row['receipt'])
    keyword = row['article_id']
    if receipt['repository'] != value['repository'] or not receipt['url'].startswith(value['site_url'] + '/'):
        raise ValueError('Publication destination changed; reconcile the existing delivery first')
    if row['status'] == 'reserved':
        receipt = deliver(db, client, value, receipt)
    pull = client.call('GET', '/pulls/' + str(receipt['pr_number']))
    if pull['head']['sha'] != receipt['commit']:
        raise ValueError('PR head changed since delivery')
    if not pull.get('merged'):
        if pull['state'] == 'closed':
            with db:
                db.execute("UPDATE publications SET status='cancelled' WHERE article_id=?", (keyword,))
                db.execute("UPDATE keywords SET status='publication_cancelled' WHERE keyword=?", (keyword,))
            return {'keyword': keyword, 'status': 'closed_without_merge', 'pr_url': receipt['pr_url']}
        if not value['auto_merge']:
            return {'keyword': keyword, 'status': 'awaiting_manual_merge', 'pr_url': receipt['pr_url']}
        if pull.get('draft'):
            return {'keyword': keyword, 'status': 'awaiting_ready_for_review', 'pr_url': receipt['pr_url']}
        response = client.call('GET', '/commits/' + receipt['commit'] + '/status?per_page=100')
        statuses = {item['context']: item['state'] for item in response['statuses']}
        if response.get('state') != 'success' or any(statuses.get(name) != 'success' for name in value['required_status_contexts']):
            return {'keyword': keyword, 'status': 'awaiting_checks', 'pr_url': receipt['pr_url']}
        result = client.call('PUT', '/pulls/' + str(receipt['pr_number']) + '/merge',
                             {'sha': receipt['commit'], 'merge_method': 'squash'})
        if not result.get('merged'):
            return {'keyword': keyword, 'status': 'merge_blocked', 'pr_url': receipt['pr_url']}
        receipt['merge_commit'] = result['sha']
        persist(db, keyword, receipt)
    if not verifier(receipt):
        return {'keyword': keyword, 'status': 'awaiting_deployment', 'url': receipt['url']}
    # Commit both article and publication state together after verification.
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with db:
        db.execute("UPDATE publications SET status='published',published_at=? WHERE article_id=? AND status='delivered'", (now, keyword))
        db.execute("UPDATE keywords SET status='published',published_at=?,error=NULL WHERE keyword=?", (now, keyword))
    return {'keyword': keyword, 'status': 'published', 'url': receipt['url']}


def publish(db, config, execute=False, client=None, verifier=verify):
    value = settings(config)
    if not execute:
        return {'mode': 'plan', 'repository': value['repository'], 'adapter': value['adapter'],
                'auto_merge': value['auto_merge'], 'daily_target': config['publication']['daily_target'],
                'draft_count': db.execute("SELECT COUNT(*) FROM keywords WHERE status='draft'").fetchone()[0]}
    client = client or GitHub(value['repository'])
    publication.initialize(db)
    report = {'mode': 'execute', 'results': [], 'failed': []}
    with generation_guard(db, stage='publication') as acquired:
        if not acquired:
            return {'status': 'skipped_already_running'}
        pending = db.execute("SELECT * FROM publications WHERE status IN ('reserved','delivered') ORDER BY reserved_at").fetchall()
        for row in pending:
            try:
                report['results'].append(reconcile(db, client, value, row, verifier))
            except Exception as error:
                report['failed'].append({'keyword': row['article_id'], 'error': type(error).__name__})
        drafts = db.execute("SELECT * FROM keywords WHERE status='draft' ORDER BY rowid").fetchall()
        # A shared Next.js registry needs sequential PRs built from current main.
        if value['adapter'] == 'nextjs-data' and db.execute("SELECT COUNT(*) FROM publications WHERE status IN ('reserved','delivered')").fetchone()[0]:
            report['results'].append({'status': 'awaiting_previous_site_release'})
            return report
        for row in drafts:
            keyword = row['keyword']
            existing = db.execute('SELECT status FROM publications WHERE article_id=?', (keyword,)).fetchone()
            if existing and existing['status'] != 'failed':
                continue
            try:
                receipt = prepare(row, config, client)
                accepted, reason = publication.reserve(db, keyword, config['publication']['daily_target'], config['publication']['timezone'], receipt=json.dumps(receipt))
                if not accepted:
                    if reason == 'daily_quota_reached':
                        report['results'].append({'status': reason})
                        break
                    continue
                reserved = db.execute('SELECT * FROM publications WHERE article_id=?', (keyword,)).fetchone()
                report['results'].append(reconcile(db, client, value, reserved, verifier))
                if value['adapter'] == 'nextjs-data':
                    break
            except Exception as error:
                report['failed'].append({'keyword': keyword, 'error': type(error).__name__})
    return report
