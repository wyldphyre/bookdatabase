"""Books not out yet: saving a release date, the release notifications, and
how pre-orders count in the reading statistics.

Runs against a throwaway in-memory database (tests/app_for_tests.py), so it
never touches instance/books.db or starts the background schedulers.

Run from the repository root:  python -m unittest discover tests
"""
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from database import run_migrations
from models import db, Book, BookFormat, Read
import release_reminders
from routes.books import dashboard_releases, OUT_NOW_DAYS
from stats import owned_purchases_with_reads

from app_for_tests import make_test_app

TODAY = date.today()


class ReleaseDateTestCase(unittest.TestCase):
    def setUp(self):
        self.app = make_test_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.kindle = BookFormat(name='Kindle')
        db.session.add(self.kindle)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()

    def add_book(self, title, release_date=None, owned=True, **fields):
        book = Book(title=title, format_id=self.kindle.id, owned=owned, release_date=release_date, **fields)
        db.session.add(book)
        db.session.commit()
        return book


class SavingReleaseDateTest(ReleaseDateTestCase):
    def post_book(self, url, release_date, **fields):
        form = {'title': 'Tales from the Territory', 'format_id': str(self.kindle.id),
                'release_date': release_date, **fields}
        return self.app.test_client().post(url, data=form)

    def test_new_book_with_a_date_to_come(self):
        due = TODAY + timedelta(days=10)
        self.post_book('/books/new', due.isoformat(), owned='on')
        book = Book.query.one()
        self.assertEqual(book.release_date, due)
        self.assertTrue(book.is_preorder)
        self.assertEqual(book.days_until_release, 10)

    def test_a_new_date_must_be_after_today(self):
        for day in (TODAY, TODAY - timedelta(days=3)):
            self.post_book('/books/new', day.isoformat())
            self.assertEqual(Book.query.count(), 0, day)

    def test_nonsense_date_is_refused(self):
        self.post_book('/books/new', '2026-02-31')
        self.assertEqual(Book.query.count(), 0)

    def test_released_book_keeps_its_past_date_on_edit(self):
        released = TODAY - timedelta(days=20)
        book = self.add_book('Out already', released, release_notified_at=datetime.now())
        self.post_book(f'/books/{book.id}/edit', released.isoformat(), owned='on')
        db.session.refresh(book)
        self.assertEqual(book.title, 'Tales from the Territory')   # the edit was saved
        self.assertEqual(book.release_date, released)
        self.assertIsNotNone(book.release_notified_at)

    def test_changing_the_date_announces_it_again(self):
        book = self.add_book('Delayed', TODAY + timedelta(days=2), release_notified_at=datetime.now())
        later = TODAY + timedelta(days=30)
        self.post_book(f'/books/{book.id}/edit', later.isoformat(), owned='on')
        db.session.refresh(book)
        self.assertEqual(book.release_date, later)
        self.assertIsNone(book.release_notified_at)

    def test_clearing_the_date(self):
        book = self.add_book('No date now', TODAY + timedelta(days=2))
        self.post_book(f'/books/{book.id}/edit', '', owned='on')
        db.session.refresh(book)
        self.assertIsNone(book.release_date)


class ReleaseNotificationTest(ReleaseDateTestCase):
    MORNING = datetime.combine(TODAY, datetime.min.time()).replace(hour=10)

    def setUp(self):
        super().setUp()
        self.waiting = self.add_book('Waiting On', TODAY, owned=False,
                                     kobo_url='https://www.kobo.com/au/en/ebook/waiting-on')
        self.preorder = self.add_book('Pre-ordered', TODAY - timedelta(days=1),
                                      amazon_url='https://www.amazon.com.au/dp/B0GQZ7Y8DM')
        self.add_book('Long ago', TODAY - timedelta(days=10), owned=False)        # missed: not announced late
        self.add_book('Not yet', TODAY + timedelta(days=1))
        self.add_book('Told already', TODAY, release_notified_at=datetime.now())
        self.add_book('No date')

    def notify(self, now=None, sent=True):
        with mock.patch.object(release_reminders, 'send_pushover_notification', return_value=sent) as send:
            count = release_reminders.notify_releases(self.app, now=now or self.MORNING)
        return count, send

    def test_announces_each_release_once(self):
        count, send = self.notify()
        self.assertEqual(count, 2)
        calls = {c.kwargs['title']: c.kwargs for c in send.call_args_list}
        self.assertEqual(calls['Out today: Waiting On']['message'], 'Waiting On is out today, if you want to buy it.')
        self.assertEqual(calls['Out today: Waiting On']['url'], 'https://www.kobo.com/au/en/ebook/waiting-on')
        self.assertEqual(calls['Out now: Pre-ordered']['message'], 'Your pre-order of Pre-ordered is out now.')
        self.assertEqual(calls['Out now: Pre-ordered']['url'], 'https://www.amazon.com.au/dp/B0GQZ7Y8DM')

        count, send = self.notify()
        self.assertEqual(count, 0)
        send.assert_not_called()

    def test_not_before_the_morning(self):
        count, send = self.notify(now=self.MORNING.replace(hour=release_reminders.NOTIFY_FROM_HOUR - 1))
        self.assertEqual(count, 0)
        send.assert_not_called()

    def test_unsent_notification_is_retried(self):
        count, _ = self.notify(sent=False)
        self.assertEqual(count, 0)
        self.assertIsNone(db.session.get(Book, self.waiting.id).release_notified_at)
        count, _ = self.notify()
        self.assertEqual(count, 2)


class PreorderStatisticsTest(ReleaseDateTestCase):
    def test_preorders_count_from_their_release(self):
        bought = datetime.combine(TODAY - timedelta(days=60), datetime.min.time())
        out = TODAY - timedelta(days=5)
        released = self.add_book('Came out', out, date_purchased=bought)
        coming = self.add_book('Still to come', TODAY + timedelta(days=5), date_purchased=bought)
        ordinary = self.add_book('Ordinary', date_purchased=bought)

        books = owned_purchases_with_reads()
        self.assertNotIn(coming.id, books)                 # can't be read yet
        self.assertEqual(books[released.id][0], out)       # available from release day
        self.assertEqual(books[ordinary.id][0], bought)


class DashboardReleasesTest(ReleaseDateTestCase):
    def titles(self):
        return [b.title for b in dashboard_releases()]

    def test_what_is_listed_and_in_what_order(self):
        self.add_book('Coming later', TODAY + timedelta(days=20))
        self.add_book('Coming soon', TODAY + timedelta(days=2), owned=False)
        self.add_book('Pre-order out', TODAY - timedelta(days=3))
        self.add_book('Out today', TODAY)
        self.add_book('Not bought, out', TODAY - timedelta(days=10), owned=False)
        self.add_book('Out too long ago', TODAY - timedelta(days=OUT_NOW_DAYS))
        self.add_book('No date')
        # Just out, newest first, then still to come, soonest first
        self.assertEqual(self.titles(), ['Out today', 'Pre-order out', 'Not bought, out',
                                         'Coming soon', 'Coming later'])

    def test_a_released_pre_order_goes_once_started(self):
        book = self.add_book('Pre-order out', TODAY - timedelta(days=3))
        self.assertEqual(self.titles(), ['Pre-order out'])
        db.session.add(Read(book_id=book.id, status='Reading', start_date=datetime.now()))
        db.session.commit()
        self.assertEqual(self.titles(), [])

    def test_dashboard_offers_to_start_a_released_pre_order(self):
        book = self.add_book('Pre-order out', TODAY - timedelta(days=1))
        page = self.app.test_client().get('/').get_data(as_text=True)
        self.assertIn('<h2>Releases</h2>', page)
        self.assertIn(f'action="/books/{book.id}/reads"', page)
        self.assertIn('(yesterday)', page)

    def test_section_is_hidden_when_empty(self):
        self.add_book('No date')
        page = self.app.test_client().get('/').get_data(as_text=True)
        self.assertNotIn('<h2>Releases</h2>', page)


class DismissingReleasesTest(ReleaseDateTestCase):
    def titles(self):
        return [b.title for b in dashboard_releases()]

    def dismiss(self, book):
        return self.app.test_client().post(f'/books/{book.id}/dismiss-release')

    def test_dismissed_book_leaves_the_list_and_keeps_its_date(self):
        out = TODAY - timedelta(days=3)
        book = self.add_book('Out now', out, owned=False)
        self.add_book('Coming', TODAY + timedelta(days=5))
        response = self.dismiss(book)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/')
        db.session.refresh(book)
        self.assertIsNotNone(book.release_dismissed_at)
        self.assertEqual(book.release_date, out)           # kept, for the book's page and the statistics
        self.assertEqual(self.titles(), ['Coming'])

    def test_every_listed_book_has_a_dismiss_button(self):
        waiting = self.add_book('Waiting', TODAY + timedelta(days=5), owned=False)
        started = self.add_book('Out, not started', TODAY - timedelta(days=1))
        page = self.app.test_client().get('/').get_data(as_text=True)
        for book in (waiting, started):
            self.assertIn(f'action="/books/{book.id}/dismiss-release"', page)

    def test_dismissed_book_is_not_announced(self):
        book = self.add_book('Not wanted after all', TODAY, owned=False)
        self.dismiss(book)
        morning = datetime.combine(TODAY, datetime.min.time()).replace(hour=10)
        with mock.patch.object(release_reminders, 'send_pushover_notification', return_value=True) as send:
            self.assertEqual(release_reminders.notify_releases(self.app, now=morning), 0)
        send.assert_not_called()

    def test_a_new_date_puts_it_back(self):
        book = self.add_book('Delayed', TODAY + timedelta(days=2), release_dismissed_at=datetime.now())
        self.assertEqual(self.titles(), [])
        later = TODAY + timedelta(days=30)
        self.app.test_client().post(f'/books/{book.id}/edit', data={
            'title': book.title, 'format_id': str(self.kindle.id),
            'release_date': later.isoformat(), 'owned': 'on'})
        db.session.refresh(book)
        self.assertIsNone(book.release_dismissed_at)
        self.assertEqual(self.titles(), ['Delayed'])

    def test_saving_without_changing_the_date_keeps_it_dismissed(self):
        due = TODAY + timedelta(days=2)
        book = self.add_book('Dismissed', due, release_dismissed_at=datetime.now())
        self.app.test_client().post(f'/books/{book.id}/edit', data={
            'title': 'Dismissed, renamed', 'format_id': str(self.kindle.id),
            'release_date': due.isoformat(), 'owned': 'on'})
        db.session.refresh(book)
        self.assertEqual(book.title, 'Dismissed, renamed')
        self.assertIsNotNone(book.release_dismissed_at)

    def test_unknown_book(self):
        self.assertEqual(self.app.test_client().post('/books/999/dismiss-release').status_code, 404)


class DismissedMigrationTest(unittest.TestCase):
    def test_adds_the_dismissed_column(self):
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, 'books.db')
        app = make_test_app(database_uri=f'sqlite:///{path}')
        with app.app_context():
            db.create_all()
            db.engine.dispose()
        conn = sqlite3.connect(path)
        conn.executescript("""
            ALTER TABLE book DROP COLUMN release_dismissed_at;
            CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
            DELETE FROM schema_version;
            INSERT INTO schema_version VALUES (22);
        """)
        conn.close()
        with app.app_context():
            run_migrations()
            db.engine.dispose()
        conn = sqlite3.connect(path)
        self.assertIn('release_dismissed_at', [row[1] for row in conn.execute('PRAGMA table_info(book)')])
        conn.close()


if __name__ == '__main__':
    unittest.main()
