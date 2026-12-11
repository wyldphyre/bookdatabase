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
from datetime import datetime

from PIL import Image

from models import db, Author, Book, BookFormat, Read, Series
from app_for_tests import make_test_app
from utils import http_url, parse_date_time, parse_float, validate_rating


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


class ReadTimeTest(FormTestCase):
    """A read's start and finish: a date, and a time of day if you want one."""

    def setUp(self):
        super().setUp()
        self.book = Book(title='A Book', format_id=self.kindle.id, owned=True)
        db.session.add(self.book)
        db.session.commit()

    def read(self, **fields):
        read = Read(book=self.book, **fields)
        db.session.add(read)
        db.session.commit()
        return read

    def edit(self, read, **form):
        self.client.post(f'/reads/{read.id}', data=form)
        db.session.expire_all()
        return db.session.get(Read, read.id)

    def test_a_time_is_shown_for_editing(self):
        self.read(status='Completed', start_date=datetime(2026, 12, 6), finish_date=datetime(2026, 12, 9, 19, 56, 14))
        page = self.client.get(f'/books/{self.book.id}?tab=reads').get_data(as_text=True)
        self.assertIn('name="finish_date_time" aria-label="Finish time (optional)"\n               value="19:56"', page)
        self.assertIn('name="start_date_time" aria-label="Start time (optional)"\n               value=""', page)

    def test_saving_keeps_a_time_it_didnt_change(self):
        finished = datetime(2026, 12, 9, 19, 56, 14, 953942)
        read = self.edit(self.read(status='Completed', start_date=datetime(2026, 12, 6), finish_date=finished),
                         status='Completed', start_date='2026-12-06', start_date_time='',
                         finish_date='2026-12-09', finish_date_time='19:56')
        self.assertEqual(read.finish_date, finished)
        self.assertEqual(read.start_date, datetime(2026, 12, 6))

    def test_a_time_can_be_changed_or_cleared(self):
        read = self.read(status='Completed', start_date=datetime(2026, 12, 6, 8, 0), finish_date=datetime(2026, 12, 9, 19, 56))
        read = self.edit(read, status='Completed', start_date='2026-12-06', start_date_time='',
                         finish_date='2026-12-09', finish_date_time='22:15')
        self.assertEqual(read.start_date, datetime(2026, 12, 6))
        self.assertEqual(read.finish_date, datetime(2026, 12, 9, 22, 15))

    def test_a_new_read_can_have_times(self):
        self.client.post(f'/books/{self.book.id}/reads', data={
            'status': 'Completed', 'start_date': '2026-12-06', 'start_date_time': '07:30',
            'finish_date': '2026-12-06', 'finish_date_time': '21:05'})
        read = Read.query.one()
        self.assertEqual((read.start_date, read.finish_date), (datetime(2026, 12, 6, 7, 30), datetime(2026, 12, 6, 21, 5)))

    def test_finishing_before_starting_the_same_day(self):
        read = self.read(status='Reading', start_date=datetime(2026, 12, 6, 9, 0))
        read = self.edit(read, status='Completed', start_date='2026-12-06', start_date_time='09:00',
                         finish_date='2026-12-06', finish_date_time='08:00')
        self.assertEqual(read.status, 'Reading')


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

    def test_parse_date_time(self):
        self.assertEqual(parse_date_time('2026-12-09', ''), datetime(2026, 12, 9))
        self.assertEqual(parse_date_time('2026-12-09', '19:56'), datetime(2026, 12, 9, 19, 56))
        self.assertEqual(parse_date_time('2026-12-09', '19:56:30'), datetime(2026, 12, 9, 19, 56))
        self.assertEqual(parse_date_time('2026-12-09', 'teatime'), datetime(2026, 12, 9))
        self.assertIsNone(parse_date_time('', '19:56'))

    def test_http_url(self):
        self.assertEqual(http_url(' https://example.com/x '), 'https://example.com/x')
        for value in ('javascript:alert(1)', 'data:text/html,x', 'ftp://example.com', 'example.com', '', None):
            self.assertIsNone(http_url(value), value)


if __name__ == '__main__':
    unittest.main()
