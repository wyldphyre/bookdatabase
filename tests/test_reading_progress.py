"""The reading progress log: entries on a read, the forms that add, edit and
delete them, and the dashboard's quick update.

Runs against a throwaway in-memory database (tests/app_for_tests.py).

Run from the repository root:  python -m unittest discover tests
"""
import unittest
from datetime import datetime, timedelta

from models import db, Book, BookFormat, Read, ReadingProgress, ReadingQueue
from data_transfer import _serialize_tables

from app_for_tests import make_test_app

NOW = datetime.now()


class ProgressTestCase(unittest.TestCase):
    def setUp(self):
        self.app = make_test_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.kindle = BookFormat(name='Kindle')
        self.paperback = BookFormat(name='Paperback')
        db.session.add_all([self.kindle, self.paperback])
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()

    def add_book(self, title='Tales from the Territory', page_count=400, fmt=None, reading=True, **fields):
        book = Book(title=title, format_id=(fmt or self.kindle).id, page_count=page_count, **fields)
        db.session.add(book)
        db.session.commit()
        if reading:
            db.session.add(Read(book_id=book.id, status='Reading', start_date=NOW - timedelta(days=5)))
            db.session.commit()
        return book

    def log(self, book, value, htmx=False, **form):
        form = {'value': str(value), **form}
        headers = {'HX-Request': 'true'} if htmx else {}
        return self.client.post(f'/books/{book.id}/progress', data=form, headers=headers)

    def entries(self):
        return ReadingProgress.query.order_by(ReadingProgress.logged_at, ReadingProgress.id).all()


class PositionTest(ProgressTestCase):
    def entry(self, book, unit, value):
        entry = ReadingProgress(read=book.active_read, unit=unit, value=value, logged_at=NOW)
        db.session.add(entry)
        db.session.commit()
        return entry

    def test_a_percentage_is_kept_and_shown_as_a_page(self):
        book = self.add_book(page_count=660)
        entry = self.entry(book, 'percent', 62)
        self.assertEqual(entry.value, 62)
        self.assertEqual(entry.page, 409)
        self.assertAlmostEqual(entry.fraction, 0.62)

    def test_a_page_is_kept_and_shown_as_a_percentage(self):
        entry = self.entry(self.add_book(page_count=400), 'page', 100)
        self.assertEqual(entry.page, 100)
        self.assertEqual(entry.percent, 25)

    def test_the_converted_figure_follows_a_corrected_page_count(self):
        book = self.add_book(page_count=400)
        entry = self.entry(book, 'percent', 50)
        book.page_count = 500
        db.session.commit()
        self.assertEqual(entry.page, 250)

    def test_a_page_with_no_page_count(self):
        book = self.add_book(page_count=400)
        entry = self.entry(book, 'page', 100)
        book.page_count = None
        db.session.commit()
        self.assertIsNone(entry.fraction)
        self.assertFalse(entry.is_finished)

    def test_finished(self):
        self.assertTrue(self.entry(self.add_book('A'), 'percent', 100).is_finished)
        self.assertTrue(self.entry(self.add_book('B', page_count=300), 'page', 300).is_finished)
        self.assertFalse(self.entry(self.add_book('C'), 'percent', 99).is_finished)

    def test_first_unit_follows_the_format(self):
        self.assertEqual(self.add_book('E-book').active_read.progress_unit, 'percent')
        self.assertEqual(self.add_book('Paper', fmt=self.paperback).active_read.progress_unit, 'page')
        self.assertEqual(self.add_book('No count', fmt=self.paperback, page_count=None)
                         .active_read.progress_unit, 'percent')

    def test_later_updates_use_the_unit_of_the_last(self):
        book = self.add_book(fmt=self.paperback)
        self.entry(book, 'percent', 10)
        self.assertEqual(book.active_read.progress_unit, 'percent')


class LoggingTest(ProgressTestCase):
    def test_logs_on_the_active_read(self):
        book = self.add_book()
        response = self.log(book, 37, unit='percent')
        self.assertEqual(response.status_code, 302)
        [entry] = self.entries()
        self.assertEqual((entry.read_id, entry.unit, entry.value), (book.active_read.id, 'percent', 37))
        self.assertLess(abs((entry.logged_at - datetime.now()).total_seconds()), 60)

    def test_a_percent_sign_is_accepted(self):
        self.log(self.add_book(), '37%', unit='percent')
        self.assertEqual(self.entries()[0].value, 37)

    def test_an_earlier_time_can_be_given(self):
        when = (NOW - timedelta(days=2)).replace(second=0, microsecond=0)
        self.log(self.add_book(), 20, unit='percent', logged_at=when.strftime('%Y-%m-%dT%H:%M'), note='On the train')
        [entry] = self.entries()
        self.assertEqual(entry.logged_at, when)
        self.assertEqual(entry.note, 'On the train')

    def test_refused(self):
        book = self.add_book(page_count=300)
        for form in ({'value': '101', 'unit': 'percent'},
                     {'value': '-1', 'unit': 'percent'},
                     {'value': 'lots', 'unit': 'percent'},
                     {'value': '301', 'unit': 'page'},
                     {'value': '12.5', 'unit': 'page'},
                     {'value': '10', 'unit': 'chapter'},
                     {'value': '10', 'unit': 'percent',
                      'logged_at': (NOW + timedelta(days=1)).strftime('%Y-%m-%dT%H:%M')},
                     {'value': '10', 'unit': 'percent',      # before the read started
                      'logged_at': (NOW - timedelta(days=9)).strftime('%Y-%m-%dT%H:%M')},
                     {'value': '10', 'unit': 'percent', 'logged_at': 'yesterday'}):
            self.client.post(f'/books/{book.id}/progress', data=form)
            self.assertEqual(self.entries(), [], form)

    def test_by_page_needs_a_page_count(self):
        book = self.add_book(page_count=None)
        self.log(book, 50, unit='page')
        self.assertEqual(self.entries(), [])
        self.log(book, 50, unit='page', page_count='200')
        self.assertEqual(self.entries()[0].percent, 25)
        self.assertEqual(db.session.get(Book, book.id).page_count, 200)

    def test_going_back_is_saved_with_a_warning(self):
        book = self.add_book()
        self.log(book, 40, unit='percent')
        response = self.log(book, 30, unit='percent')
        self.assertEqual([e.value for e in self.entries()], [40, 30])
        with self.client.session_transaction() as session:
            messages = session.get('_flashes', [])
        self.assertIn(('warning', "That's behind the update before it (40%). It's saved, in case you went back"),
                      messages)
        self.assertEqual(response.status_code, 302)

    def test_no_active_read(self):
        book = self.add_book(reading=False, want_to_read=True)
        db.session.add(ReadingQueue(book_id=book.id, position=1))
        db.session.commit()
        self.log(book, 10, unit='percent')
        self.assertEqual(self.entries(), [])                  # not without asking

        when = (NOW - timedelta(days=1)).replace(hour=21, minute=5, second=0, microsecond=0)
        self.log(book, 10, unit='percent', start='1', logged_at=when.strftime('%Y-%m-%dT%H:%M'))
        read = db.session.get(Book, book.id).active_read
        self.assertEqual(read.start_date, when.replace(hour=0, minute=0))
        self.assertEqual([e.read_id for e in self.entries()], [read.id])
        self.assertFalse(db.session.get(Book, book.id).want_to_read)
        self.assertEqual(ReadingQueue.query.count(), 0)

    def test_not_on_a_bundle(self):
        bundle = self.add_book('Omnibus', reading=False)
        self.add_book('Book 1', parent_id=bundle.id)
        self.log(bundle, 10, unit='percent', start='1')
        self.assertEqual(self.entries(), [])
        self.assertEqual(Read.query.filter_by(book_id=bundle.id).count(), 0)


class DashboardTest(ProgressTestCase):
    def test_card_shows_progress_and_a_box(self):
        book = self.add_book(page_count=660)
        self.log(book, 62, unit='percent')
        page = self.client.get('/').get_data(as_text=True)
        self.assertIn('<progress value="62.0" max="100">', page)
        self.assertIn('62% <span class="secondary">&middot; &asymp; p. 409 of 660</span>', page)
        self.assertIn(f'hx-target="#read-progress-{book.active_read.id}"', page)

    def test_quick_update_sends_back_the_block(self):
        book = self.add_book()
        response = self.log(book, 55, htmx=True, unit='percent', source='dashboard', read_id=book.active_read.id)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertTrue(html.lstrip().startswith(f'<div class="read-progress" id="read-progress-{book.active_read.id}">'))
        self.assertIn('placeholder="55"', html)
        self.assertEqual(self.entries()[0].value, 55)

    def test_quick_update_shows_what_was_wrong_in_place(self):
        book = self.add_book()
        response = self.log(book, 120, htmx=True, unit='percent', source='dashboard', read_id=book.active_read.id)
        self.assertIn("A percentage can&#39;t be more than 100", response.get_data(as_text=True))
        self.assertEqual(self.entries(), [])

    def test_at_the_end_it_suggests_completing(self):
        book = self.add_book()
        response = self.log(book, 100, htmx=True, unit='percent', source='dashboard', read_id=book.active_read.id)
        self.assertIn('At the end: mark it complete?', response.get_data(as_text=True))

    def test_a_read_finished_elsewhere_isnt_logged(self):
        book = self.add_book()
        read_id = book.active_read.id
        book.active_read.status = 'Completed'
        db.session.commit()
        response = self.log(book, 50, htmx=True, unit='percent', source='dashboard', read_id=read_id)
        self.assertEqual(response.headers.get('HX-Refresh'), 'true')
        self.assertEqual(self.entries(), [])


class EditingTest(ProgressTestCase):
    def setUp(self):
        super().setUp()
        self.book = self.add_book()
        self.log(self.book, 30, unit='percent')
        self.entry = self.entries()[0]

    def test_edit(self):
        when = (NOW - timedelta(days=1)).replace(second=0, microsecond=0)
        self.client.post(f'/progress/{self.entry.id}',
                         data={'value': '35', 'unit': 'percent', 'logged_at': when.strftime('%Y-%m-%dT%H:%M')})
        entry = db.session.get(ReadingProgress, self.entry.id)
        self.assertEqual((entry.value, entry.logged_at), (35, when))

    def test_edit_is_checked(self):
        self.client.post(f'/progress/{self.entry.id}', data={'value': '135', 'unit': 'percent'})
        self.assertEqual(db.session.get(ReadingProgress, self.entry.id).value, 30)

    def test_delete(self):
        self.client.post(f'/progress/{self.entry.id}/delete')
        self.assertEqual(self.entries(), [])
        self.assertIsNotNone(self.book.active_read)          # the read stays

    def test_deleting_the_read_deletes_its_log(self):
        self.client.post(f'/reads/{self.book.active_read.id}/delete')
        self.assertEqual(self.entries(), [])

    def test_deleting_the_book_deletes_its_log(self):
        self.client.delete(f'/books/{self.book.id}/delete')
        self.assertEqual(self.entries(), [])

    def test_book_page_shows_the_log(self):
        page = self.client.get(f'/books/{self.book.id}?tab=reads').get_data(as_text=True)
        self.assertIn('1 progress update', page)
        self.assertIn(f'action="/progress/{self.entry.id}"', page)
        self.assertIn('at 30%', page)

    def test_backup_includes_the_log(self):
        rows = _serialize_tables()['reading_progress']
        self.assertEqual([(r['unit'], r['value']) for r in rows], [('percent', 30)])


if __name__ == '__main__':
    unittest.main()
