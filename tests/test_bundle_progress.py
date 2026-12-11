"""Progress through a bundle: where each book sits in it, working out each
book's progress from the bundle's, the questions an update asks about the
books' reads, and the start pages form.

Runs against a throwaway database (tests/app_for_tests.py).

Run from the repository root:  python -m unittest discover tests
"""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta

from models import db, Book, BookFormat, Read, ReadingProgress
from database import run_migrations, CURRENT_SCHEMA_VERSION
import bundle_progress

from app_for_tests import make_test_app

NOW = datetime.now().replace(second=0, microsecond=0)


class BundleTestCase(unittest.TestCase):
    """A 2000-page omnibus of four books, starting on pages 12, 498, 1000 and
    1500, so book 1 is pages 12-497 and book 4 is 1500-2000. One percent of
    the bundle is 20 pages."""

    def setUp(self):
        self.app = make_test_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        kindle = BookFormat(name='Kindle')
        db.session.add(kindle)
        db.session.commit()
        self.bundle = Book(title='Omnibus', format_id=kindle.id, page_count=2000, is_book_bundle=True)
        db.session.add(self.bundle)
        db.session.commit()
        self.books = []
        for number, start in enumerate((12, 498, 1000, 1500), start=1):
            book = Book(title=f'Book {number}', format_id=kindle.id, page_count=400, series_number=number,
                        parent_id=self.bundle.id, bundle_start_page=start)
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

    def entry(self, value, unit='percent', when=None):
        entry = ReadingProgress(bundle=self.bundle, unit=unit, value=value, logged_at=when or NOW - timedelta(days=1))
        db.session.add(entry)
        db.session.commit()
        return entry

    def log(self, value, unit='percent', htmx=False, **form):
        data = {'value': str(value), 'unit': unit, **form}
        headers = {'HX-Request': 'true'} if htmx else {}
        return self.client.post(f'/books/{self.bundle.id}/progress', data=data, headers=headers)

    def asked(self, value, unit='percent', when=None):
        position = value if unit == 'page' else value / 100 * 2000
        return {q.key: q.default for q in bundle_progress.questions(self.bundle, position, unit, when or NOW)}

    def key(self, kind, number):
        return f'{kind}-{self.books[number - 1].id}'

    def reads(self, number):
        return Read.query.filter_by(book_id=self.books[number - 1].id).all()


class PlacesTest(BundleTestCase):
    def test_ranges(self):
        self.assertEqual([(r.child.title, r.first, r.last) for r in self.bundle.bundle_ranges],
                         [('Book 1', 12, 497), ('Book 2', 498, 999), ('Book 3', 1000, 1499), ('Book 4', 1500, 2000)])

    def test_books_progress_comes_from_the_bundles(self):
        self.entry(37.5)                                    # page 750: 253 of book 2's 502 pages
        self.assertAlmostEqual(self.books[1].progress_in_bundle, 253 / 502)
        self.assertEqual(self.books[0].progress_in_bundle, 1)
        self.assertEqual(self.books[2].progress_in_bundle, 0)
        self.assertIs(self.bundle.bundle_range_at(750).child, self.books[1])

    def test_front_matter_is_in_no_book(self):
        self.entry(0.5)                                     # page 10
        self.assertIsNone(self.bundle.bundle_range_at(10))
        self.assertEqual(self.books[0].progress_in_bundle, 0)

    def test_a_book_without_a_start_page_isnt_placed(self):
        self.books[1].bundle_start_page = None
        db.session.commit()
        self.assertEqual([r.child.title for r in self.bundle.bundle_ranges], ['Book 1', 'Book 3', 'Book 4'])
        self.assertEqual(self.bundle.bundle_ranges[0].last, 999)
        self.entry(30)
        self.assertIsNone(self.books[1].progress_in_bundle)

    def test_leaving_the_bundle_clears_the_start_page(self):
        self.books[1].parent_id = None
        db.session.commit()
        self.assertIsNone(self.books[1].bundle_start_page)

    def test_series_order(self):
        self.books[0].series_number = 9
        db.session.commit()
        self.assertEqual([c.title for c in self.bundle.ordered_bundle_children],
                         ['Book 2', 'Book 3', 'Book 4', 'Book 1'])


class QuestionsTest(BundleTestCase):
    def test_nothing_to_ask_within_a_book(self):
        self.start(self.books[0])
        self.assertEqual(self.asked(20), {})

    def test_past_the_end_and_just_into_the_next(self):
        self.start(self.books[0])
        # Page 500, three pages into book 2: within a percent, so perhaps rounding
        self.assertEqual(self.asked(25), {self.key('complete', 1): True, self.key('start', 2): False})

    def test_well_into_the_next(self):
        self.start(self.books[0])
        self.assertEqual(self.asked(27), {self.key('complete', 1): True, self.key('start', 2): True})

    def test_a_page_is_exact(self):
        self.start(self.books[0])
        self.assertEqual(self.asked(498, unit='page'), {self.key('complete', 1): True, self.key('start', 2): True})

    def test_over_a_whole_book(self):
        self.start(self.books[0])
        self.entry(20)
        self.assertEqual(self.asked(55), {self.key('complete', 1): True, self.key('skipped', 2): True,
                                          self.key('start', 3): True})

    def test_nothing_going_back(self):
        self.start(self.books[1])
        self.assertEqual(self.asked(10), {})

    def test_not_about_a_book_finished_since_the_last_update(self):
        # Marked complete with the afterword still to read
        self.entry(23, when=NOW - timedelta(days=1))
        read = self.start(self.books[0], days_ago=10)
        read.status, read.finish_date = 'Completed', NOW - timedelta(hours=3)
        db.session.commit()
        self.assertEqual(self.asked(24), {})
        self.assertEqual(self.asked(27), {self.key('start', 2): True})

    def test_nothing_without_start_pages(self):
        for book in self.books:
            book.bundle_start_page = None
        db.session.commit()
        self.start(self.books[0])
        self.assertEqual(self.asked(60), {})


class LoggingTest(BundleTestCase):
    def test_logged_on_the_bundle(self):
        read = self.start(self.books[0])
        response = self.log(10)
        self.assertEqual(response.status_code, 302)
        [entry] = ReadingProgress.query.all()
        self.assertEqual((entry.bundle_id, entry.read_id, entry.value), (self.bundle.id, None, 10))
        self.assertEqual(Read.query.filter_by(book_id=self.bundle.id).count(), 0)
        self.assertEqual(read.status, 'Reading')

    def test_asks_before_saving(self):
        self.start(self.books[0])
        page = self.log(27).get_data(as_text=True)
        self.assertIn("You've finished <strong>Book 1</strong>", page)
        self.assertIn(f'name="{self.key("start", 2)}" value="1" checked', page)
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_finished_but_not_started(self):
        self.start(self.books[0])
        when = (NOW - timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M')
        self.log(25, confirmed='1', logged_at=when, **{self.key('complete', 1): '1'})
        [read] = self.reads(1)
        self.assertEqual((read.status, read.finish_date), ('Completed', NOW - timedelta(hours=2)))
        self.assertEqual(self.reads(2), [])
        self.assertEqual(ReadingProgress.query.count(), 1)

    def test_finished_one_skipped_one_started_one(self):
        self.start(self.books[0])
        self.entry(20, when=NOW - timedelta(days=3))
        self.log(55, confirmed='1', **{self.key('complete', 1): '1', self.key('skipped', 2): '1',
                                       self.key('start', 3): '1'})
        self.assertEqual(self.reads(1)[0].status, 'Completed')
        [skipped] = self.reads(2)
        self.assertEqual(skipped.status, 'Completed')
        self.assertEqual(skipped.start_date.date(), (NOW - timedelta(days=3)).date())
        [started] = self.reads(3)
        self.assertEqual((started.status, started.start_date.date()), ('Reading', NOW.date()))

    def test_an_unticked_box_changes_nothing(self):
        self.start(self.books[0])
        self.log(27, confirmed='1')
        self.assertEqual(self.reads(1)[0].status, 'Reading')
        self.assertEqual(self.reads(2), [])
        self.assertEqual(ReadingProgress.query.count(), 1)

    def test_bundle_page(self):
        self.entry(37.5)
        page = self.client.get(f'/books/{self.bundle.id}').get_data(as_text=True)
        self.assertIn('In <a href="/books/%d">Book 2</a>:' % self.books[1].id, page)
        self.assertIn('pp. 498&ndash;999 &middot; 50%', page)
        self.assertIn(f'name="start_{self.books[0].id}" value="12"', page)
        reads_tab = self.client.get(f'/books/{self.bundle.id}?tab=reads').get_data(as_text=True)
        self.assertIn('Progress through the bundle', reads_tab)
        self.assertIn('in Book 2 (50%)', reads_tab)


class BookInBundleTest(BundleTestCase):
    def test_its_page_logs_on_the_bundle(self):
        read = self.start(self.books[1])
        page = self.client.get(f'/books/{self.books[1].id}?tab=reads').get_data(as_text=True)
        self.assertIn(f'action="/books/{self.bundle.id}/progress"', page)          # the header's box
        self.assertIn(f'href="/books/{self.bundle.id}?tab=reads" role="button"', page)
        self.assertNotIn('id="add-progress-form"', page)
        self.assertIn(f'name="read_id" value="{read.id}"', page)


class DashboardTest(BundleTestCase):
    def test_card_shows_the_book_and_the_bundle(self):
        read = self.start(self.books[1])
        self.entry(37.5)
        page = self.client.get('/').get_data(as_text=True)
        self.assertIn('50% <span class="secondary">&middot; &asymp; p. 202 of 400</span>', page)
        self.assertIn('Bundle: 37.5%', page)
        self.assertIn(f'hx-post="/books/{self.bundle.id}/progress"', page)
        self.assertIn(f'name="read_id" value="{read.id}"', page)

    def test_quick_update_in_place(self):
        read = self.start(self.books[1])
        response = self.log(40, htmx=True, source='dashboard', read_id=read.id)
        html = response.get_data(as_text=True)
        self.assertIn(f'id="read-progress-{read.id}"', html)
        self.assertIn('Bundle: 40%', html)

    def test_questions_in_the_card_then_a_reload(self):
        read = self.start(self.books[0])
        html = self.log(27, htmx=True, source='dashboard', read_id=read.id).get_data(as_text=True)
        self.assertTrue(html.lstrip().startswith(f'<div class="read-progress" id="read-progress-{read.id}">'))
        self.assertIn("You've finished <strong>Book 1</strong>", html)
        self.assertIn(f'hx-get="/reads/{read.id}/progress"', html)          # Cancel
        response = self.log(27, htmx=True, source='dashboard', read_id=read.id, confirmed='1',
                            **{self.key('complete', 1): '1', self.key('start', 2): '1'})
        self.assertEqual(response.headers.get('HX-Refresh'), 'true')
        self.assertEqual(self.reads(2)[0].status, 'Reading')


class EditingTest(BundleTestCase):
    def test_edit_asks_nothing(self):
        self.start(self.books[0])
        entry = self.entry(10)
        self.client.post(f'/progress/{entry.id}', data={'value': '60', 'unit': 'percent'})
        self.assertEqual(db.session.get(ReadingProgress, entry.id).value, 60)
        self.assertEqual(self.reads(1)[0].status, 'Reading')
        self.assertEqual(self.reads(3), [])

    def test_delete(self):
        entry = self.entry(10)
        self.client.post(f'/progress/{entry.id}/delete')
        self.assertEqual(ReadingProgress.query.count(), 0)

    def test_deleting_the_bundle_deletes_its_log(self):
        self.entry(10)
        self.client.delete(f'/books/{self.bundle.id}/delete')
        self.assertEqual(ReadingProgress.query.count(), 0)


class StartPagesTest(BundleTestCase):
    def save(self, page_count='2000', **starts):
        form = {'page_count': page_count}
        form.update({f'start_{self.books[int(n) - 1].id}': str(page) for n, page in starts.items()})
        return self.client.post(f'/books/{self.bundle.id}/bundle-start-pages', data=form)

    def starts(self):
        return [db.session.get(Book, b.id).bundle_start_page for b in self.books]

    def test_saved(self):
        self.save(page_count='1960', **{'1': 12, '2': 623, '3': 1226})
        self.assertEqual(self.starts(), [12, 623, 1226, None])
        self.assertEqual(db.session.get(Book, self.bundle.id).page_count, 1960)

    def test_refused(self):
        for starts in ({'1': 12, '2': 12}, {'1': 2001}, {'1': 'twelve'}, {'1': 0}):
            self.save(**starts)
            self.assertEqual(self.starts(), [12, 498, 1000, 1500], starts)

    def test_needs_a_page_count(self):
        self.bundle.page_count = None
        db.session.commit()
        self.save(page_count='', **{'1': 12})
        self.assertEqual(self.starts(), [12, 498, 1000, 1500])


class MigrationTest(unittest.TestCase):
    def test_a_v1_25_progress_table_is_rebuilt(self):
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, 'books.db')
        app = make_test_app(database_uri=f'sqlite:///{path}')
        with app.app_context():
            db.create_all()
            db.engine.dispose()
        conn = sqlite3.connect(path)
        conn.executescript(f"""
            DROP TABLE reading_progress;
            CREATE TABLE reading_progress (id INTEGER NOT NULL PRIMARY KEY,
                read_id INTEGER NOT NULL REFERENCES read(id), logged_at DATETIME NOT NULL,
                unit VARCHAR(10) NOT NULL, value FLOAT NOT NULL, note VARCHAR(500));
            INSERT INTO reading_progress VALUES (1, 7, '2026-12-01 20:00:00', 'percent', 42.0, 'kept');
            ALTER TABLE book DROP COLUMN bundle_start_page;
            CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
            DELETE FROM schema_version;
            INSERT INTO schema_version VALUES (18);
        """)
        conn.close()
        with app.app_context():
            run_migrations()
            db.engine.dispose()
        conn = sqlite3.connect(path)
        columns = {row[1]: row[3] for row in conn.execute('PRAGMA table_info(reading_progress)')}
        self.assertEqual(columns['read_id'], 0)                     # no longer NOT NULL
        self.assertIn('bundle_id', columns)
        self.assertEqual(conn.execute('SELECT read_id, value, note FROM reading_progress').fetchall(),
                         [(7, 42.0, 'kept')])
        self.assertIn('bundle_start_page', [row[1] for row in conn.execute('PRAGMA table_info(book)')])
        self.assertEqual(conn.execute('SELECT version FROM schema_version').fetchone()[0], CURRENT_SCHEMA_VERSION)
        conn.close()


if __name__ == '__main__':
    unittest.main()
