"""The protections from the v1.22.0 security review: which host names the app
answers to, which addresses it will fetch, cover names in an imported backup,
and price checks never running twice at once.

No network access: name lookups and HTTP requests are faked.

Run from the repository root:  python -m unittest discover tests
"""
import json
import logging
import os
import socket
import tempfile
import threading
import unittest
import zipfile
from unittest import mock

import requests

import price_watch
import scrapers
import utils
from data_transfer import ImportValidationError, validate_import_zip, EXPORT_FORMAT
from database import CURRENT_SCHEMA_VERSION


def setUpModule():
    # Refusals are logged as warnings; expected here, so kept out of the output
    logging.disable(logging.WARNING)


def tearDownModule():
    logging.disable(logging.NOTSET)


def resolves_to(*addresses):
    """A stand-in for socket.getaddrinfo answering with these addresses."""
    def getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET6 if ':' in a else socket.AF_INET, socket.SOCK_STREAM, 6, '', (a, port))
                for a in addresses]
    return getaddrinfo


class HostNameTest(unittest.TestCase):
    def test_name_from_host_header(self):
        self.assertEqual(utils.request_host_name('NAS:5001'), 'nas')
        self.assertEqual(utils.request_host_name('192.168.1.20:5001'), '192.168.1.20')
        self.assertEqual(utils.request_host_name('[::1]:5001'), '::1')
        self.assertEqual(utils.request_host_name('books.example.com.'), 'books.example.com')

    def test_local_names_need_no_setting(self):
        for name in ('localhost', '127.0.0.1', '192.168.1.20', '::1', 'nas', 'bookserver',
                     'nas.local', 'nas.lan', 'nas.home.arpa', 'books.internal', 'app.localhost'):
            self.assertTrue(utils.host_allowed(name), name)

    def test_outside_names_are_refused(self):
        # What a DNS-rebinding page would send
        for name in ('evil.example', 'attacker.com', 'nas.local.evil.example', ''):
            self.assertFalse(utils.host_allowed(name), name)

    def test_allowed_hosts_setting(self):
        extra = ['books.example.com', '.ts.net']
        self.assertTrue(utils.host_allowed('books.example.com', extra))
        self.assertTrue(utils.host_allowed('nas.tail1234.ts.net', extra))
        self.assertFalse(utils.host_allowed('other.example.com', extra))
        self.assertFalse(utils.host_allowed('evilts.net', extra))


class PublicUrlTest(unittest.TestCase):
    def check(self, url, *addresses):
        with mock.patch.object(utils.socket, 'getaddrinfo', side_effect=resolves_to(*addresses)):
            return utils.is_public_url(url)

    def test_public_addresses(self):
        self.assertTrue(self.check('https://www.amazon.com.au/dp/B0GQZ7Y8DM', '52.95.116.115'))
        self.assertTrue(self.check('https://www.goodreads.com/book/show/1', '2600:9000:2000::1'))

    def test_your_network_is_refused(self):
        for address in ('127.0.0.1', '192.168.1.1', '10.0.0.5', '172.17.0.1', '169.254.169.254',
                        '100.64.1.1', '0.0.0.0', '::1', 'fe80::1', '::ffff:192.168.1.1'):
            self.assertFalse(self.check('http://example.com/', address), address)

    def test_one_private_address_is_enough_to_refuse(self):
        self.assertFalse(self.check('http://example.com/', '93.184.216.34', '192.168.1.1'))

    def test_only_http_and_https(self):
        for url in ('file:///etc/passwd', 'ftp://example.com/', 'javascript:alert(1)', 'nonsense'):
            self.assertFalse(self.check(url, '93.184.216.34'), url)

    def test_unresolvable(self):
        with mock.patch.object(utils.socket, 'getaddrinfo', side_effect=socket.gaierror):
            self.assertFalse(utils.is_public_url('http://no-such-host.invalid/'))


class FetchPageTest(unittest.TestCase):
    """fetch_page refuses private addresses, before the first request and at
    every redirect."""

    def response(self, status=200, location=None, text='<html><body>ok</body></html>'):
        r = requests.Response()
        r.status_code = status
        r._content = text.encode()
        r.encoding = 'utf-8'
        if location:
            r.headers['location'] = location
        return r

    def fetch(self, url, responses, addresses):
        lookups = {host: addr for host, addr in addresses.items()}

        def getaddrinfo(host, port, *args, **kwargs):
            return resolves_to(lookups[host])(host, port)

        with mock.patch.object(utils.socket, 'getaddrinfo', side_effect=getaddrinfo), \
                mock.patch.object(scrapers, 'throttle'), \
                mock.patch.object(requests.Session, 'get', side_effect=responses) as get:
            try:
                return scrapers.fetch_page(url), get
            except utils.UnsafeURLError:
                return None, get

    def test_private_address_never_requested(self):
        soup, get = self.fetch('http://router.example/admin', [self.response()],
                               {'router.example': '192.168.1.1'})
        self.assertIsNone(soup)
        get.assert_not_called()

    def test_redirect_to_private_address_refused(self):
        soup, get = self.fetch('https://www.goodreads.com/book/show/1',
                               [self.response(302, 'http://169.254.169.254/latest/meta-data/')],
                               {'www.goodreads.com': '13.32.1.1', '169.254.169.254': '169.254.169.254'})
        self.assertIsNone(soup)
        self.assertEqual(get.call_count, 1)

    def test_public_redirect_followed(self):
        soup, get = self.fetch('https://www.goodreads.com/book/show/1',
                               [self.response(301, '/book/show/1.Title'), self.response()],
                               {'www.goodreads.com': '13.32.1.1'})
        self.assertIsNotNone(soup)
        self.assertEqual(get.call_args_list[1].args[0], 'https://www.goodreads.com/book/show/1.Title')


class ImportCoverNameTest(unittest.TestCase):
    """A backup whose books name covers outside the uploads folder is refused."""

    def make_zip(self, cover_image):
        handle, path = tempfile.mkstemp(suffix='.zip')
        os.close(handle)
        self.addCleanup(os.unlink, path)
        manifest = {'format': EXPORT_FORMAT, 'schema_version': CURRENT_SCHEMA_VERSION,
                    'app_version': 'test', 'exported_at': '2026-12-05T10:00:00',
                    'counts': {'book': 1}, 'cover_count': 0}
        data = {'book': [{'id': 1, 'title': 'A Book', 'cover_image': cover_image}]}
        with zipfile.ZipFile(path, 'w') as zf:
            zf.writestr('manifest.json', json.dumps(manifest))
            zf.writestr('data.json', json.dumps(data))
        return path

    def test_plain_names_accepted(self):
        for name in ('cover_1733.jpg', 'Some_Title_1733.png', None, ''):
            validate_import_zip(self.make_zip(name))

    def test_paths_refused(self):
        for name in ('../../app.py', '../books.db', '/etc/passwd', 'thumbs/x.jpg', '..\\x.jpg', '.hidden'):
            with self.assertRaisesRegex(ImportValidationError, 'Unsafe cover image name'):
                validate_import_zip(self.make_zip(name))

    def test_cover_file_path(self):
        self.assertEqual(utils.cover_file_path('/up', 'a.jpg'), os.path.join('/up', 'a.jpg'))
        self.assertIsNone(utils.cover_file_path('/up', '../a.jpg'))
        self.assertIsNone(utils.cover_file_path('/up', None))


class PriceCheckLockTest(unittest.TestCase):
    """Check Prices Now and the daily check never run at the same time."""

    def test_second_check_is_skipped_while_one_runs(self):
        started, release = threading.Event(), threading.Event()

        def slow_run(app):
            started.set()
            release.wait(5)

        with mock.patch.object(price_watch, '_run_price_checks', side_effect=slow_run) as run:
            first = threading.Thread(target=price_watch.run_price_checks, args=(None,))
            first.start()
            self.assertTrue(started.wait(5))
            self.assertIsNotNone(price_watch.price_check_progress())
            self.assertFalse(price_watch.run_price_checks(None))
            self.assertFalse(price_watch.start_price_check(None))
            release.set()
            first.join(5)
            self.assertEqual(run.call_count, 1)
        self.assertIsNone(price_watch.price_check_progress())


if __name__ == '__main__':
    unittest.main()
