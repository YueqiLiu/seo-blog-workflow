import hashlib
import unittest
from unittest.mock import patch

from seo_blog_workflow.live_verify import public_url, verify


class VerificationTests(unittest.TestCase):
    def test_body_and_exact_image_are_required(self):
        image = b'png contents'
        receipt = {'url': 'https://example.com/blog/post', 'title': 'Booking guide',
                   'body_excerpt': 'Choose an appointment', 'image_url': 'https://example.com/images/cover.png',
                   'image_sha256': hashlib.sha256(image).hexdigest()}
        def fetch(url, origin):
            if url.endswith('.png'):
                return image
            return b'<h1>Booking guide</h1><p>Choose an appointment</p><img src="/images/cover.png">'
        self.assertTrue(verify(receipt, fetch))
        receipt['image_sha256'] = 'wrong'
        self.assertFalse(verify(receipt, fetch))
        receipt['image_url'] = None
        self.assertFalse(verify(receipt, lambda *args: b'<script>Booking guide Choose an appointment</script>'))

    def test_private_address_and_cross_origin_redirect_destination_are_rejected(self):
        with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('127.0.0.1', 443))]):
            with self.assertRaises(ValueError):
                public_url('https://example.com/page', 'https://example.com')
        with self.assertRaises(ValueError):
            public_url('https://other.example/page', 'https://example.com')
