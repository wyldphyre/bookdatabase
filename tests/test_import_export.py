"""Exporting the library and importing it again (data_transfer.py).

Runs on a throwaway database file and uploads folder in a temp directory.
The uploads folder's parent is made read-only, as it is in the container
(the app doesn't run as root, and only the data folders are its own), which
is where an import used to unpack its covers.

Run from the repository root:  python -m unittest discover tests
"""
import io
import os
import shutil
import stat
import tempfile
import unittest

from PIL import Image

from app_for_tests import make_test_app
from data_transfer import apply_import, build_export_zip
from models import db, Book, BookFormat


def png_bytes():
    out = io.BytesIO()
    Image.new('RGB', (40, 60), 'teal').save(out, 'PNG')
    return out.getvalue()


class ImportExportTest(unittest.TestCase):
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


if __name__ == '__main__':
    unittest.main()
