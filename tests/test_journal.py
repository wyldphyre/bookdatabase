"""The Journal: reading activity by day, a month at a time.

Runs against a throwaway in-memory database (tests/app_for_tests.py).

Run from the repository root:  python -m unittest discover tests
"""
import unittest
from datetime import datetime, timedelta

from models import db, Book, BookFormat, Read, ReadingProgress
from routes.journal import month_start, journal_choices

from app_for_tests import make_test_app

# A fixed month in the past, so the tests don't depend on today's date
MAY = datetime(2026, 5, 1)


def at(day, hour=0, minute=0, month=5):
    return datetime(2026, month, day, hour, minute)


class JournalTestCase(unittest.TestCase):
    def setUp(self):
        self.app = make_test_app()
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

    def book(self, title, page_count=400, **fields):
        book = Book(title=title, format_id=self.kindle.id, page_count=page_count, **fields)
        db.session.add(book)
        db.session.commit()
        return book

    def read(self, book, start, status='Reading', finish=None):
        read = Read(book=book, status=status, start_date=start, finish_date=finish)
        db.session.add(read)
        db.session.commit()
        return read

    def update(self, when, value, read=None, bundle=None, unit='percent', note=None):
        entry = ReadingProgress(read=read, bundle=bundle, unit=unit, value=value, logged_at=when, note=note)
        db.session.add(entry)
        db.session.commit()
        return entry

    def page(self, month='2026-05'):
        return self.client.get(f'/journal?month={month}').get_data(as_text=True)


class DaysTest(JournalTestCase):
    def test_amounts_since_the_update_before(self):
        read = self.read(self.book('Warrior\'s Grit'), at(1))
        self.update(at(3, 21), 10, read)                   # tracking began partway: no amount
        self.update(at(4, 21, 15), 34, read, note='On the train')
        page = self.page()
        self.assertIn('Monday 4 May', page)
        self.assertIn('10% &rarr; 34%', page)
        self.assertIn('+96 pages', page)
        self.assertIn('On the train', page)
        self.assertEqual(page.count('class="journal-amount'), 1)

    def test_from_the_start_when_the_read_began_that_day(self):
        read = self.read(self.book('Fresh'), at(6))
        self.update(at(6, 20), 5, read)
        self.assertIn('Start &rarr; 5%', self.page())
        self.assertIn('+20 pages', self.page())

    def test_without_a_page_count_in_percent(self):
        read = self.read(self.book('No count', page_count=None), at(1))
        self.update(at(2, 9), 10, read)
        self.update(at(2, 22), 22.5, read)
        page = self.page()
        self.assertIn('+12.5%', page)
        self.assertIn('Saturday 2 May', page)
        self.assertNotIn('pages without', page)            # no page total to qualify

    def test_going_back_is_shown_and_not_taken_off(self):
        read = self.read(self.book('Back'), at(1))
        self.update(at(7, 9), 50, read)
        self.update(at(8, 9), 60, read)
        self.update(at(8, 10), 55, read)
        page = self.page()
        self.assertIn('back 20 pages', page)
        self.assertIn('Friday 8 May\n        <span class="secondary">&middot; 40 pages</span>', page)

    def test_the_update_before_can_be_in_an_earlier_month(self):
        read = self.read(self.book('Long one'), at(20, month=4))
        self.update(at(30, 22, month=4), 40, read)
        self.update(at(1, 22), 45, read)
        self.assertIn('40% &rarr; 45%', self.page())

    def test_reads_started_finished_and_abandoned(self):
        self.read(self.book('Begun'), at(10))
        self.read(self.book('Done'), at(1, month=4), status='Completed', finish=at(11, 18, 30))
        self.read(self.book('Dropped'), at(1, month=4), status='Abandoned', finish=at(12))
        page = self.page()
        self.assertIn('>Started</span>', page)
        self.assertIn('>Finished</span>', page)
        self.assertIn('>Abandoned</span>', page)

    def test_the_label_comes_after_the_title(self):
        self.read(self.book('Begun'), at(10))
        page = self.page()
        self.assertLess(page.index('>Begun</a>'), page.index('>Started</span>'))

    def test_a_start_goes_on_that_days_first_update(self):
        read = self.read(self.book('Fresh'), at(6))
        self.update(at(6, 8), 5, read)
        self.update(at(6, 20), 12, read)
        page = self.page()
        self.assertNotIn('journal-read', page)               # no row of its own
        self.assertEqual(page.count('>Started</span>'), 1)
        self.assertLess(page.index('>Started</span>'), page.index('Start &rarr; 5%'))

    def test_a_finish_goes_on_that_days_last_update(self):
        read = self.read(self.book('Ending'), at(1, month=4), status='Completed', finish=at(14))
        self.update(at(14, 9), 90, read)
        self.update(at(14, 21), 100, read)
        page = self.page()
        self.assertNotIn('journal-read', page)
        row = page[page.index('id="progress-2"'):page.index('id="progress-1"')]
        self.assertIn('>Finished</span>', row)
        self.assertIn('90% &rarr; 100%', row)

    def test_a_read_without_an_update_that_day_has_its_own_row(self):
        read = self.read(self.book('Earlier'), at(3))
        self.update(at(5, 21), 30, read)
        page = self.page()
        self.assertEqual(page.count('class="journal-read"'), 1)

    def test_a_finish_without_a_time_comes_before_the_days_updates(self):
        self.read(self.book('Ending'), at(1, month=4), status='Completed', finish=at(14))
        read = self.read(self.book('Other'), at(1, month=4))
        self.update(at(14, 21), 50, read)
        page = self.page()
        self.assertLess(page.index('>Finished</span>'), page.index('50%'))

    def test_a_read_shows_its_time_if_it_has_one(self):
        self.read(self.book('Timed'), at(1, month=4), status='Completed', finish=at(9, 19, 56))
        self.read(self.book('Untimed'), at(8))
        page = self.page()
        self.assertIn('<span class="progress-entry-when">19:56</span>', page)
        self.assertIn('<span class="progress-entry-when"></span>', page)

    def test_newest_first_within_a_day(self):
        read = self.read(self.book('Order'), at(1))
        self.update(at(2, 9), 10, read)
        self.update(at(2, 21), 20, read)
        page = self.page()
        self.assertLess(page.index('id="progress-2"'), page.index('id="progress-1"'))

    def test_newest_day_first(self):
        read = self.read(self.book('Order'), at(1))
        self.update(at(2, 9), 10, read)
        self.update(at(9, 9), 20, read)
        page = self.page()
        self.assertLess(page.index('Saturday 9 May'), page.index('Saturday 2 May'))

    def test_bundle_updates_say_which_book(self):
        bundle = self.book('Omnibus', page_count=2000, is_book_bundle=True)
        for number, start in enumerate((12, 498), start=1):
            self.book(f'Book {number}', parent_id=bundle.id, bundle_start_page=start, series_number=number)
        self.update(at(5, 9), 20, bundle=bundle)
        self.update(at(5, 22), 37.5, bundle=bundle)
        page = self.page()
        self.assertIn('in Book 2 (17%)', page)                # pages 498-2000, so 253 of 1503
        self.assertIn('+350 pages', page)

    def test_a_bundle_update_shows_the_books_it_finished_and_started(self):
        bundle = self.book('Omnibus', page_count=1000, is_book_bundle=True)
        first = self.book('Book 1', parent_id=bundle.id, bundle_start_page=1, series_number=1)
        second = self.book('Book 2', parent_id=bundle.id, bundle_start_page=501, series_number=2)
        read = self.read(first, at(1))
        self.update(at(4, 21), 400, bundle=bundle, unit='page')
        self.update(at(5, 21), 560, bundle=bundle, unit='page')
        read.status, read.finish_date = 'Completed', at(5, 21)
        self.read(second, at(5))
        page = self.page()
        self.assertNotIn('journal-read', page[page.index('Tuesday 5 May'):page.index('Monday 4 May')])
        row = page[page.index('id="progress-2"'):page.index('id="progress-1"')]
        self.assertIn('>Finished</span> <a href="/books/%d">Book 1</a>' % first.id, row)
        self.assertIn('>Started</span> <a href="/books/%d">Book 2</a>' % second.id, row)

    def test_book_in_a_bundle_says_so(self):
        bundle = self.book('Omnibus', is_book_bundle=True)
        child = self.book('Book 1', parent_id=bundle.id)
        self.read(child, at(3))
        self.assertIn('in Omnibus', self.page())

    def test_empty_month(self):
        self.assertIn('Nothing was logged, started or finished in May 2026', self.page())


class MonthsTest(JournalTestCase):
    def test_month_names(self):
        self.assertEqual(month_start('2026-05'), MAY)
        today = datetime.now()
        for text in ('2026-13', 'May', None, '0001-01'):
            self.assertEqual(month_start(text), datetime(today.year, today.month, 1), text)

    def test_links_skip_empty_months(self):
        read = self.read(self.book('Gaps'), at(1, month=1))
        self.update(at(3, 9, month=3), 10, read)
        page = self.page('2026-03')
        self.assertIn('href="/journal?month=2026-01">&larr; Jan 2026', page)   # February had nothing
        this_month = datetime.now().strftime('%Y-%m')
        self.assertIn(f'href="/journal?month={this_month}"', page)

    def test_this_month_by_default(self):
        page = self.client.get('/journal').get_data(as_text=True)
        self.assertIn(datetime.now().strftime('%B %Y'), page)
        self.assertIn('class="sidebar-link active" title="Journal"', page)


class ChangingTest(JournalTestCase):
    def setUp(self):
        super().setUp()
        self.read_ = self.read(self.book('Fix me'), at(1))
        self.entry = self.update(at(4, 21), 30, self.read_)

    def test_edit_and_delete_come_back(self):
        page = self.page()
        self.assertIn('<input type="hidden" name="journal" value="2026-05">', page)
        self.assertIn(f'hx-delete="/progress/{self.entry.id}/delete?journal=2026-05"', page)
        response = self.client.post(f'/progress/{self.entry.id}',
                                    data={'value': '35', 'unit': 'percent', 'journal': '2026-05'})
        self.assertEqual(response.headers['Location'], '/journal?month=2026-05')
        self.assertEqual(db.session.get(ReadingProgress, self.entry.id).value, 35)
        response = self.client.delete(f'/progress/{self.entry.id}/delete?journal=2026-05',
                                      headers={'HX-Request': 'true'})
        self.assertEqual(response.headers['HX-Redirect'], '/journal?month=2026-05')

    def test_a_bad_month_goes_back_to_the_book(self):
        response = self.client.post(f'/progress/{self.entry.id}',
                                    data={'value': '35', 'unit': 'percent', 'journal': '/evil'})
        self.assertEqual(response.headers['Location'], f'/books/{self.read_.book_id}')

    def test_add_a_missed_update(self):
        when = at(5, 20, 30).strftime('%Y-%m-%dT%H:%M')
        response = self.client.post('/journal/progress', data={
            'book_id': self.read_.book_id, 'value': '42', 'unit': 'percent', 'logged_at': when,
            'journal': '2026-05'})
        self.assertEqual(response.headers['Location'], '/journal?month=2026-05')
        entry = ReadingProgress.query.filter_by(value=42).one()
        self.assertEqual((entry.read_id, entry.logged_at), (self.read_.id, at(5, 20, 30)))


class ChoicesTest(JournalTestCase):
    def test_books_being_read_or_their_bundles(self):
        bundle = self.book('Omnibus', is_book_bundle=True)
        one = self.book('Book 1', parent_id=bundle.id)
        two = self.book('Book 2', parent_id=bundle.id)
        alone = self.book('Standalone')
        self.read(one, at(1))
        self.read(two, at(2))
        self.read(alone, at(3))
        self.read(self.book('Finished'), at(1), status='Completed', finish=at(2))
        self.assertEqual([b.title for b in journal_choices()], ['Standalone', 'Omnibus'])
        self.assertIn('<option value="%d">Omnibus</option>' % bundle.id, self.page())


if __name__ == '__main__':
    unittest.main()
