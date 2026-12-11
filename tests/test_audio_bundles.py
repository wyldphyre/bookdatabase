"""Audiobook bundles (Phase 5): books placed by the minute they start at,
progress in time or time left, split across the books, the questions an
update asks, the start times form, and the Journal.

Runs against a throwaway database (tests/app_for_tests.py).

Run from the repository root:  python -m unittest discover tests
"""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta

from models import db, Book, BookFormat, Read, ReadingProgress
from database import run_migrations
import bundle_progress

from app_for_tests import make_test_app

NOW = datetime.now().replace(second=0, microsecond=0)


class AudioBundleTestCase(unittest.TestCase):
    """A 10-hour (600-minute) audiobook bundle of three books, starting at
    0:00, 3h 20m and 6h 40m: 200 minutes each. One percent is 6 minutes."""

    def setUp(self):
        self.app = make_test_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.audio = BookFormat(name='Audiobook')
        db.session.add(self.audio)
        db.session.commit()
        self.bundle = Book(title='Complete Series', format_id=self.audio.id, audio_minutes=600,
                           is_book_bundle=True, owned=True)
        db.session.add(self.bundle)
        db.session.commit()
        self.books = []
        for number, start in enumerate((0, 200, 400), start=1):
            book = Book(title=f'Book {number}', format_id=self.audio.id, series_number=number, owned=True,
                        parent_id=self.bundle.id, bundle_start_minute=start, audio_minutes=190)
            db.session.add(book)
            self.books.append(book)
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()

    def start(self, book, days_ago=10):
        read = Read(book=book, status='Reading', start_date=NOW - timedelta(days=days_ago))
        db.session.add(read)
        db.session.commit()
        return read

    def entry(self, value, unit='time', when=None):
        entry = ReadingProgress(bundle=self.bundle, unit=unit, value=value, logged_at=when or NOW - timedelta(days=1))
        db.session.add(entry)
        db.session.commit()
        return entry

    def log(self, minutes, unit='time', htmx=False, **form):
        data = {'hours': str(minutes // 60), 'minutes': str(minutes % 60), 'unit': unit, **form}
        headers = {'HX-Request': 'true'} if htmx else {}
        return self.client.post(f'/books/{self.bundle.id}/progress', data=data, headers=headers)

    def key(self, kind, number):
        return f'{kind}-{self.books[number - 1].id}'

    def reads(self, number):
        return Read.query.filter_by(book_id=self.books[number - 1].id).all()


class PlacesTest(AudioBundleTestCase):
    def test_in_time_with_a_length(self):
        self.assertTrue(self.bundle.bundle_in_time)
        self.assertEqual(self.bundle.default_progress_unit, 'time')
        self.bundle.audio_minutes = None
        self.assertFalse(self.bundle.bundle_in_time)

    def test_ranges_from_start_minutes(self):
        # A start at minute S is placed as page S + 1, so the first book's 0:00 counts
        self.assertEqual([(r.child.title, r.first, r.last) for r in self.bundle.bundle_ranges],
                         [('Book 1', 1, 200), ('Book 2', 201, 400), ('Book 3', 401, 600)])

    def test_each_books_progress_from_minutes_listened(self):
        self.entry(300)                                   # 5h: halfway through book 2
        self.assertEqual(self.books[1].progress_in_bundle, 0.5)
        self.assertEqual(self.books[0].progress_in_bundle, 1)
        self.assertEqual(self.books[2].progress_in_bundle, 0)

    def test_time_left_and_percent_place_you_the_same(self):
        for unit, value in (('time', 300), ('left', 300), ('percent', 50)):
            entry = self.entry(value, unit=unit)
            self.assertEqual(entry.bundle_position, 300, unit)
            self.assertEqual(entry.minutes, 300, unit)
            self.assertIsNone(entry.position_page, unit)

    def test_a_book_without_a_start_isnt_placed(self):
        self.books[2].bundle_start_minute = None
        self.assertEqual([r.child.title for r in self.bundle.bundle_ranges], ['Book 1', 'Book 2'])
        self.assertEqual(self.bundle.bundle_ranges[-1].last, 600)
        self.assertIsNone(self.books[2].bundle_range)

    def test_leaving_the_bundle_clears_the_start_minute(self):
        self.books[1].parent_id = None
        db.session.commit()
        self.assertIsNone(self.books[1].bundle_start_minute)

    def test_page_bundles_are_as_they_were(self):
        kindle = BookFormat(name='Kindle')
        db.session.add(kindle)
        db.session.commit()
        ebook = Book(title='Omnibus', format_id=kindle.id, page_count=1000, is_book_bundle=True)
        db.session.add(ebook)
        db.session.commit()
        db.session.add(Book(title='Part', format_id=kindle.id, parent_id=ebook.id, bundle_start_page=12))
        db.session.commit()
        self.assertFalse(ebook.bundle_in_time)
        self.assertEqual([(r.first, r.last) for r in ebook.bundle_ranges], [(12, 1000)])


class QuestionsTest(AudioBundleTestCase):
    def asked(self, position, unit='time'):
        return {q.key: q.default for q in bundle_progress.questions(self.bundle, position, unit, NOW)}

    def test_into_the_next_book(self):
        self.start(self.books[0])
        self.assertEqual(self.asked(250), {self.key('complete', 1): True, self.key('start', 2): True})

    def test_nothing_within_a_book(self):
        self.start(self.books[0])
        self.assertEqual(self.asked(150), {})

    def test_the_end_of_a_book_exactly(self):
        self.start(self.books[0])
        self.assertEqual(self.asked(200), {self.key('complete', 1): True})

    def test_a_percentage_just_past_a_start_may_be_rounding(self):
        self.start(self.books[0])
        # 34% is 204 minutes, 4 in: within 1% (6 minutes) of book 2's start
        self.assertEqual(self.asked(204, unit='percent')[self.key('start', 2)], False)
        self.assertEqual(self.asked(204, unit='time')[self.key('start', 2)], True)

    def test_over_a_whole_book(self):
        self.start(self.books[0])
        self.entry(150, when=NOW - timedelta(days=2))
        self.assertEqual(self.asked(450), {self.key('complete', 1): True, self.key('skipped', 2): True,
                                           self.key('start', 3): True})


class LoggingTest(AudioBundleTestCase):
    def test_logged_in_time(self):
        self.start(self.books[0])
        self.log(130)
        entry = ReadingProgress.query.one()
        self.assertEqual((entry.bundle_id, entry.unit, entry.value), (self.bundle.id, 'time', 130))

    def test_logged_as_time_left(self):
        self.start(self.books[0])
        self.log(450, unit='left')
        entry = ReadingProgress.query.one()
        self.assertEqual((entry.unit, entry.value, entry.bundle_position), ('left', 450, 150))

    def test_asks_before_saving_and_says_where(self):
        self.start(self.books[0])
        page = self.log(250).get_data(as_text=True)
        self.assertIn('At 4h 10m into Complete Series:', page)
        self.assertIn("You've finished <strong>Book 1</strong>", page)
        self.assertIn('name="hours" value="4"', page)        # the update, carried in its boxes
        self.assertIn('name="minutes" value="10"', page)
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_time_left_asks_too(self):
        self.start(self.books[0])
        page = self.log(350, unit='left').get_data(as_text=True)
        self.assertIn('With 5h 50m left of Complete Series:', page)

    def test_answering_finishes_and_starts(self):
        self.start(self.books[0])
        self.log(250, confirmed='1', **{self.key('complete', 1): '1', self.key('start', 2): '1'})
        self.assertEqual(self.reads(1)[0].status, 'Completed')
        self.assertEqual(self.reads(2)[0].status, 'Reading')
        self.assertEqual(ReadingProgress.query.one().value, 250)

    def test_not_by_page(self):
        self.client.post(f'/books/{self.bundle.id}/progress', data={'unit': 'page', 'value': '50'})
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_not_past_the_end(self):
        self.log(601)
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_not_in_time_without_a_length(self):
        self.bundle.audio_minutes = None
        db.session.commit()
        self.log(60)
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_from_the_dashboard_card(self):
        read = self.start(self.books[1])
        self.entry(250)
        page = self.client.get('/').get_data(as_text=True)
        self.assertIn('25% <span class="secondary">&middot; &asymp; 48m of 3h 10m</span>', page)
        self.assertIn('Bundle: 4h 10m of 10h', page)
        self.assertIn('name="hours"', page)
        html = self.log(280, htmx=True, source='dashboard', read_id=read.id).get_data(as_text=True)
        self.assertIn('Bundle: 4h 40m of 10h', html)


class PagesTest(AudioBundleTestCase):
    def test_bundle_page(self):
        self.entry(300)
        page = self.client.get(f'/books/{self.bundle.id}').get_data(as_text=True)
        self.assertIn('5h of 10h <span class="secondary">&middot; 50%</span>', page)
        self.assertIn('In <a href="/books/%d">Book 2</a>:' % self.books[1].id, page)
        self.assertIn('3h 20m&ndash;6h 40m &middot; 50%', page)
        self.assertIn('0m&ndash;3h 20m', page)
        self.assertIn('Start Times&hellip;', page)
        self.assertNotIn('Start Pages&hellip;', page)
        self.assertIn(f'name="start_{self.books[1].id}_hours" min="0" step="1" inputmode="numeric" '
                      f'aria-label="Hours, Book 2"\n           value="3"', page)

    def test_reading_history_places_each_update(self):
        self.entry(300)
        page = self.client.get(f'/books/{self.bundle.id}?tab=reads').get_data(as_text=True)
        self.assertIn('in Book 2 (50%)', page)

    def test_journal_counts_time_listened(self):
        day = NOW.replace(hour=0, minute=0) - timedelta(days=1)
        self.entry(255, when=day.replace(hour=8))
        self.entry(300, when=day.replace(hour=21))
        page = self.client.get(f'/journal?month={day:%Y-%m}').get_data(as_text=True)
        self.assertIn('+45m', page)
        self.assertIn('45m listened', page)
        self.assertIn('in Book 2 (50%)', page)
        self.assertNotIn(' pages</span>', page)

    def test_journal_puts_a_start_on_its_update(self):
        day = NOW.replace(hour=0, minute=0) - timedelta(days=1)
        self.entry(250, when=day.replace(hour=21))
        db.session.add(Read(book=self.books[1], status='Reading', start_date=day))
        db.session.commit()
        page = self.client.get(f'/journal?month={day:%Y-%m}').get_data(as_text=True)
        self.assertNotIn('class="journal-read"', page)
        self.assertIn('>Started</span> <a href="/books/%d">Book 2</a>' % self.books[1].id, page)


class StartTimesTest(AudioBundleTestCase):
    def save(self, length=('10', '0'), **starts):
        form = {'length_hours': length[0], 'length_mins': length[1]}
        for number, (hours, mins) in starts.items():
            child = self.books[int(number) - 1]
            form[f'start_{child.id}_hours'], form[f'start_{child.id}_mins'] = hours, mins
        self.client.post(f'/books/{self.bundle.id}/bundle-start-times', data=form)
        db.session.expire_all()

    def starts(self):
        return [db.session.get(Book, b.id).bundle_start_minute for b in self.books]

    def test_saved(self):
        self.save(length=('78', '39'), **{'1': ('0', '0'), '2': ('19', '40'), '3': ('', '')})
        self.assertEqual(self.starts(), [0, 1180, None])
        self.assertEqual(db.session.get(Book, self.bundle.id).audio_minutes, 4719)

    def test_refused(self):
        for starts in ({'1': ('0', '0'), '2': ('0', '0')},            # two the same
                       {'1': ('11', '0')},                            # after the end
                       {'1': ('half', '')}):                          # not a time
            self.save(**starts)
            self.assertEqual(self.starts(), [0, 200, 400], starts)

    def test_needs_a_length(self):
        self.bundle.audio_minutes = None
        db.session.commit()
        self.save(length=('', ''), **{'1': ('0', '0')})
        self.assertEqual(self.starts(), [0, 200, 400])

    def test_shown_on_an_audiobook_bundle_without_a_length(self):
        # Its format says it's an audiobook: the form is where its length goes
        self.bundle.audio_minutes = None
        db.session.commit()
        page = self.client.get(f'/books/{self.bundle.id}').get_data(as_text=True)
        self.assertIn('Start Times&hellip;', page)
        self.assertIn('This audiobook has no length', page)


class MigrationTest(unittest.TestCase):
    def test_adds_start_minutes(self):
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, 'books.db')
        app = make_test_app(database_uri=f'sqlite:///{path}')
        with app.app_context():
            db.create_all()
            db.engine.dispose()
        conn = sqlite3.connect(path)
        conn.executescript("""
            ALTER TABLE book DROP COLUMN bundle_start_minute;
            CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
            DELETE FROM schema_version;
            INSERT INTO schema_version VALUES (21);
        """)
        conn.close()
        with app.app_context():
            run_migrations()
            db.engine.dispose()
        conn = sqlite3.connect(path)
        self.assertIn('bundle_start_minute', [row[1] for row in conn.execute('PRAGMA table_info(book)')])
        conn.close()


if __name__ == '__main__':
    unittest.main()
