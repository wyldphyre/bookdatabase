"""Fixes from a review of the reading-progress work (v1.25-v1.29): edge
cases that crashed a page, refused a valid read, miscounted days, saved
impossible dates or lost the way back.

Runs against a throwaway in-memory database (tests/app_for_tests.py).

Run from the repository root:  python -m unittest discover tests
"""
import unittest
from datetime import datetime, timedelta

from models import db, Book, BookFormat, Read, ReadingProgress
import bundle_progress
from stats import reading_stats
from utils import clean_external_url, days_between, finishes_before, parse_duration, parse_id_list

from app_for_tests import make_test_app

NOW = datetime.now().replace(second=0, microsecond=0)
TODAY = NOW.replace(hour=0, minute=0)


class ReviewTestCase(unittest.TestCase):
    def setUp(self):
        self.app = make_test_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.kindle, self.audio = BookFormat(name='Kindle'), BookFormat(name='Audiobook')
        db.session.add_all([self.kindle, self.audio])
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()

    def book(self, title='A Book', **fields):
        book = Book(title=title, format_id=fields.pop('format_id', self.kindle.id), owned=True, **fields)
        db.session.add(book)
        db.session.commit()
        return book

    def bundle(self):
        """A 1000-page omnibus whose books start on pages 1 and 600."""
        bundle = self.book('Omnibus', page_count=1000, is_book_bundle=True)
        first = self.book('Book 1', parent_id=bundle.id, bundle_start_page=1, series_number=1)
        second = self.book('Book 2', parent_id=bundle.id, bundle_start_page=600, series_number=2)
        return bundle, first, second

    def edit(self, book, **fields):
        form = {'title': book.title, 'format_id': str(book.format_id), **fields}
        return self.client.post(f'/books/{book.id}/edit', data=form)


class BundleTotalTest(ReviewTestCase):
    def test_page_count_cant_end_before_the_last_book_starts(self):
        bundle, _, second = self.bundle()
        db.session.add(Read(book=second, status='Reading', start_date=TODAY))
        db.session.add(ReadingProgress(bundle=bundle, unit='percent', value=70, logged_at=NOW))
        db.session.commit()
        page = self.edit(bundle, page_count='599').get_data(as_text=True)
        self.assertIn('A book in this bundle starts on page 600, after the last page', page)
        db.session.expire_all()
        self.assertEqual(db.session.get(Book, bundle.id).page_count, 1000)
        self.assertEqual(self.client.get('/').status_code, 200)

    def test_length_cant_end_before_the_last_book_starts(self):
        bundle = self.book('Audio Omnibus', format_id=self.audio.id, audio_minutes=600, is_book_bundle=True)
        self.book('Part 1', parent_id=bundle.id, bundle_start_minute=0)
        self.book('Part 2', parent_id=bundle.id, bundle_start_minute=300)
        page = self.edit(bundle, audio_hours='5', audio_mins='0').get_data(as_text=True)
        self.assertIn('A book in this bundle starts at 5h, after the end', page)
        db.session.expire_all()
        self.assertEqual(db.session.get(Book, bundle.id).audio_minutes, 600)

    def test_a_book_starting_past_the_end_is_left_out(self):
        # As it might be in data saved before the check
        bundle, first, second = self.bundle()
        bundle.page_count = 599
        db.session.add(Read(book=second, status='Reading', start_date=TODAY))
        db.session.add(ReadingProgress(bundle=bundle, unit='percent', value=70, logged_at=NOW))
        db.session.commit()
        self.assertEqual([(r.child.title, r.first, r.last) for r in bundle.bundle_ranges], [('Book 1', 1, 599)])
        self.assertIsNone(second.progress_in_bundle)
        self.assertEqual(self.client.get('/').status_code, 200)
        self.assertEqual(self.client.get(f'/books/{bundle.id}').status_code, 200)


class SameDayFinishTest(ReviewTestCase):
    def test_finish_without_a_time_on_the_day_it_started(self):
        book = self.book()
        self.client.post(f'/books/{book.id}/reads', data={
            'status': 'Completed', 'start_date': '2026-12-01', 'start_date_time': '20:30',
            'finish_date': '2026-12-01', 'finish_date_time': ''})
        read = Read.query.one()
        self.assertEqual((read.start_date, read.finish_date), (datetime(2026, 12, 1, 20, 30), datetime(2026, 12, 1)))

    def test_editing_one_the_same(self):
        book = self.book()
        read = Read(book=book, status='Reading', start_date=datetime(2026, 12, 1, 20, 30))
        db.session.add(read)
        db.session.commit()
        self.client.post(f'/reads/{read.id}', data={
            'status': 'Completed', 'start_date': '2026-12-01', 'start_date_time': '20:30',
            'finish_date': '2026-12-01', 'finish_date_time': ''})
        db.session.expire_all()
        self.assertEqual(db.session.get(Read, read.id).status, 'Completed')

    def test_still_refused_on_an_earlier_day_or_time(self):
        self.assertTrue(finishes_before(datetime(2026, 12, 2), datetime(2026, 12, 1)))
        self.assertTrue(finishes_before(datetime(2026, 12, 1, 20, 30), datetime(2026, 12, 1, 9, 0)))
        self.assertFalse(finishes_before(datetime(2026, 12, 1, 20, 30), datetime(2026, 12, 1)))
        self.assertFalse(finishes_before(datetime(2026, 12, 1), datetime(2026, 12, 1, 9, 0)))
        self.assertFalse(finishes_before(None, datetime(2026, 12, 1)))


class StartReadingTimeTest(ReviewTestCase):
    def test_the_button_starts_it_now(self):
        book = self.book()
        page = self.client.get(f'/books/{book.id}').get_data(as_text=True)
        self.assertIn('<input type="hidden" name="start_now" value="1">', page)
        before = datetime.now().replace(second=0, microsecond=0)
        self.client.post(f'/books/{book.id}/reads', data={'status': 'Reading', 'start_now': '1'})
        start = Read.query.one().start_date
        self.assertTrue(before <= start <= datetime.now())
        self.assertEqual((start.second, start.microsecond), (0, 0))

    def test_starting_the_next_book_in_a_bundle(self):
        bundle, first, second = self.bundle()
        db.session.add(Read(book=first, status='Reading', start_date=TODAY - timedelta(days=3)))
        db.session.commit()
        when = (NOW - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')
        self.client.post(f'/books/{bundle.id}/progress', data={
            'unit': 'percent', 'value': '65', 'logged_at': when, 'confirmed': '1',
            f'complete-{first.id}': '1', f'start-{second.id}': '1'})
        self.assertEqual(second.active_read.start_date, datetime.strptime(when, '%Y-%m-%dT%H:%M'))


class DaysToFinishTest(ReviewTestCase):
    def test_calendar_days_whatever_the_times(self):
        self.assertEqual(days_between(datetime(2026, 12, 1, 20, 30), datetime(2026, 12, 3)), 2)
        self.assertEqual(days_between(datetime(2026, 12, 1, 23, 0), datetime(2026, 12, 2, 7, 0)), 1)
        book = self.book()
        db.session.add(Read(book=book, status='Completed', start_date=datetime(2026, 12, 1, 20, 30),
                            finish_date=datetime(2026, 12, 3)))
        db.session.commit()
        stats = reading_stats()
        self.assertEqual((stats['avg_days'], stats['median_days']), (2.0, 2))


class BackdatedBundleUpdateTest(ReviewTestCase):
    def test_no_finish_before_the_read_started(self):
        bundle, first, _ = self.bundle()
        db.session.add(Read(book=first, status='Reading', start_date=TODAY))
        db.session.commit()
        earlier = NOW - timedelta(days=5)
        keys = {q.key for q in bundle_progress.questions(bundle, 650, 'percent', earlier)}
        self.assertNotIn(f'complete-{first.id}', keys)
        keys = {q.key for q in bundle_progress.questions(bundle, 650, 'percent', NOW)}
        self.assertIn(f'complete-{first.id}', keys)


class LengthRemovedTest(ReviewTestCase):
    def test_time_left_then_no_length(self):
        book = self.book('Heaven', format_id=self.audio.id, audio_minutes=600, page_count=300)
        read = Read(book=book, status='Reading', start_date=TODAY)
        db.session.add(read)
        db.session.add(ReadingProgress(read=read, unit='left', value=300, logged_at=NOW))
        db.session.commit()
        book.audio_minutes = None
        db.session.commit()
        self.assertEqual(read.progress_unit, 'percent')
        self.assertEqual(self.client.get('/').status_code, 200)
        self.assertEqual(self.client.get(f'/books/{book.id}').status_code, 200)

    def test_a_bundle_that_loses_its_length(self):
        bundle = self.book('Audio Omnibus', format_id=self.audio.id, audio_minutes=600, is_book_bundle=True)
        part = self.book('Part 1', parent_id=bundle.id, bundle_start_minute=0)
        db.session.add(Read(book=part, status='Reading', start_date=TODAY))
        db.session.add(ReadingProgress(bundle=bundle, unit='left', value=500, logged_at=NOW))
        db.session.commit()
        bundle.audio_minutes = None
        db.session.commit()
        self.assertEqual(bundle.bundle_progress_unit, 'percent')
        self.assertEqual(self.client.get('/').status_code, 200)
        self.assertEqual(self.client.get(f'/books/{bundle.id}').status_code, 200)

    def test_pages_then_a_length(self):
        book = self.book('Heaven', format_id=self.audio.id, page_count=300)
        read = Read(book=book, status='Reading', start_date=TODAY)
        db.session.add(read)
        db.session.add(ReadingProgress(read=read, unit='page', value=100, logged_at=NOW))
        db.session.commit()
        book.audio_minutes = 600
        self.assertEqual(read.progress_unit, 'time')


class BackToTheBookTest(ReviewTestCase):
    def test_logging_from_a_book_in_a_bundle_goes_back_to_it(self):
        bundle, first, _ = self.bundle()
        read = Read(book=first, status='Reading', start_date=TODAY - timedelta(days=2))
        db.session.add(read)
        db.session.commit()
        page = self.client.get(f'/books/{first.id}').get_data(as_text=True)
        self.assertIn(f'name="back_book" value="{first.id}"', page)
        response = self.client.post(f'/books/{bundle.id}/progress',
                                    data={'unit': 'percent', 'value': '20', 'read_id': read.id, 'back_book': first.id})
        self.assertEqual(response.headers['Location'], f'/books/{first.id}')

    def test_only_to_one_of_the_bundles_books(self):
        bundle, first, _ = self.bundle()
        db.session.add(Read(book=first, status='Reading', start_date=TODAY - timedelta(days=2)))
        db.session.commit()
        stranger = self.book('Elsewhere')
        response = self.client.post(f'/books/{bundle.id}/progress',
                                    data={'unit': 'percent', 'value': '20', 'back_book': stranger.id})
        self.assertEqual(response.headers['Location'], f'/books/{bundle.id}')


class SmallFixesTest(ReviewTestCase):
    def test_audible_links_lose_their_tracking(self):
        self.assertEqual(clean_external_url('https://www.audible.com.au/pd/Title-Audiobook/B0D9WJVDZC'
                                            '?qid=1&sr=1-1&ref_pageloadid=x&plink=y#reviews'),
                         'https://www.audible.com.au/pd/Title-Audiobook/B0D9WJVDZC')

    def test_digits_int_cant_read(self):
        self.assertIsNone(parse_duration('²', ''))
        self.assertEqual(parse_duration('1', '5'), 65)
        self.assertEqual(parse_id_list('²,3'), [3])
        book = self.book('Heaven', format_id=self.audio.id, audio_minutes=600)
        db.session.add(Read(book=book, status='Reading', start_date=TODAY))
        db.session.commit()
        response = self.client.post(f'/books/{book.id}/progress', data={'unit': 'time', 'hours': '²', 'minutes': ''})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_journal_far_future_month(self):
        self.assertEqual(self.client.get('/journal?month=9999-12').status_code, 200)


if __name__ == '__main__':
    unittest.main()
