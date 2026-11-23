"""Adapt reviewed drafts to Markdown sites or the tested Next.js blog data shape."""
import base64
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlsplit
from datetime import datetime
from zoneinfo import ZoneInfo

from .editorial import audit
from .files import atomic_write
from .images import saved_cover
from .runtime import markdown_document, slug_for


def settings(config):
    value = config['publication'].get('github')
    if not isinstance(value, dict):
        raise ValueError('Configure publication.github before publishing')
    result = dict(value)
    from .github_publish import GitHub
    GitHub(result.get('repository', ''))
    if result.get('adapter', 'markdown') not in {'markdown', 'nextjs-data'}:
        raise ValueError('Supported adapters are markdown and nextjs-data')
    result.setdefault('adapter', 'markdown')
    result.setdefault('base', 'main')
    result.setdefault('auto_merge', False)
    result.setdefault('required_status_contexts', [])
    if type(result['auto_merge']) is not bool:
        raise ValueError('auto_merge must be boolean')
    contexts = result['required_status_contexts']
    if not isinstance(contexts, list) or any(not isinstance(c, str) or not c for c in contexts):
        raise ValueError('required_status_contexts must be status names')
    if result['auto_merge'] and not contexts:
        raise ValueError('Automatic merging requires explicit required_status_contexts')
    origin = urlsplit(result.get('site_url', ''))
    if origin.scheme != 'https' or not origin.hostname or origin.username or origin.password or origin.query or origin.fragment or origin.path not in {'', '/'}:
        raise ValueError('site_url must be an HTTPS origin')
    result['site_url'] = result['site_url'].rstrip('/')
    result.setdefault('route', '/blog/{slug}')
    if not result['route'].startswith('/') or result['route'].startswith('//') or result['route'].count('{slug}') != 1:
        raise ValueError('route must be a relative URL with one {slug}')
    expanded = result['route'].replace('{slug}', 'article')
    if any(char in expanded for char in '{}?#\\') or '..' in PurePosixPath(expanded).parts:
        raise ValueError('route has unsupported URL components')
    content_default = 'app/data/generated' if result['adapter'] == 'nextjs-data' else 'content/blog'
    for field, default in (('content_directory', content_default), ('asset_directory', 'public/images/blog')):
        result.setdefault(field, default)
        path = PurePosixPath(result[field])
        if path.is_absolute() or not path.parts or any(p.startswith('.') for p in path.parts) or '\\' in result[field]:
            raise ValueError('Unsafe repository directory')
    result.setdefault('asset_url', '/images/blog/{slug}/{filename}')
    if not result['asset_url'].startswith('/') or result['asset_url'].startswith('//') or any(result['asset_url'].count(p) != 1 for p in ('{slug}', '{filename}')):
        raise ValueError('asset_url requires {slug} and {filename}')
    expanded = result['asset_url'].replace('{slug}', 'article').replace('{filename}', 'cover.png')
    if any(char in expanded for char in '{}?#\\') or '..' in PurePosixPath(expanded).parts:
        raise ValueError('asset_url has unsupported URL components')
    return result


def excerpt(body):
    for paragraph in body.split('\n\n'):
        if paragraph.startswith(('#', '!', '|', '```', '-', '* ', '>')):
            continue
        text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', paragraph)
        text = re.sub(r'[*_`]', '', text)
        text = ' '.join(text.split())
        if len(text) >= 40:
            return text[:100]
    raise ValueError('A prose paragraph is required for live body verification')


def prepare(row, config, client):
    value = settings(config)
    article = json.loads(row['article'])
    if audit(article, config['product']['website']):
        raise ValueError('Article must pass editorial checks before delivery')
    source = Path(row['output_path'])
    image = saved_cover(config.get('images', {'mode': 'none'}), source.parent)
    if config.get('images', {}).get('mode', 'none') != 'none' and image is None:
        raise ValueError('Required cover is missing')
    if not source.is_file() or source.read_text() != markdown_document(article, image):
        raise ValueError('Export differs from saved article; run generation to restore it')
    slug = slug_for(row['keyword'])
    image_url = value['asset_url'].format(slug=slug, filename=image.name) if image else None
    files = {}
    if image:
        files[str(PurePosixPath(value['asset_directory']) / slug / image.name)] = image.read_bytes()
    body = article['body']
    if image:
        body = body.replace('](' + image.name + ')', '](' + image_url + ')').replace('](./' + image.name + ')', '](' + image_url + ')')
    if value['adapter'] == 'markdown':
        front = '---\n' + '\n'.join(k + ': ' + json.dumps(article[k]) for k in ('title', 'description'))
        if image:
            front += '\nimage: ' + json.dumps(image_url)
        content_path = str(PurePosixPath(value['content_directory']) / (slug + '.md'))
        files[content_path] = (front + '\n---\n\n' + body + '\n').encode()
    else:
        if value['content_directory'] != 'app/data/generated' or value['asset_directory'] != 'public/images/blog':
            raise ValueError('nextjs-data uses app/data/generated and public/images/blog')
        head = client.call('GET', '/git/ref/heads/' + quote(value['base'], safe=''))['object']['sha']
        registry = client.call('GET', '/contents/app/data/blogs.ts?ref=' + head)
        current = base64.b64decode(registry['content']).decode()
        name = 'post_' + hashlib.sha256(row['keyword'].encode()).hexdigest()[:12]
        import_line = f'import {name} from "./generated/{slug}.json";'
        if import_line in current or current.count('export const blogs = [') != 1:
            raise ValueError('Blog registry is already changed or uses an unsupported format')
        updated = import_line + '\n' + current.replace('export const blogs = [', 'export const blogs = [\n  ' + name + ',', 1)
        files['app/data/blogs.ts'] = updated.encode()
        item = {'slug': slug, 'title': article['title'], 'metaTitle': article['title'],
                'description': article['description'], 'metaDescription': article['description'],
                'excerpt': article['description'], 'category': value.get('category', 'Guides'),
                'categorySlug': value.get('category_slug', 'ai-tool-guides'), 'toolSlugs': [],
                'date': datetime.now(ZoneInfo(config['publication']['timezone'])).strftime('%b %d, %Y'),
                'content': (f'![Article cover]({image_url})\n\n' if image else '') + body}
        content_path = f'app/data/generated/{slug}.json'
        files[content_path] = json.dumps(item, ensure_ascii=False, indent=2).encode()
        value['expected_head'] = head
    tree = client.call('GET', '/git/ref/heads/' + quote(value['base'], safe=''))['object']['sha']
    value.setdefault('expected_head', tree)
    directory = Path(config['publication']['output_directory']) / 'releases' / slug
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink() or any(p.is_symlink() for p in directory.rglob('*')):
        raise ValueError('Release bundle cannot contain symlinks')
    unexpected = {p.relative_to(directory).as_posix() for p in directory.rglob('*') if p.is_file()} - set(files)
    if unexpected:
        raise ValueError('Release bundle contains unexpected files; choose a clean output directory')
    for path, content in files.items():
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, content)
    fingerprint = {path: hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest() for path, data in files.items()}
    return {'repository': value['repository'], 'base': value['base'], 'branch': 'blog/seo-' + slug,
            'keyword': row['keyword'], 'title': article['title'], 'body_excerpt': excerpt(article['body']),
            'url': value['site_url'] + value['route'].format(slug=slug),
            'image_url': value['site_url'] + image_url if image_url else None,
            'image_sha256': hashlib.sha256(image.read_bytes()).hexdigest() if image else None,
            'bundle': str(directory), 'manifest': fingerprint, 'expected_head': value['expected_head']}
