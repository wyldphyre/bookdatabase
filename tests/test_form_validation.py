"""Checking what's typed into the book, author, series and read forms (the
v1.23.0 review fixes): a book form with a mistake comes back with what you
entered, numbers and links are checked, a read's status is one of the three,
pen names can't loop, and a replaced cover's file is removed.

Runs against a throwaway in-memory database with the app's blueprints and
template helpers, so it never touches instance/books.db or starts the
background schedulers.

Run from the repository root:  python -m unittest discover tests
"""
import io
import os
import shutil
import tempfile
import unittest

from PIL import Image

from models import db, Author, Book, BookFormat, Read, Series
from app_for_tests import make_test_app
from utils import http_url, parse_float, validate_rating


def png_upload(name='cover.png'):
    out = io.BytesIO()
    Image.new('RGB', (40, 60), 'teal').save(out, 'PNG')
    out.seek(0)
    return out, name


class FormTestCase(unittest.TestCase):
    def setUp(self):
        self.uploads = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.uploads)
        self.app = make_test_app(self.uploads)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.kindle = BookFormat(name='Kindle')
        db.session.add(self.kindle)
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()

    def post_book(self, url='/books/new', **fields):
        form = {'title': 'Tales from the Territory', 'format_id': str(self.kindle.id), 'owned': 'on'}
        form.update(fields)
        return self.client.post(url, data={k: v for k, v in form.items() if v is not None},
                                content_type='multipart/form-data')


class BookFormTest(FormTestCase):
    def test_a_mistake_brings_back_what_was_entered(self):
        response = self.post_book(title='', description='A long blurb I typed out', cost='12.99',
                                  goodreads_url='https://www.goodreads.com/book/show/1')
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 400)
        self.assertIn('Title is required', page)
        self.assertIn('A long blurb I typed out', page)
        self.assertIn('12.99', page)
        self.assertIn('https://www.goodreads.com/book/show/1', page)
        self.assertIn('Add New Book', page)
        self.assertEqual(Book.query.count(), 0)

    def test_a_mistake_on_edit_leaves_the_book_as_it_was(self):
        book = Book(title='Original', format_id=self.kindle.id, owned=True, cost=5.0)
        db.session.add(book)
        db.session.commit()
        response = self.post_book(f'/books/{book.id}/edit', title='Changed', cost='-3')
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 400)
        self.assertIn('Cost must be a number of zero or more', page)
        self.assertIn('value="Changed"', page)
        self.assertIn('Edit Book', page)
        db.session.expire_all()
        book = db.session.get(Book, book.id)
        self.assertEqual((book.title, book.cost), ('Original', 5.0))

    def test_numbers_must_be_numbers(self):
        for field in ('cost', 'paid', 'discounts', 'page_count', 'series_number'):
            for value in ('nan', 'inf', '-1', 'twelve'):
                response = self.post_book(**{field: value})
                self.assertEqual(response.status_code, 400, (field, value))
        self.assertEqual(Book.query.count(), 0)

    def test_good_numbers_saved(self):
        self.post_book(cost='12.99', paid='4.99', discounts='0', page_count='320', series_number='2.5')
        book = Book.query.one()
        self.assertEqual((book.cost, book.paid, book.page_count, book.series_number), (12.99, 4.99, 320, 2.5))

    def test_zero_amounts_survive_an_edit(self):
        # A free book's $0 used to show as an empty box, so saving the form
        # unchanged blanked it; likewise a prequel's series number 0
        book = Book(title='Free', format_id=self.kindle.id, owned=True, cost=0.0, paid=0.0,
                    discounts=0.0, series_number=0.0)
        db.session.add(book)
        db.session.commit()
        page = self.client.get(f'/books/{book.id}/edit').get_data(as_text=True)
        for field in ('cost', 'paid', 'discounts', 'series_number'):
            self.assertRegex(page, rf'name="{field}" value="0"', field)

    def test_nonsense_rating_is_no_rating(self):
        self.post_book(rating='nan')
        self.assertIsNone(Book.query.one().rating)
        book = Book.query.one()
        self.assertEqual(self.client.post(f'/books/{book.id}/rate', data={'rating': 'nan'}).status_code, 302)

    def test_links_must_be_web_addresses(self):
        response = self.post_book(amazon_url='javascript:alert(1)', kobo_url='https://www.kobo.com/au/en/ebook/x')
        self.assertEqual(response.status_code, 302)
        book = Book.query.one()
        self.assertIsNone(book.amazon_url)
        self.assertEqual(book.kobo_url, 'https://www.kobo.com/au/en/ebook/x')

    def test_book_cant_be_its_own_bundle_part(self):
        book = Book(title='Bundle', format_id=self.kindle.id, owned=True)
        db.session.add(book)
        db.session.commit()
        response = self.post_book(f'/books/{book.id}/edit', title='Bundle', parent_id=str(book.id))
        self.assertEqual(response.status_code, 400)
        response = self.post_book(f'/books/{book.id}/edit', title='Bundle', is_book_bundle='on',
                                  bundle_children='abc')
        self.assertEqual(response.status_code, 302)

    def test_replaced_cover_file_is_removed(self):
        self.post_book(cover_image=png_upload('first.png'))
        book = Book.query.one()
        first = book.cover_image
        self.assertTrue(os.path.exists(os.path.join(self.uploads, first)))
        self.post_book(f'/books/{book.id}/edit', cover_image=png_upload('second.png'))
        db.session.expire_all()
        second = db.session.get(Book, book.id).cover_image
        self.assertNotEqual(first, second)
        self.assertFalse(os.path.exists(os.path.join(self.uploads, first)))
        self.assertTrue(os.path.exists(os.path.join(self.uploads, second)))


class ReadStatusTest(FormTestCase):
    def test_only_the_three_statuses(self):
        book = Book(title='A Book', format_id=self.kindle.id, owned=True)
        db.session.add(book)
        db.session.commit()
        self.client.post(f'/books/{book.id}/reads', data={'status': 'Banana'})
        self.assertEqual(Read.query.count(), 0)
        self.client.post(f'/books/{book.id}/reads', data={'status': 'Completed'})
        read = Read.query.one()
        self.client.post(f'/reads/{read.id}', data={'status': 'Banana'})
        self.assertEqual(db.session.get(Read, read.id).status, 'Completed')


class AuthorAndSeriesTest(FormTestCase):
    def test_not_a_pen_name_of_itself(self):
        author = Author(name='Solo')
        db.session.add(author)
        db.session.commit()
        self.client.post(f'/authors/{author.id}/edit', data={'name': 'Solo', 'alias_of_id': str(author.id)})
        self.assertIsNone(db.session.get(Author, author.id).alias_of_id)

    def test_pen_names_stay_one_level_deep(self):
        main, pen, other = Author(name='Main'), Author(name='Pen'), Author(name='Other')
        db.session.add_all([main, pen, other])
        db.session.commit()
        pen.alias_of_id = main.id
        db.session.commit()
        # Naming a pen name means its main author
        self.client.post(f'/authors/{other.id}/edit', data={'name': 'Other', 'alias_of_id': str(pen.id)})
        self.assertEqual(db.session.get(Author, other.id).alias_of_id, main.id)
        # A main author becoming a pen name takes its pen names with it
        boss = Author(name='Boss')
        db.session.add(boss)
        db.session.commit()
        self.client.post(f'/authors/{main.id}/edit', data={'name': 'Main', 'alias_of_id': str(boss.id)})
        db.session.expire_all()
        self.assertEqual(db.session.get(Author, pen.id).alias_of_id, boss.id)
        self.assertEqual(db.session.get(Author, other.id).alias_of_id, boss.id)

    def test_links_checked(self):
        self.client.post('/authors/new', data={'name': 'Linked', 'website': 'javascript:alert(1)',
                                                'goodreads_url': 'https://www.goodreads.com/author/show/1'})
        author = Author.query.filter_by(name='Linked').one()
        self.assertIsNone(author.website)
        self.assertEqual(author.goodreads_url, 'https://www.goodreads.com/author/show/1')
        self.client.post('/series/new', data={'name': 'S', 'amazon_url': 'data:text/html,hi'})
        self.assertIsNone(Series.query.filter_by(name='S').one().amazon_url)

    def test_stored_links_shown_safely(self):
        author = Author(name='Old', website='javascript:alert(1)')
        db.session.add(author)
        db.session.commit()
        page = self.client.get(f'/authors/{author.id}').get_data(as_text=True)
        self.assertNotIn('javascript:alert', page)


class ParsingTest(unittest.TestCase):
    def test_parse_float(self):
        self.assertEqual(parse_float('12.5'), 12.5)
        for text in ('nan', 'inf', '-inf', 'abc', '', None):
            self.assertIsNone(parse_float(text), text)
        self.assertIsNone(validate_rating(parse_float('nan')))

    def test_http_url(self):
        self.assertEqual(http_url(' https://example.com/x '), 'https://example.com/x')
        for value in ('javascript:alert(1)', 'data:text/html,x', 'ftp://example.com', 'example.com', '', None):
            self.assertIsNone(http_url(value), value)


if __name__ == '__main__':
    unittest.main()
