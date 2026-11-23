"""Check the public article body and exact cover bytes before counting publication."""
import hashlib
import ipaddress
import socket
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def public_url(url, origin):
    value = urlsplit(url)
    expected = urlsplit(origin)
    if value.scheme != 'https' or (value.hostname, value.port) != (expected.hostname, expected.port) or value.username or value.password:
        raise ValueError('Verification URLs must stay on the configured HTTPS origin')
    addresses = socket.getaddrinfo(value.hostname, value.port or 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError('Verification requires a public destination')


def fetch(url, origin):
    opener = build_opener(NoRedirect())
    for _ in range(6):
        public_url(url, origin)
        try:
            with opener.open(Request(url, headers={'User-Agent': 'seo-blog-workflow', 'Cache-Control': 'no-cache'}), timeout=30) as response:
                data = response.read(12 * 1024 * 1024 + 1)
                if response.status != 200 or len(data) > 12 * 1024 * 1024:
                    raise ValueError('Unexpected verification response')
                return data
        except HTTPError as error:
            if error.code not in {301, 302, 303, 307, 308}:
                raise
            location = error.headers.get('Location')
            if not location:
                raise ValueError('Redirect has no location') from None
            url = urljoin(url, location)
    raise ValueError('Too many verification redirects')


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ignored = 0
        self.parts = []
        self.images = []

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.ignored += 1
        if tag == 'img':
            values = dict(attrs)
            self.images.extend(values.get(name, '') for name in ('src', 'srcset'))

    def handle_endtag(self, tag):
        if tag in {'script', 'style'} and self.ignored:
            self.ignored -= 1

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


def verify(receipt, fetcher=fetch):
    page = fetcher(receipt['url'], receipt['url']).decode('utf-8')
    parser = VisibleText()
    parser.feed(page)
    text = ' '.join(' '.join(parser.parts).split())
    for expected in (receipt['title'], receipt['body_excerpt']):
        if ' '.join(expected.split()) not in text:
            return False
    if receipt.get('image_url'):
        image = fetcher(receipt['image_url'], receipt['url'])
        if hashlib.sha256(image).hexdigest() != receipt['image_sha256']:
            return False
        if not any(urlsplit(receipt['image_url']).path in unquote(source) for source in parser.images):
            return False
    return True
