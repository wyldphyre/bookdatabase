"""Audiobook progress (Phase 4): a book's length, progress logged in hours
and minutes, percentages shown as a time, and the Journal measuring
listening in time rather than pages.

Runs against a throwaway in-memory database (tests/app_for_tests.py).

Run from the repository root:  python -m unittest discover tests
"""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta

from models import db, Book, BookFormat, Read, ReadingProgress
from database import run_migrations
from utils import format_duration, parse_duration

from app_for_tests import make_test_app

NOW = datetime.now().replace(second=0, microsecond=0)
LENGTH = 11 * 60 + 40          # 11h 40m


class AudioTestCase(unittest.TestCase):
    def setUp(self):
        self.app = make_test_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.audio = BookFormat(name='Audiobook')
        self.kindle = BookFormat(name='Kindle')
        db.session.add_all([self.audio, self.kindle])
        db.session.commit()
        self.client = self.app.test_client()
        self.book = self.add_book()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()

    def add_book(self, title='Heaven', audio_minutes=LENGTH, page_count=200, reading=True, format_id=None, **fields):
        book = Book(title=title, format_id=format_id or self.audio.id, audio_minutes=audio_minutes,
                    page_count=page_count, owned=True, **fields)
        db.session.add(book)
        db.session.commit()
        if reading:
            db.session.add(Read(book=book, status='Reading', start_date=NOW - timedelta(days=3)))
            db.session.commit()
        return book

    def entry(self, unit, value, when=NOW, book=None):
        entry = ReadingProgress(read=(book or self.book).active_read, unit=unit, value=value, logged_at=when)
        db.session.add(entry)
        db.session.commit()
        return entry

    def log(self, book=None, htmx=False, **form):
        headers = {'HX-Request': 'true'} if htmx else {}
        return self.client.post(f'/books/{(book or self.book).id}/progress', data=form, headers=headers)


class DurationTest(unittest.TestCase):
    def test_format(self):
        self.assertEqual(format_duration(192), '3h 12m')
        self.assertEqual(format_duration(45), '45m')
        self.assertEqual(format_duration(660), '11h')
        self.assertEqual(format_duration(0), '0m')
        self.assertEqual(format_duration(59.6), '1h')

    def test_parse(self):
        self.assertEqual(parse_duration('3', '12'), 192)
        self.assertEqual(parse_duration('3', ''), 180)
        self.assertEqual(parse_duration('', '90'), 90)
        self.assertIsNone(parse_duration('', ''))
        self.assertIsNone(parse_duration('3.5', ''))
        self.assertIsNone(parse_duration('-1', '0'))


class PositionTest(AudioTestCase):
    def test_a_time_is_measured_against_the_length(self):
        entry = self.entry('time', 192)
        self.assertAlmostEqual(entry.fraction, 192 / LENGTH)
        self.assertEqual(entry.minutes, 192)
        self.assertIsNone(entry.position_page)          # the page count is the print edition's

    def test_a_percentage_is_shown_as_a_time(self):
        entry = self.entry('percent', 50)
        self.assertEqual(entry.minutes, LENGTH / 2)
        self.assertIsNone(entry.page)

    def test_without_a_length_no_pages_either(self):
        # Its page count is the print edition's: listening isn't pages read,
        # so the Journal and statistics leave the update unmeasured
        book = self.add_book('No length', audio_minutes=None)
        entry = self.entry('percent', 50, book=book)
        self.assertIsNone(entry.minutes)
        self.assertIsNone(entry.page)
        ebook = self.add_book('An ebook', audio_minutes=None, format_id=self.kindle.id)
        self.assertEqual(self.entry('percent', 50, book=ebook).page, 100)

    def test_audiobooks_start_in_time(self):
        self.assertEqual(self.book.default_progress_unit, 'time')
        self.assertEqual(self.add_book('No length', audio_minutes=None).default_progress_unit, 'percent')

    def test_shown_on_the_book_page(self):
        self.entry('time', 192)
        page = self.client.get(f'/books/{self.book.id}').get_data(as_text=True)
        self.assertIn('3h 12m of 11h 40m', page)
        self.assertIn('<span class="detail-fact-label">Length</span> 11h 40m', page)
        self.assertIn('name="hours"', page)                 # the quick update asks for a time

    def test_an_audiobook_wants_a_length_not_a_page_count(self):
        no_pages = self.add_book('No pages', page_count=None)
        page = self.client.get(f'/books/{no_pages.id}').get_data(as_text=True)
        self.assertNotIn('no page count', page)
        self.assertNotIn('This audiobook has no length', page)
        self.assertNotIn('Pages in the book', page)
        no_length = self.add_book('No length', page_count=None, audio_minutes=None)
        page = self.client.get(f'/books/{no_length.id}').get_data(as_text=True)
        self.assertIn('This audiobook has no length', page)
        self.assertNotIn('no page count', page)
        ebook = Book(title='Ebook', format_id=self.kindle.id, owned=True)
        db.session.add(ebook)
        db.session.commit()
        self.assertIn('This book has no page count', self.client.get(f'/books/{ebook.id}').get_data(as_text=True))

    def test_a_percentage_shown_as_a_time_on_the_book_page(self):
        self.entry('percent', 50)
        page = self.client.get(f'/books/{self.book.id}').get_data(as_text=True)
        self.assertIn('50% <span class="secondary">&middot; &asymp; 5h 50m of 11h 40m</span>', page)


class TimeLeftTest(AudioTestCase):
    def test_kept_as_entered_and_measured_from_the_end(self):
        entry = self.entry('left', 500)
        self.assertEqual(entry.value, 500)
        self.assertEqual(entry.minutes, LENGTH - 500)
        self.assertAlmostEqual(entry.fraction, 1 - 500 / LENGTH)
        self.assertIsNone(entry.position_page)

    def test_none_left_is_the_end(self):
        self.assertTrue(self.entry('left', 0).is_finished)

    def test_logged_in_hours_and_minutes(self):
        self.log(unit='left', hours='8', minutes='20')
        entry = ReadingProgress.query.one()
        self.assertEqual((entry.unit, entry.value), ('left', 500))

    def test_more_than_the_length(self):
        self.log(unit='left', hours='12', minutes='0')
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_needs_a_length(self):
        book = self.add_book('No length', audio_minutes=None)
        self.log(book, unit='left', hours='1', minutes='0')
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_shown_as_time_left(self):
        self.entry('left', 500)
        page = self.client.get(f'/books/{self.book.id}').get_data(as_text=True)
        self.assertIn('8h 20m left of 11h 40m', page)
        self.assertIn('<option value="left" selected>time left</option>', page)

    def test_the_quick_update_asks_for_time_left_after_one(self):
        self.entry('left', 500)
        response = self.log(htmx=True, unit='left', hours='8', minutes='0', source='dashboard',
                            read_id=str(self.book.active_read.id))
        html = response.get_data(as_text=True)
        self.assertIn('8h left of 11h 40m', html)
        self.assertIn('<span>m left</span>', html)
        self.assertIn('placeholder="8"', html)              # the last position, as time left

    def test_the_journal_counts_the_time_listened(self):
        day = NOW.replace(hour=0, minute=0) - timedelta(days=1)
        self.entry('time', 60, when=day.replace(hour=8))
        self.entry('left', LENGTH - 105, when=day.replace(hour=21))   # 1h 45m in
        page = self.client.get(f"/journal?month={day:%Y-%m}").get_data(as_text=True)
        self.assertIn('1h &rarr; 9h 55m left', page)
        self.assertIn('+45m', page)


class LoggingTest(AudioTestCase):
    def test_logged_in_hours_and_minutes(self):
        self.log(unit='time', hours='3', minutes='12')
        entry = ReadingProgress.query.one()
        self.assertEqual((entry.unit, entry.value), ('time', 192))

    def test_from_the_dashboard(self):
        response = self.log(htmx=True, unit='time', hours='1', minutes='5', source='dashboard',
                            read_id=str(self.book.active_read.id))
        self.assertIn('1h 5m of 11h 40m', response.get_data(as_text=True))

    def test_past_the_end(self):
        self.log(unit='time', hours='12', minutes='0')
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_needs_a_time(self):
        self.log(unit='time', hours='', minutes='')
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_needs_a_length(self):
        book = self.add_book('No length', audio_minutes=None)
        self.log(book, unit='time', hours='1', minutes='0')
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_not_by_page(self):
        self.log(unit='page', value='50')
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_still_by_percentage(self):
        self.log(unit='percent', value='40')
        self.assertEqual(ReadingProgress.query.one().minutes, LENGTH * 0.4)

    def test_the_end_offers_to_complete(self):
        self.assertTrue(self.entry('time', LENGTH).is_finished)

    def test_editing_keeps_the_time(self):
        entry = self.entry('time', 192)
        self.client.post(f'/progress/{entry.id}', data={'unit': 'time', 'hours': '4', 'minutes': '0',
                                                        'logged_at': NOW.strftime('%Y-%m-%dT%H:%M')})
        db.session.expire_all()
        self.assertEqual(db.session.get(ReadingProgress, entry.id).value, 240)

    def test_a_bundle_needs_its_length_for_time(self):
        # An audiobook bundle with a length is logged in time (test_audio_bundles.py)
        bundle = Book(title='Omnibus', format_id=self.audio.id, page_count=1000, is_book_bundle=True, owned=True)
        db.session.add(bundle)
        db.session.commit()
        db.session.add(Book(title='Part 1', format_id=self.audio.id, parent_id=bundle.id, owned=True))
        db.session.commit()
        self.assertFalse(bundle.bundle_in_time)
        self.client.post(f'/books/{bundle.id}/progress', data={'unit': 'time', 'hours': '1', 'minutes': '0'})
        self.assertEqual(ReadingProgress.query.count(), 0)

class JournalTest(AudioTestCase):
    def test_listening_is_measured_in_time(self):
        day = NOW.replace(hour=0, minute=0) - timedelta(days=1)
        self.entry('time', 60, when=day.replace(hour=8))
        self.entry('time', 105, when=day.replace(hour=21))
        page = self.client.get(f"/journal?month={day:%Y-%m}").get_data(as_text=True)
        self.assertIn('+45m', page)
        self.assertIn('1h &rarr; 1h 45m', page)
        self.assertIn('&middot; 45m listened</span>', page)
        self.assertNotIn(' pages</span>', page)


class BookFormTest(AudioTestCase):
    def edit(self, **fields):
        form = {'title': 'Heaven', 'format_id': str(self.audio.id), 'owned': 'on', **fields}
        response = self.client.post(f'/books/{self.book.id}/edit', data=form, content_type='multipart/form-data')
        db.session.expire_all()
        return response, db.session.get(Book, self.book.id)

    def test_shown_for_editing(self):
        page = self.client.get(f'/books/{self.book.id}/edit').get_data(as_text=True)
        self.assertIn('name="audio_hours" value="11"', page)
        self.assertIn('name="audio_mins" value="40"', page)

    def test_saved(self):
        _, book = self.edit(audio_hours='9', audio_mins='5')
        self.assertEqual(book.audio_minutes, 545)

    def test_cleared(self):
        _, book = self.edit(audio_hours='', audio_mins='')
        self.assertIsNone(book.audio_minutes)

    def test_filled_in_from_a_captured_page(self):
        import capture
        token = capture.hold({'title': 'Apocalypse Tamer', 'subtitle': 'A LitRPG Series Bundle',
                              'audio_minutes': 4719, 'format_id': self.audio.id,
                              'audible_url': 'https://www.audible.com.au/pd/B0D9WJVDZC'})
        page = self.client.get(f'/books/new?capture={token}').get_data(as_text=True)
        self.assertIn('name="subtitle" value="A LitRPG Series Bundle"', page)
        self.assertIn('name="audio_hours" value="78"', page)
        self.assertIn('name="audio_mins" value="39"', page)
        self.assertIn('value="https://www.audible.com.au/pd/B0D9WJVDZC"', page)

    def test_audible_link_saved(self):
        _, book = self.edit(audible_url='https://www.audible.com.au/pd/B0D9WJVDZC')
        self.assertEqual(book.audible_url, 'https://www.audible.com.au/pd/B0D9WJVDZC')
        page = self.client.get(f'/books/{book.id}').get_data(as_text=True)
        self.assertIn('View on Audible', page)

    def test_a_mistake_comes_back_as_typed(self):
        response, book = self.edit(audio_hours='nine', audio_mins='5')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(book.audio_minutes, LENGTH)
        self.assertIn('name="audio_hours" value="nine"', response.get_data(as_text=True))


class MigrationTest(unittest.TestCase):
    def test_adds_the_length_and_audible_link(self):
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, 'books.db')
        app = make_test_app(database_uri=f'sqlite:///{path}')
        with app.app_context():
            db.create_all()
            db.engine.dispose()
        conn = sqlite3.connect(path)
        conn.executescript("""
            ALTER TABLE book DROP COLUMN audio_minutes;
            ALTER TABLE book DROP COLUMN audible_url;
            CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
            DELETE FROM schema_version;
            INSERT INTO schema_version VALUES (19);
        """)
        conn.close()
        with app.app_context():
            run_migrations()
            db.engine.dispose()
        conn = sqlite3.connect(path)
        columns = [row[1] for row in conn.execute('PRAGMA table_info(book)')]
        self.assertIn('audio_minutes', columns)
        self.assertIn('audible_url', columns)
        conn.close()


if __name__ == '__main__':
    unittest.main()
