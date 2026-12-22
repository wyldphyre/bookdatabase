"""Parsers against saved copies of real book pages.

Each fixture is a page saved from the browser (trimmed of scripts, styles and
SVG, which the parsers never read). When a site changes its layout and a
capture or import starts coming back wrong, save the new page, add it here and
fix the parser until this passes.

A page saved while signed in carries the account's details, so replace them
before adding it: your name ("Hello ...", Goodreads' profile menu), delivery
suburb and postcode ("Deliver to ..."), Amazon customer, session and UBID
numbers, the Goodreads profile id in /user/show/ links, and CSRF tokens. Check
that the parsed result is the same before and after.

Run from the repository root:  python -m unittest discover tests
"""
import gzip
import os
import unittest

from bs4 import BeautifulSoup

from capture import _url_key, build_prefill
from unittest import mock

import scrapers
from scrapers import book_page_parser, parse_amazon, parse_audible, parse_goodreads, parse_kobo, parse_listening_length
from utils import amazon_asin

FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures', 'pages')


def parse(parser, fixture, url):
    with gzip.open(os.path.join(FIXTURES, fixture), 'rt', encoding='utf-8') as f:
        return parser(BeautifulSoup(f.read(), 'html.parser'), url)


class GoodreadsPageTest(unittest.TestCase):
    URL = 'https://www.goodreads.com/book/show/240019758-moss-d-in-space'

    def setUp(self):
        self.data = parse(parse_goodreads, 'goodreads-mossd-in-space.html.gz', self.URL)

    def test_book_details(self):
        self.assertEqual(self.data['title'], "Moss'd in Space")
        self.assertEqual(self.data['authors'], ['Rebecca Thorne'])
        self.assertEqual(self.data['page_count'], 368)
        self.assertTrue(self.data['description'].startswith('USA Today Bestselling author Rebecca Thorne'))
        self.assertEqual(self.data['goodreads_url'], self.URL)
        # The book's own cover, not another book's card further down the page
        self.assertTrue(self.data['cover_url'].endswith('240019758.jpg'))

    def test_series(self):
        self.assertEqual(self.data['series_name'], "Moss'd in Space")
        self.assertEqual(self.data['series_number'], 1.0)
        self.assertEqual(self.data['series_url'], 'https://www.goodreads.com/series/425721-moss-d-in-space')

    def test_genres_are_the_books_own(self):
        # Not the site's Browse menu, which once added Comics, Graphic Novels…
        self.assertEqual(self.data['genres'],
                         ['Science Fiction', 'Cozy', 'Romance', 'Fantasy', 'LGBT', 'Queer', 'Fiction'])


class AmazonPageTest(unittest.TestCase):
    URL = 'https://www.amazon.com.au/dp/B0HFBPRB78'

    def setUp(self):
        self.data = parse(parse_amazon, 'amazon-suncatcher-hardcover.html.gz', self.URL)

    def test_book_details(self):
        self.assertEqual(self.data['authors'], ['Mariah Rae Birch'])
        self.assertEqual(self.data['page_count'], 308)
        self.assertTrue(self.data['description'].startswith('A sapphic star-crossed love story'))
        self.assertIn('715tswcJm8L', self.data['cover_url'])

    def test_instalment_moves_from_title_to_series_number(self):
        # Amazon titles this "Suncatcher (1)"
        self.assertEqual(self.data['title'], 'Suncatcher')
        self.assertEqual(self.data['series_number'], 1.0)

    def test_format_and_price_on_current_layout(self):
        self.assertEqual(self.data['detected_format'], 'Hardcover')
        self.assertEqual(self.data['price'], 59.30)


class AmazonPhonePageTest(unittest.TestCase):
    """Amazon's phone layout: #title, #main-image, a collapsed byline, the
    description in a tab, and print length only in the rich product info."""

    def test_kindle_book_in_a_series(self):
        url = 'https://www.amazon.com.au/Suncatcher-Sapphic-Western-Wanderers-Book-ebook/dp/B0HCM26DM8'
        data = parse(parse_amazon, 'amazon-suncatcher-kindle-phone.html.gz', url)
        self.assertEqual(data['title'], 'Suncatcher')
        self.assertEqual(data['authors'], ['Mariah Rae Birch'])
        self.assertEqual(data['series_name'], 'Sapphic Western Wanderers')
        self.assertEqual(data['series_number'], 1.0)
        self.assertEqual(data['page_count'], 361)
        self.assertTrue(data['description'].startswith('A sapphic star-crossed love story'))
        self.assertIn('81DorDmWE1L', data['cover_url'])
        self.assertEqual(data['detected_format'], 'Kindle')
        self.assertEqual(data['price'], 6.99)

    def test_several_authors_and_kindle_unlimited_price(self):
        url = 'https://www.amazon.com.au/Master-Swords-Omnibus-Books-1-3-ebook/dp/B0FJBNLCJD'
        data = parse(parse_amazon, 'amazon-master-of-swords-kindle-phone.html.gz', url)
        self.assertEqual(data['title'], 'Master of Swords Omnibus: Books 1-3')
        # The byline shows "Marcus Sloss and 1 more"; both are in its secondary view
        self.assertEqual(data['authors'], ['Marcus Sloss', 'Hunter Dane'])
        self.assertEqual(data['page_count'], 1089)
        self.assertTrue(data['description'].startswith('The complete series in a single offering!'))
        # "$0.00 or $3.99 to buy": the buy price, not the Kindle Unlimited one
        self.assertEqual(data['price'], 3.99)
        self.assertNotIn('series_name', data)


class AmazonBuyBoxPriceTest(unittest.TestCase):
    """The price is the book's own, never one from elsewhere on the page.

    In December 2026 Amazon's desktop pages turned the price-to-pay label from
    an id into a class and left the .a-offscreen beside it empty. Every buy box
    selector missed, a page-wide fallback took the first book in the
    "customers also bought" carousel instead, and the price watch announced a
    drop for most watched books at once ($8.43 -> $1.46 here)."""

    URL = 'https://www.amazon.com.au/dp/B0GSZ3VC6G'

    def page(self):
        with gzip.open(os.path.join(FIXTURES, 'amazon-silk-and-spells-kindle.html.gz'), 'rt', encoding='utf-8') as f:
            return BeautifulSoup(f.read(), 'html.parser')

    def test_kindle_price_from_the_buy_box(self):
        data = parse_amazon(self.page(), self.URL)
        self.assertEqual(data['title'], 'Silk & Spells: A Slice of Life Fantasy Adventure')
        self.assertEqual(data['detected_format'], 'Kindle')
        self.assertEqual((data['price'], data['currency']), (8.43, '$'))

    def test_no_price_rather_than_another_books(self):
        # Should the buy box change again, report no price (a failed check the
        # price watch shows) rather than a carousel's
        soup = self.page()
        for el in soup.select('#buybox'):
            el.decompose()
        data = parse_amazon(soup, self.URL)
        self.assertTrue(soup.select('.a-price .a-offscreen'))
        self.assertNotIn('price', data)


class AmazonTitleAndFormatTest(unittest.TestCase):
    """Small hand-made pages for title clean-up and format precedence."""

    def amazon(self, body):
        return parse_amazon(BeautifulSoup(f'<html><body>{body}</body></html>', 'html.parser'),
                            'https://www.amazon.com/dp/B000000000')

    def title(self, title):
        return self.amazon(f'<span id="productTitle">{title}</span>')

    def test_instalment_in_title(self):
        for title, expected in [
            ('Suncatcher (1)', ('Suncatcher', None, 1.0)),
            ('Title (Some Series Book 2)', ('Title', 'Some Series', 2.0)),
            ('Spellmonger (Spellmonger Series: Book 1)', ('Spellmonger', 'Spellmonger Series', 1.0)),
            ('Title (Some Series, #3)', ('Title', 'Some Series', 3.0)),
            ('Station Eleven (Book 1)', ('Station Eleven', None, 1.0)),
        ]:
            data = self.title(title)
            self.assertEqual((data['title'], data.get('series_name'), data.get('series_number')), expected, title)

    def test_year_or_edition_stays_in_title(self):
        data = self.title('Fahrenheit 451 (2003)')
        self.assertEqual(data['title'], 'Fahrenheit 451 (2003)')
        self.assertNotIn('series_number', data)

    def test_selected_format_beats_byline(self):
        data = self.amazon('<span id="productTitle">T</span>'
                           '<span id="inline-twister-expanded-dimension-text-media_format">Paperback</span>'
                           '<div id="bylineInfo">Author (Author) See all formats: Kindle Edition</div>')
        self.assertEqual(data['detected_format'], 'Paperback')

    def test_price_to_pay_beats_an_earlier_promo_price(self):
        data = self.amazon('<span id="productTitle">T</span>'
                           '<div class="promo"><span class="a-price"><span class="a-offscreen">$0.99</span></span></div>'
                           '<span id="apex-pricetopay-accessibility-label">$12.50</span>')
        self.assertEqual(data['price'], 12.50)

    def test_byline_format_when_nothing_selected(self):
        data = self.amazon('<span id="productTitle">T</span><div id="bylineInfo">Format: Hardcover</div>')
        self.assertEqual(data['detected_format'], 'Hardcover')


class KoboPageTest(unittest.TestCase):
    def test_ebook(self):
        url = 'https://www.kobo.com/au/en/ebook/moss-d-in-space-6'
        data = parse(parse_kobo, 'kobo-mossd-in-space.html.gz', url)
        self.assertEqual(data['title'], "Moss'd In Space")
        self.assertEqual(data['authors'], ['Rebecca Thorne'])
        self.assertEqual(data['page_count'], 368)
        self.assertEqual(data['price'], 12.99)
        self.assertNotIn('list_price', data)
        self.assertEqual(data['detected_format'], 'Kobo')
        self.assertEqual(data['kobo_url'], url)
        self.assertTrue(data['cover_url'].startswith('https://cdn.kobo.com/book-images/'))
        self.assertNotIn('series_name', data)

    def test_series_and_sale_price(self):
        data = parse(parse_kobo, 'kobo-suncatcher.html.gz', 'https://www.kobo.com/au/en/ebook/suncatcher-9')
        self.assertEqual(data['series_name'], 'Sapphic Western Wanderers')
        self.assertEqual(data['series_number'], 1.0)
        self.assertEqual(data['series_url'], 'https://www.kobo.com/au/en/series/sapphic-western-wanderers')
        self.assertEqual(data['price'], 7.02)
        self.assertEqual(data['list_price'], 7.80)
        self.assertTrue(data['description'].startswith('A sapphic star-crossed love story'))

    def test_comic(self):
        data = parse(parse_kobo, 'kobo-lilith.html.gz', 'https://www.kobo.com/au/en/ebook/lilith-vol-1-1')
        self.assertEqual(data['title'], 'Lilith Vol. 1')
        self.assertEqual(data['authors'], ['Corin Howell'])
        self.assertEqual(data['page_count'], 128)

    def test_no_details_block_means_no_authors_from_elsewhere(self):
        html = ('<h1 data-testid="book-title">T</h1>'
                '<section class="recommendations"><a href="/au/en/author/someone-else">Someone Else</a>'
                '<a href="/au/en/series/other-series">Other Series</a></section>')
        data = parse_kobo(BeautifulSoup(html, 'html.parser'), 'https://www.kobo.com/au/en/ebook/t')
        self.assertNotIn('authors', data)
        self.assertNotIn('series_name', data)

    def test_audiobook_format(self):
        data = parse(parse_kobo, 'kobo-mossd-in-space.html.gz', 'https://www.kobo.com/au/en/audiobook/moss-d-in-space-5')
        self.assertEqual(data['detected_format'], 'Audiobook')


class AudiobookPageTest(unittest.TestCase):
    """The same audiobook (a four-book bundle) on Amazon and on Audible."""
    AMAZON = 'https://www.amazon.com.au/Apocalypse-Tamer-Complete-LitRPG-Bundle/dp/B0D9WH5J4M'
    AUDIBLE = 'https://www.audible.com.au/pd/Apocalypse-Tamer-The-Complete-Series-Audiobook/B0D9WJVDZC'

    def test_amazon(self):
        data = parse(parse_amazon, 'amazon-apocalypse-tamer-audiobook.html.gz', self.AMAZON)
        self.assertEqual(data['title'], 'Apocalypse Tamer: The Complete Series: A LitRPG Series Bundle')
        # Not the narrator (Jack Voraces) or the publisher (Aethon Audio), also in the byline
        self.assertEqual(data['authors'], ['Maxime J. Durand', 'Void Herald'])
        self.assertEqual(data['audio_minutes'], 78 * 60 + 39)
        self.assertEqual(data['detected_format'], 'Audiobook')
        self.assertEqual(data['release_date'], '2024-08-20')
        self.assertNotIn('page_count', data)

    def test_audible(self):
        data = parse(parse_audible, 'audible-apocalypse-tamer.html.gz', self.AUDIBLE)
        self.assertEqual(data['title'], 'Apocalypse Tamer: The Complete Series')
        self.assertEqual(data['subtitle'], 'A LitRPG Series Bundle')
        self.assertEqual(data['authors'], ['Maxime J. Durand', 'Void Herald'])
        self.assertEqual(data['audio_minutes'], 78 * 60 + 39)
        self.assertEqual(data['detected_format'], 'Audiobook')
        self.assertEqual(data['release_date'], '2024-08-20')
        self.assertTrue(data['description'].startswith('The Apocalypse Tamer Complete Series Bundle is 4 full books'))
        self.assertEqual(data['cover_url'], 'https://m.media-amazon.com/images/I/51qYlxPg2XL.jpg')
        self.assertEqual((data['price'], data['currency']), (16.45, 'AUD'))
        self.assertEqual(data['audible_url'], self.AUDIBLE)

    def test_audible_series_and_genres(self):
        data = parse(parse_audible, 'audible-apocalypse-tamer.html.gz', self.AUDIBLE)
        self.assertEqual(data['series_name'], 'Apocalypse Tamer')
        self.assertNotIn('series_number', data)                 # a bundle: no part given
        self.assertEqual(data['series_url'], 'https://www.audible.com.au/series/Apocalypse-Tamer-Audiobooks/B0C1PCG424')
        # Its genre and theme tags, not its mood ("Witty") or the reviews' star filter
        self.assertEqual(data['genres'], ['Action & Adventure', 'Dragons & Mythical Creatures', 'Fantasy',
                                          'Science Fiction', 'LitRPG'])

    def test_length_goes_to_the_form(self):
        data = parse(parse_audible, 'audible-apocalypse-tamer.html.gz', self.AUDIBLE)
        data.pop('detected_format')
        data.pop('genres')
        self.assertEqual(build_prefill(data, create_tags=False)['audio_minutes'], 4719)

    def test_listening_lengths(self):
        self.assertEqual(parse_listening_length('Listening Length 78 hours and 39 minutes'), 4719)
        self.assertEqual(parse_listening_length('78 hrs and 39 mins'), 4719)
        self.assertEqual(parse_listening_length('PT78H39M'), 4719)
        self.assertEqual(parse_listening_length('PT45M'), 45)
        self.assertEqual(parse_listening_length('11 hours'), 660)
        self.assertEqual(parse_listening_length('1 hour and 1 minute'), 61)
        self.assertIsNone(parse_listening_length('Unabridged'))
        self.assertIsNone(parse_listening_length(None))


class PrefillPriceTest(unittest.TestCase):
    """On sale: the full price is Cost and the sale price Paid."""

    def test_sale(self):
        self.assertEqual(build_prefill({'price': 7.02, 'list_price': 7.80}, create_tags=False),
                         {'cost': 7.80, 'paid': 7.02})

    def test_kobo_sale_page(self):
        data = parse(parse_kobo, 'kobo-suncatcher.html.gz', 'https://www.kobo.com/au/en/ebook/suncatcher-9')
        data.pop('detected_format')
        prefill = build_prefill(data, create_tags=False)
        self.assertEqual((prefill['cost'], prefill['paid']), (7.80, 7.02))

    def test_not_on_sale_leaves_paid_blank(self):
        self.assertEqual(build_prefill({'price': 12.99, 'currency': '$'}, create_tags=False), {'cost': 12.99})

    def test_list_price_not_above_price_isnt_a_sale(self):
        self.assertEqual(build_prefill({'price': 12.99, 'list_price': 12.99}, create_tags=False), {'cost': 12.99})


class PreorderPageTest(unittest.TestCase):
    """Books not out yet: the release date, and a pre-order's price."""

    def test_amazon_kindle_preorder(self):
        data = parse(parse_amazon, 'amazon-tales-from-the-territory-kindle-preorder.html.gz',
                     'https://www.amazon.com.au/dp/B0GQZ7Y8DM')
        self.assertEqual(data['title'], 'Tales from the Territory')
        self.assertEqual(data['release_date'], '2026-12-01')
        self.assertEqual(data['detected_format'], 'Kindle')
        # The buy box's price, not the $9.99 of the first book in the
        # "customers also bought" carousel further down
        self.assertEqual(data['price'], 14.99)
        self.assertEqual((data['series_name'], data['series_number']), ('Legends & Lattes', 4.0))

    def test_kobo_preorder(self):
        # A pre-order's buy pad is laid out apart from the usual one
        data = parse(parse_kobo, 'kobo-tales-from-the-territory-preorder.html.gz',
                     'https://www.kobo.com/au/en/ebook/tales-from-the-territory')
        self.assertEqual(data['release_date'], '2026-12-01')
        self.assertEqual(data['price'], 14.99)
        self.assertEqual((data['series_name'], data['series_number']), ('Legends & Lattes', 4.0))

    def test_released_books_have_a_date_too(self):
        for parser, fixture, url, expected in (
                (parse_amazon, 'amazon-master-of-swords-kindle-phone.html.gz', 'https://www.amazon.com.au/dp/B0FLWLTHH5', '2025-08-21'),
                (parse_amazon, 'amazon-suncatcher-hardcover.html.gz', 'https://www.amazon.com.au/dp/B0HFBPRB78', '2026-08-11'),
                (parse_goodreads, 'goodreads-mossd-in-space.html.gz', 'https://www.goodreads.com/book/show/1', '2026-07-07'),
                (parse_kobo, 'kobo-lilith.html.gz', 'https://www.kobo.com/au/en/ebook/lilith', '2025-10-14')):
            self.assertEqual(parse(parser, fixture, url)['release_date'], expected, fixture)

    def test_date_formats(self):
        for text, expected in (('11 August 2026', '2026-08-11'), ('August 11, 2026', '2026-08-11'),
                               ('Release date: Aug 11, 2026', '2026-08-11'),
                               ('Expected publication July 7, 2026', '2026-07-07'),
                               ('Publisher : Tor (11 Aug. 2026)', '2026-08-11'),
                               ('Sept 3, 2026', '2026-09-03'),
                               ('31 February 2026', None), ('no date here', None), ('', None)):
            self.assertEqual(scrapers.parse_page_date(text), expected, text)

    def test_prefill_keeps_only_a_date_still_to_come(self):
        from datetime import date
        self.assertEqual(build_prefill({'release_date': '2026-12-01'}, create_tags=False,
                                       today=date(2026, 11, 21)),
                         {'release_date': '2026-12-01'})
        # Out already (or today): an ordinary book, nothing to wait for
        for day in (date(2026, 12, 1), date(2027, 1, 5)):
            self.assertEqual(build_prefill({'release_date': '2026-12-01'}, create_tags=False, today=day), {})


class SeriesPageTest(unittest.TestCase):
    """Series pages, as read by series monitoring and by the series count
    (System page scan, a series' Update Count)."""

    def soup(self, fixture):
        with gzip.open(os.path.join(FIXTURES, fixture), 'rt', encoding='utf-8') as f:
            return BeautifulSoup(f.read(), 'html.parser')

    def test_goodreads(self):
        with mock.patch.object(scrapers, 'fetch_page', return_value=self.soup('goodreads-series-monster-girls-in-space.html.gz')):
            detail = scrapers.scrape_goodreads_series_detail('https://www.goodreads.com/series/1')
            count = scrapers.scrape_goodreads_series('https://www.goodreads.com/series/1')
        self.assertEqual((detail['count'], count, len(detail['books'])), (9, 9, 9))
        self.assertEqual(detail['books'][0], {'title': "To Valor's Bid", 'series_number': 1.0,
                                              'url': 'https://www.goodreads.com/book/show/215155562-to-valor-s-bid'})
        self.assertEqual([b['series_number'] for b in detail['books']], [float(n) for n in range(1, 10)])

    def test_amazon(self):
        url = 'https://www.amazon.com.au/dp/B0CZN48ZQ4'
        with mock.patch.object(scrapers, 'fetch_page', return_value=self.soup('amazon-series-monster-girls-in-space.html.gz')):
            detail = scrapers.scrape_amazon_series_detail(url)
            count = scrapers.scrape_amazon_series(url)
        self.assertEqual((detail['count'], count, len(detail['books'])), (9, 9, 9))
        self.assertEqual(detail['books'][8]['series_number'], 9.0)
        self.assertEqual(detail['books'][8]['url'], 'https://www.amazon.com.au/gp/product/B0HLGFJL67')

    def test_count_falls_back_to_numbered_entries(self):
        books = [{'title': 'A', 'series_number': 1.0, 'url': None},
                 {'title': 'A box set', 'series_number': None, 'url': None},
                 {'title': 'B', 'series_number': 2.0, 'url': None}]
        read = lambda url: {'count': None, 'books': books}
        self.assertEqual(scrapers._series_page_count(read, 'u'), 2)
        unnumbered = lambda url: {'count': None, 'books': books[1:2]}
        self.assertEqual(scrapers._series_page_count(unnumbered, 'u'), 1)
        self.assertIsNone(scrapers._series_page_count(lambda url: {'count': None, 'books': []}, 'u'))

    def test_unreadable_page_is_none_but_a_block_still_raises(self):
        def broken(url):
            raise ValueError('layout changed')
        with self.assertLogs('scrapers', 'WARNING') as logged:
            self.assertIsNone(scrapers._series_page_count(broken, 'u'))
        self.assertIn('Reading the series page u failed', logged.output[0])

        def blocked(url):
            raise scrapers.ScrapeBlockedError('blocked')
        with self.assertRaises(scrapers.ScrapeBlockedError):
            scrapers._series_page_count(blocked, 'u')


class BookPageDetectionTest(unittest.TestCase):
    def test_supported_pages(self):
        for url, source in [
            ('https://www.goodreads.com/book/show/123-title', 'goodreads'),
            ('https://www.goodreads.com/en/book/show/123', 'goodreads'),
            ('https://www.amazon.com.au/Suncatcher-Mariah/dp/B0HFBPRB78/ref=sr_1_1', 'amazon'),
            ('https://www.amazon.com/gp/product/B0HFBPRB78', 'amazon'),
            ('https://www.kobo.com/au/en/ebook/moss-d-in-space-6', 'kobo'),
            ('https://www.kobo.com/au/en/audiobook/moss-d-in-space-5', 'kobo'),
            ('https://www.audible.com.au/pd/Apocalypse-Tamer-The-Complete-Series-Audiobook/B0D9WJVDZC', 'audible'),
            ('https://www.audible.com/pd/B0D9WJVDZC?ref=x', 'audible'),
            ('https://www.audible.co.uk/pd/Some-Title-Audiobook/B0D9WJVDZC/', 'audible'),
        ]:
            self.assertEqual(book_page_parser(url)[0], source, url)

    def test_everything_else_is_refused(self):
        for url in [
            'https://www.kobo.com/au/en/series/sapphic-western-wanderers',
            'https://www.audible.com.au/series/Apocalypse-Tamer-Audiobooks/B0C1PCG424',
            'https://www.audible.com.au/search?keywords=tamer',
            'https://www.audible.com.au.evil.example/pd/B0D9WJVDZC',
            'https://www.goodreads.com/author/show/123',
            'https://evil.example/www.goodreads.com/book/show/1',
            'https://www.goodreads.com.evil.example/book/show/1',
            'javascript:alert(1)',
            'file:///etc/passwd',
        ]:
            self.assertEqual(book_page_parser(url), (None, None), url)


class UrlKeyTest(unittest.TestCase):
    def test_same_book_however_linked(self):
        self.assertEqual(_url_key('https://www.goodreads.com/book/show/240019758-moss-d-in-space'),
                         _url_key('https://www.goodreads.com/en/book/show/240019758'))
        self.assertEqual(_url_key('https://www.amazon.com.au/Suncatcher/dp/b0hfbprb78/ref=x'),
                         _url_key('https://www.amazon.com.au/dp/B0HFBPRB78'))
        self.assertEqual(_url_key('https://www.kobo.com/au/en/ebook/suncatcher-9'),
                         _url_key('https://www.kobo.com/us/en/ebook/suncatcher-9?sId=1'))
        self.assertEqual(_url_key('https://www.audible.com.au/pd/Apocalypse-Tamer-Audiobook/B0D9WJVDZC?ref=a'),
                         _url_key('https://www.audible.com/pd/B0D9WJVDZC'))

    def test_asin_matches_across_amazon_sites(self):
        self.assertEqual(amazon_asin('https://www.amazon.com/dp/b0hfbprb78'),
                         amazon_asin('https://www.amazon.com.au/Suncatcher/dp/B0HFBPRB78/ref=x'))
        self.assertEqual(amazon_asin('https://www.amazon.com/gp/product/B0HFBPRB78?th=1'), 'B0HFBPRB78')
        self.assertIsNone(amazon_asin('https://www.amazon.com/s?k=suncatcher'))
        self.assertIsNone(amazon_asin(None))

    def test_different_books_differ(self):
        self.assertNotEqual(_url_key('https://www.goodreads.com/book/show/1'),
                            _url_key('https://www.goodreads.com/book/show/2'))


if __name__ == '__main__':
    unittest.main()
