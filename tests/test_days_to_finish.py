"""Days to finish a book: the average and the median, on the statistics
page's Reading tab and the dashboard's year tab.

Runs against a throwaway in-memory database (tests/app_for_tests.py).

Run from the repository root:  python -m unittest discover tests
"""
import unittest
from datetime import datetime, timedelta

from models import db, Book, BookFormat, Read
from stats import reading_stats, year_reading_stats

from app_for_tests import make_test_app


class DaysToFinishTest(unittest.TestCase):
    def setUp(self):
        self.app = make_test_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        kindle = BookFormat(name='Kindle')
        db.session.add(kindle)
        db.session.commit()
        # Three quick reads and one put down for years: the average says 253
        # days, the median 5
        for days in (2, 4, 6, 1000):
            finish = datetime(2026, 6, 1)
            book = Book(title=f'{days} days', format_id=kindle.id)
            db.session.add_all([book, Read(book=book, status='Completed',
                                           start_date=finish - timedelta(days=days), finish_date=finish)])
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()

    def test_reading_tab(self):
        stats = reading_stats()
        self.assertEqual((stats['avg_days'], stats['median_days']), (253.0, 5))
        page = self.client.get('/statistics?tab=reading').get_data(as_text=True)
        self.assertIn('<div class="stat-value">5</div>\n    <div class="stat-label">Median Days to Finish</div>', page)

    def test_year_tab(self):
        stats = year_reading_stats(2026)
        self.assertEqual((stats['avg_days'], stats['median_days']), (253.0, 5))

    def test_none_without_dated_reads(self):
        Read.query.delete()
        db.session.commit()
        self.assertIsNone(reading_stats()['median_days'])
        self.assertNotIn('Median Days to Finish', self.client.get('/statistics?tab=reading').get_data(as_text=True))
        self.assertIsNone(year_reading_stats(2026)['median_days'])


if __name__ == '__main__':
    unittest.main()
