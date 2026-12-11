"""Pages read and time listened per day and month, from the progress log,
on the statistics page's Reading tab (stats.logged_reading, reading_log.py).

Runs against a throwaway in-memory database (tests/app_for_tests.py).

Run from the repository root:  python -m unittest discover tests
"""
import unittest
from datetime import date, datetime, timedelta

from models import db, Book, BookFormat, Read, ReadingProgress
from reading_log import totals_by_day
from stats import logged_reading, reading_stats

from app_for_tests import make_test_app

NOW = datetime(2026, 12, 11, 20, 0)


def at(month, day, hour=21):
    return datetime(2026, month, day, hour)


class LoggedTestCase(unittest.TestCase):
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

    def read(self, start, page_count=400, **fields):
        book = Book(title='A Book', format_id=fields.pop('format_id', self.kindle.id), page_count=page_count, **fields)
        read = Read(book=book, status='Reading', start_date=start)
        db.session.add_all([book, read])
        db.session.commit()
        return read

    def log(self, read, when, value, unit='page'):
        db.session.add(ReadingProgress(read=read, unit=unit, value=value, logged_at=when))
        db.session.commit()


class TotalsByDayTest(LoggedTestCase):
    def test_every_day_with_what_was_read(self):
        read = self.read(at(12, 1, 0))
        self.log(read, at(12, 1), 40)                 # the read started that day: from page 0
        self.log(read, at(12, 3), 100)
        self.log(read, at(12, 3, 23), 130)
        days = totals_by_day(datetime(2026, 12, 1), datetime(2026, 12, 5))
        self.assertEqual(list(days), [date(2026, 12, d) for d in (1, 2, 3, 4)])
        self.assertEqual([t['pages'] for t in days.values()], [40, 0, 90, 0])
        self.assertEqual(days[date(2026, 12, 3)]['updates'], 2)

    def test_going_back_takes_nothing_off(self):
        read = self.read(at(12, 1, 0))
        self.log(read, at(12, 1), 100)
        self.log(read, at(12, 2), 90)
        self.assertEqual(totals_by_day(datetime(2026, 12, 2), datetime(2026, 12, 3))[date(2026, 12, 2)]['pages'], 0)

    def test_the_first_update_of_an_older_read_counts_nothing(self):
        read = self.read(at(11, 1, 0))
        self.log(read, at(12, 1), 200)
        self.assertEqual(totals_by_day(datetime(2026, 12, 1), datetime(2026, 12, 2))[date(2026, 12, 1)],
                         {'pages': 0, 'minutes': 0, 'unmeasured': 0, 'updates': 1})

    def test_audiobooks_in_minutes_and_unmeasured_percent(self):
        audio = self.read(at(12, 1, 0), page_count=None, format_id=self.audio.id, audio_minutes=600)
        self.log(audio, at(12, 1), 90, unit='time')
        nopages = self.read(at(12, 1, 0), page_count=None)
        self.log(nopages, at(12, 1), 10, unit='percent')
        day = totals_by_day(datetime(2026, 12, 1), datetime(2026, 12, 2))[date(2026, 12, 1)]
        self.assertEqual((day['pages'], day['minutes'], day['unmeasured']), (0, 90, 1))


class LoggedReadingTest(LoggedTestCase):
    def test_nothing_before_anything_is_logged(self):
        self.assertIsNone(logged_reading(NOW))
        self.assertNotIn('From the Progress Log', self.client.get('/statistics?tab=reading').get_data(as_text=True))

    def test_the_last_30_days(self):
        read = self.read(at(10, 20, 0))
        self.log(read, at(10, 20), 50)                # 52 days ago: in a month, not the last 30 days
        self.log(read, at(11, 11), 80)                # 30 days ago: just outside
        self.log(read, at(11, 12), 110)               # the first of the 30
        self.log(read, at(12, 10), 150)
        self.log(read, at(12, 11, 7), 150)            # no further: a reading day, but no pages
        logged = logged_reading(NOW)
        self.assertEqual(len(logged['days']['labels']), 30)
        self.assertEqual(logged['days']['labels'][0], '12 Nov')
        self.assertEqual(logged['days']['labels'][-1], '11 Dec')
        self.assertEqual(logged['pages'], 70)
        self.assertEqual(logged['reading_days'], 3)
        self.assertEqual(logged['pages_per_day'], 35)

    def test_months_from_the_first_logged(self):
        read = self.read(at(10, 20, 0))
        self.log(read, at(10, 20), 50)
        self.log(read, at(11, 11), 80)
        self.log(read, at(12, 10), 150)
        months = logged_reading(NOW)['months']
        self.assertEqual(months['labels'], ['2026-10', '2026-11', '2026-12'])
        self.assertEqual(months['pages'], [50, 30, 70])

    def test_no_more_than_twelve_months(self):
        read = self.read(datetime(2024, 3, 1))
        self.log(read, datetime(2024, 3, 1, 21), 50)
        months = logged_reading(NOW)['months']['labels']
        self.assertEqual((months[0], months[-1], len(months)), ('2026-01', '2026-12', 12))
        months = logged_reading(datetime(2026, 5, 3))['months']['labels']
        self.assertEqual((months[0], months[-1], len(months)), ('2025-06', '2026-05', 12))

    def test_time_listened(self):
        audio = self.read(at(12, 10, 0), page_count=None, format_id=self.audio.id, audio_minutes=600)
        self.log(audio, at(12, 10), 95, unit='time')
        logged = logged_reading(NOW)
        self.assertTrue(logged['listening'])
        self.assertEqual(logged['minutes'], 95)
        self.assertIsNone(logged['pages_per_day'])
        self.assertEqual(logged['days']['hours'][-2], 1.6)
        self.assertEqual(logged['days']['listened'][-2], '1h 35m')


class BooksReadByMonthTest(LoggedTestCase):
    def test_twelve_whole_months(self):
        # Not 365 days back, which gave a thirteenth, part-counted month
        for finished in (datetime(2025, 12, 5), datetime(2025, 12, 20), datetime(2026, 1, 5), datetime(2026, 12, 2)):
            book = Book(title='Done', format_id=self.kindle.id)
            db.session.add_all([book, Read(book=book, status='Completed', start_date=finished, finish_date=finished)])
        db.session.commit()
        monthly = reading_stats(NOW)['monthly_data']
        self.assertEqual(list(monthly)[0], '2026-01')
        self.assertEqual(list(monthly)[-1], '2026-12')
        self.assertEqual(len(monthly), 12)
        self.assertEqual((monthly['2026-01'], monthly['2026-12'], sum(monthly.values())), (1, 1, 2))


class PageTest(LoggedTestCase):
    def test_on_the_reading_tab(self):
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        read = self.read(today)
        self.log(read, today + timedelta(minutes=1), 1234)
        page = self.client.get('/statistics?tab=reading').get_data(as_text=True)
        self.assertIn('From the Progress Log', page)
        self.assertIn('<div class="stat-value">1,234</div>', page)
        self.assertIn('id="pagesPerDayChart"', page)
        self.assertNotIn('id="listenedPerDayChart"', page)       # no listening, no listening charts
        self.assertIn('<article class="chart-container chart-container--wide">\n            <h3>Pages Read per Month', page)

    def test_listening_charts_when_theres_listening(self):
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        audio = self.read(today, page_count=None, format_id=self.audio.id, audio_minutes=600)
        self.log(audio, today + timedelta(minutes=1), 60, unit='time')
        page = self.client.get('/statistics?tab=reading').get_data(as_text=True)
        self.assertIn('id="listenedPerDayChart"', page)
        self.assertIn('id="listenedPerMonthChart"', page)
        self.assertIn('Listened, Last 30 Days', page)

    def test_unmeasured_updates_are_mentioned(self):
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        read = self.read(today, page_count=None)
        self.log(read, today + timedelta(minutes=1), 20, unit='percent')
        page = self.client.get('/statistics?tab=reading').get_data(as_text=True)
        self.assertIn("1 update in the last 30 days was in books without a page count, and isn&#39;t counted.", page)


if __name__ == '__main__':
    unittest.main()
