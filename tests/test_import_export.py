"""Exporting the library and importing it again (data_transfer.py).

Runs on a throwaway database file and uploads folder in a temp directory.
The uploads folder's parent is made read-only, as it is in the container
(the app doesn't run as root, and only the data folders are its own), which
is where an import used to unpack its covers.

Run from the repository root:  python -m unittest discover tests
"""
import io
import json
import os
import shutil
import stat
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta

from PIL import Image

from app_for_tests import make_test_app
from data_transfer import apply_import, build_export_zip
from models import db, Book, BookFormat, Read, ReadingProgress


def png_bytes():
    out = io.BytesIO()
    Image.new('RGB', (40, 60), 'teal').save(out, 'PNG')
    return out.getvalue()


class BackupTestCase(unittest.TestCase):
    """A throwaway database and uploads folder, with the uploads folder's
    parent read-only as in the container."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        static = os.path.join(self.root, 'static')
        self.uploads = os.path.join(static, 'uploads')
        os.makedirs(self.uploads)
        self.app = make_test_app(self.uploads, 'sqlite:///' + os.path.join(self.root, 'books.db'))
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        # Read-only, like the image's /app/static once the app isn't root
        os.chmod(static, stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(os.chmod, static, stat.S_IRWXU)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()


class ImportExportTest(BackupTestCase):
    def test_round_trip_with_covers(self):
        kindle = BookFormat(name='Kindle')
        db.session.add(kindle)
        db.session.flush()
        for n in range(3):
            name = f'cover_{n}.png'
            with open(os.path.join(self.uploads, name), 'wb') as f:
                f.write(png_bytes())
            db.session.add(Book(title=f'Book {n}', format_id=kindle.id, owned=True, cover_image=name))
        db.session.commit()

        zip_path, manifest = build_export_zip(self.uploads, 'test')
        self.addCleanup(os.unlink, zip_path)
        self.assertEqual(manifest['cover_count'], 3)

        # Change things the import should put back
        db.session.add(Book(title='Added after the export', format_id=kindle.id, owned=True))
        db.session.commit()
        os.unlink(os.path.join(self.uploads, 'cover_1.png'))
        with open(os.path.join(self.uploads, 'stray.png'), 'wb') as f:
            f.write(png_bytes())
        # A staging folder left by an import that was cut off
        os.makedirs(os.path.join(self.uploads, '.import-covers-old'))

        result = apply_import(zip_path, self.uploads)

        self.assertEqual((result['books'], result['covers']), (3, 3))
        self.assertEqual(sorted(b.title for b in Book.query.all()), ['Book 0', 'Book 1', 'Book 2'])
        self.assertEqual(sorted(os.listdir(self.uploads)), ['cover_0.png', 'cover_1.png', 'cover_2.png'])


class ReadingDataTest(BackupTestCase):
    """The reading-progress features (v1.25 on): the progress log, read
    times, audiobook lengths and bundle start pages and minutes. The export
    copies every table and column, so these would only be lost if that
    changed; these tests notice if it does."""

    def setUp(self):
        super().setUp()
        self.kindle, self.audio = BookFormat(name='Kindle'), BookFormat(name='Audiobook')
        db.session.add_all([self.kindle, self.audio])
        db.session.commit()

    def export(self):
        zip_path, _ = build_export_zip(self.uploads, 'test')
        self.addCleanup(os.unlink, zip_path)
        return zip_path

    def library(self):
        """Everything the reading features keep, as plain values to compare."""
        books = sorted((b.title, b.audio_minutes, b.audible_url, b.page_count, b.is_book_bundle,
                        b.parent.title if b.parent else None, b.bundle_start_page, b.bundle_start_minute)
                       for b in Book.query.all())
        reads = sorted((r.book.title, r.status, r.start_date, r.finish_date) for r in Read.query.all())
        progress = [(p.id, p.read.book.title if p.read else None, p.bundle.title if p.bundle else None,
                     p.unit, p.value, p.logged_at, p.note)
                    for p in ReadingProgress.query.order_by(ReadingProgress.id)]
        return books, reads, progress

    def test_progress_log_and_reading_details_come_back(self):
        # Times with seconds and microseconds, as datetime.now() saves them
        now = datetime(2026, 12, 13, 21, 4, 37, 123456)
        audiobook = Book(title='Heaven', format_id=self.audio.id, audio_minutes=700, page_count=320, owned=True,
                         audible_url='https://www.audible.com.au/pd/Heaven-Audiobook/B0D9WJVDZC')
        omnibus = Book(title='Omnibus', format_id=self.kindle.id, page_count=2000, is_book_bundle=True, owned=True)
        audio_bundle = Book(title='Complete Series', format_id=self.audio.id, audio_minutes=4719,
                            is_book_bundle=True, owned=True)
        db.session.add_all([audiobook, omnibus, audio_bundle])
        db.session.flush()
        part1 = Book(title='Omnibus 1', format_id=self.kindle.id, parent_id=omnibus.id, bundle_start_page=12)
        part2 = Book(title='Omnibus 2', format_id=self.kindle.id, parent_id=omnibus.id, bundle_start_page=998)
        book1 = Book(title='Series 1', format_id=self.audio.id, parent_id=audio_bundle.id, bundle_start_minute=0)
        book2 = Book(title='Series 2', format_id=self.audio.id, parent_id=audio_bundle.id, bundle_start_minute=1180)
        db.session.add_all([part1, part2, book1, book2])
        listening = Read(book=audiobook, status='Reading', start_date=now - timedelta(days=2, hours=3))
        finished = Read(book=part1, status='Completed', start_date=now - timedelta(days=30),
                        finish_date=now - timedelta(days=1, minutes=7))
        db.session.add_all([listening, finished,
                            Read(book=part2, status='Reading', start_date=now - timedelta(days=1, minutes=7)),
                            Read(book=book1, status='Reading', start_date=datetime(2026, 12, 1))])
        db.session.add_all([
            ReadingProgress(read=listening, unit='time', value=95, logged_at=now - timedelta(days=1), note='In the car'),
            ReadingProgress(read=listening, unit='left', value=480.5, logged_at=now),
            ReadingProgress(read=finished, unit='page', value=200, logged_at=now - timedelta(days=20)),
            ReadingProgress(bundle=omnibus, unit='percent', value=49.5, logged_at=now - timedelta(hours=5)),
            ReadingProgress(bundle=audio_bundle, unit='time', value=1200, logged_at=now - timedelta(hours=1)),
            ReadingProgress(bundle=audio_bundle, unit='left', value=3000, logged_at=now - timedelta(minutes=10)),
        ])
        db.session.commit()
        saved = self.library()
        zip_path = self.export()

        # Change things the import should put back
        ReadingProgress.query.filter_by(unit='left').delete()
        listening.start_date = datetime(2026, 1, 1)
        audiobook.audio_minutes = None
        book2.bundle_start_minute = None
        db.session.add(ReadingProgress(read=listening, unit='percent', value=10, logged_at=now))
        db.session.commit()

        apply_import(zip_path, self.uploads)
        db.session.expire_all()

        self.assertEqual(self.library(), saved)
        bundle = Book.query.filter_by(title='Complete Series').one()
        self.assertEqual([(r.child.title, r.first, r.last) for r in bundle.bundle_ranges],
                         [('Series 1', 1, 1180), ('Series 2', 1181, 4719)])
        self.assertEqual(bundle.latest_bundle_progress.bundle_position, 4719 - 3000)

    def test_an_older_export_without_the_progress_log(self):
        # A backup from before v1.25 has no reading_progress table, nor the
        # columns added since: it restores, with none of either
        book = Book(title='Old Favourite', format_id=self.kindle.id, page_count=300, owned=True)
        db.session.add(book)
        db.session.add(Read(book=book, status='Completed', start_date=datetime(2025, 3, 1),
                            finish_date=datetime(2025, 3, 9)))
        db.session.commit()
        zip_path = self.export()
        with zipfile.ZipFile(zip_path) as zf:
            members = {name: zf.read(name) for name in zf.namelist()}
        data = json.loads(members['data.json'])
        del data['reading_progress']
        for row in data['book']:
            for column in ('audio_minutes', 'audible_url', 'bundle_start_page', 'bundle_start_minute'):
                row.pop(column, None)
        manifest = json.loads(members['manifest.json'])
        manifest['schema_version'] = 18
        members.update({'data.json': json.dumps(data), 'manifest.json': json.dumps(manifest)})
        old_zip = os.path.join(self.root, 'old-export.zip')
        with zipfile.ZipFile(old_zip, 'w') as zf:
            for name, content in members.items():
                zf.writestr(name, content)
        # Progress logged since, which the older backup knows nothing of
        db.session.add(ReadingProgress(read=Read.query.one(), unit='page', value=10, logged_at=datetime(2025, 3, 2)))
        db.session.commit()

        apply_import(old_zip, self.uploads)
        db.session.expire_all()

        self.assertEqual(ReadingProgress.query.count(), 0)
        book = Book.query.one()
        self.assertEqual((book.title, book.audio_minutes, book.bundle_start_minute), ('Old Favourite', None, None))
        self.assertEqual(Read.query.one().finish_date, datetime(2025, 3, 9))

    def test_updates_logged_at_the_same_moment_keep_their_order(self):
        # Ties are broken by id (Read.progress orders by logged_at, then id),
        # so the ids must come back unchanged for the latest to stay the latest
        book = Book(title='Tied', format_id=self.kindle.id, page_count=300, owned=True)
        read = Read(book=book, status='Reading', start_date=datetime(2026, 12, 1))
        db.session.add_all([book, read])
        moment = datetime(2026, 12, 5, 20, 0)
        db.session.add_all([ReadingProgress(read=read, unit='page', value=value, logged_at=moment)
                            for value in (40, 30, 50)])
        db.session.commit()
        zip_path = self.export()

        apply_import(zip_path, self.uploads)
        db.session.expire_all()

        self.assertEqual([p.value for p in Read.query.one().progress], [40, 30, 50])
        self.assertEqual(Read.query.one().latest_progress.value, 50)


if __name__ == '__main__':
    unittest.main()
