"""Full-library export/import as a zip archive.

The zip contains:
  manifest.json  - format marker, schema/app versions, row counts
  data.json      - every table serialized as JSON, keyed by table name
  covers/        - the cover image files referenced by book.cover_image

Import is wipe-and-replace: all rows are deleted and re-inserted with their
original IDs, and the uploads folder contents are replaced by the archive's
covers. The database is backed up to books_pre_import.db first.
"""
import glob
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import zipfile
import zlib
from datetime import date, datetime

from sqlalchemy import Date, DateTime

from models import (db, Tag, BookFormat, AuthorGender, Series, Author, Book, Read, ReadingProgress,
                    ReadingQueue, AuthorInfoSuggestion, PriceWatch, AppSetting, SeriesRelease,
                    book_authors, book_tags, author_tags, series_tags)
from database import (CURRENT_SCHEMA_VERSION, migrate_imported_data, book_from_external_queue_entry,
                      fill_amazon_asins)
from utils import THUMB_SUBFOLDER, cover_file_path, is_plain_file_name

logger = logging.getLogger(__name__)

EXPORT_FORMAT = 'bookdb-export'
PRE_IMPORT_BACKUP_NAME = 'books_pre_import.db'
EXPORT_TMP_PREFIX = 'bookdb-export-build-'
IMPORT_STAGING_PREFIX = '.import-covers-'

# Every table that holds user data, in FK-safe insert order (referenced tables
# first). Deletes run in reverse. Completeness is asserted against db.metadata
# below, so a new model that isn't added here fails at startup instead of
# being silently left out of exports.
EXPORT_TABLES = [
    ('app_setting', AppSetting.__table__),
    ('book_format', BookFormat.__table__),
    ('author_gender', AuthorGender.__table__),
    ('tag', Tag.__table__),
    ('series', Series.__table__),
    ('author', Author.__table__),
    ('book', Book.__table__),
    ('read', Read.__table__),
    ('reading_progress', ReadingProgress.__table__),
    ('reading_queue', ReadingQueue.__table__),
    ('author_info_suggestion', AuthorInfoSuggestion.__table__),
    ('price_watch', PriceWatch.__table__),
    ('series_release', SeriesRelease.__table__),
    ('book_authors', book_authors),
    ('book_tags', book_tags),
    ('author_tags', author_tags),
    ('series_tags', series_tags),
]

# (schema_version is created via raw SQL in database.py and is not in
# db.metadata; it is versioning bookkeeping, not user data.)
_unexported = {t.name for t in db.metadata.sorted_tables} - {t.name for _, t in EXPORT_TABLES}
if _unexported:
    raise RuntimeError(
        f'EXPORT_TABLES is missing tables defined in models.py: {sorted(_unexported)}. '
        f'Add them (in FK-safe order) so exports stay complete.')


class ImportValidationError(Exception):
    """The uploaded file is not a usable export archive."""


class ImportCoverError(Exception):
    """Raised when the database import committed but replacing the cover
    files failed — the data is imported, the covers may be incomplete."""


def _serialize_tables():
    data = {}
    for name, table in EXPORT_TABLES:
        rows = db.session.execute(table.select()).mappings().all()
        data[name] = [
            {key: (value.isoformat() if isinstance(value, (date, datetime)) else value)
             for key, value in row.items()}
            for row in rows
        ]
    return data


def _referenced_covers(book_rows, upload_folder):
    """Cover filenames referenced by books that actually exist on disk."""
    covers = []
    seen = set()
    for row in book_rows:
        filename = row.get('cover_image')
        path = cover_file_path(upload_folder, filename)
        if path and filename not in seen and os.path.isfile(path):
            seen.add(filename)
            covers.append(filename)
    return covers


def cleanup_stale_exports():
    """Remove export zips a previous process left in the temp dir (the parked
    download is tracked only in memory, so a restart orphans it)."""
    for path in glob.glob(os.path.join(tempfile.gettempdir(), EXPORT_TMP_PREFIX + '*.zip')):
        try:
            os.unlink(path)
        except OSError:
            pass


def build_export_zip(upload_folder, app_version, progress=None):
    """Write the export zip to a temp file; returns (path, manifest).

    `progress`, if given, is called as progress(covers_done, covers_total)
    after the data tables are serialized and again as each cover is added —
    covers dominate the build time. A cover that disappears between listing
    and writing (e.g. an import ran concurrently) is skipped, not fatal.
    """
    data = _serialize_tables()
    covers = _referenced_covers(data['book'], upload_folder)
    if progress:
        progress(0, len(covers))
    tmp = tempfile.NamedTemporaryFile(prefix=EXPORT_TMP_PREFIX, suffix='.zip', delete=False)
    try:
        with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('data.json', json.dumps(data, indent=2, ensure_ascii=False))
            added = 0
            for i, filename in enumerate(covers, start=1):
                try:
                    # Covers are already-compressed images; deflating them wastes CPU
                    zf.write(os.path.join(upload_folder, filename),
                             'covers/' + filename, compress_type=zipfile.ZIP_STORED)
                    added += 1
                except FileNotFoundError:
                    pass
                if progress:
                    progress(i, len(covers))
            manifest = {
                'format': EXPORT_FORMAT,
                'schema_version': CURRENT_SCHEMA_VERSION,
                'app_version': app_version,
                'exported_at': datetime.now().isoformat(timespec='seconds'),
                'counts': {name: len(rows) for name, rows in data.items()},
                'cover_count': added,
            }
            zf.writestr('manifest.json', json.dumps(manifest, indent=2, ensure_ascii=False))
        tmp.close()
    except Exception:
        tmp.close()
        os.unlink(tmp.name)
        raise
    return tmp.name, manifest


def _load_manifest(zf):
    try:
        manifest = json.loads(zf.read('manifest.json'))
    except KeyError:
        raise ImportValidationError('Not a Book Database export: no manifest.json in the zip.')
    except ValueError:
        raise ImportValidationError('The manifest.json in the zip is not valid JSON.')
    if not isinstance(manifest, dict) or manifest.get('format') != EXPORT_FORMAT:
        raise ImportValidationError('Not a Book Database export: unrecognized manifest format.')
    if manifest.get('schema_version', 0) > CURRENT_SCHEMA_VERSION:
        raise ImportValidationError(
            f"This export came from a newer version of the app "
            f"(schema v{manifest.get('schema_version')}, this instance is v{CURRENT_SCHEMA_VERSION}). "
            f"Update this instance first, then import.")
    # The System page renders these fields, so their absence must fail
    # validation here rather than crash the page later.
    if not isinstance(manifest.get('exported_at'), str) \
            or not isinstance(manifest.get('app_version'), str) \
            or not isinstance(manifest.get('counts'), dict) \
            or not isinstance(manifest.get('cover_count'), int):
        raise ImportValidationError('The manifest.json is missing required fields '
                                    '(exported_at, app_version, counts, cover_count).')
    return manifest


def _cover_members(zf):
    """Validated covers/* members; rejects anything that could escape the uploads folder."""
    members = []
    for info in zf.infolist():
        name = info.filename
        if not name.startswith('covers/') or name == 'covers/':
            continue
        basename = name[len('covers/'):]
        if info.is_dir():
            continue
        if '/' in basename or '\\' in basename or basename in ('.', '..') or os.path.isabs(basename):
            raise ImportValidationError(f'Unsafe cover path in the zip: {name}')
        members.append((name, basename))
    return members


def _check_cover_names(data):
    """Every book's cover must be a plain file name. The covers themselves
    are checked by _cover_members, but a book's cover_image is what the app
    later opens, exports and deletes, so a name like '../../app.py' would
    reach files outside the uploads folder."""
    books = data.get('book') if isinstance(data, dict) else None
    if not isinstance(books, list):
        raise ImportValidationError('The data.json in the zip has no list of books.')
    for row in books:
        name = row.get('cover_image') if isinstance(row, dict) else None
        if name not in (None, '') and not is_plain_file_name(name):
            raise ImportValidationError(f'Unsafe cover image name in data.json: {name!r}')


def validate_import_zip(zip_path):
    """Check the archive is a usable export without touching any data. Returns its manifest."""
    if not zipfile.is_zipfile(zip_path):
        raise ImportValidationError('The uploaded file is not a zip archive.')
    try:
        with zipfile.ZipFile(zip_path) as zf:
            manifest = _load_manifest(zf)
            try:
                data = json.loads(zf.read('data.json'))
            except KeyError:
                raise ImportValidationError('Not a Book Database export: no data.json in the zip.')
            except ValueError:
                raise ImportValidationError('The data.json in the zip is not valid JSON.')
            _check_cover_names(data)
            _cover_members(zf)
    except (zipfile.BadZipFile, EOFError, zlib.error, OSError) as e:
        # A truncated upload can still pass is_zipfile() (intact end-of-central
        # -directory) and then fail on member reads — treat it as invalid, not a 500.
        raise ImportValidationError(f'The zip archive is corrupt or unreadable: {e}')
    return manifest


def _deserialize_rows(rows, table):
    """Convert exported JSON rows back to insertable dicts.

    Only known columns are kept, so an export carrying columns this instance
    doesn't have imports cleanly. Columns missing from the export (older
    exports) are left out entirely so column defaults apply.
    """
    columns = {col.name: col for col in table.columns}
    out = []
    for row in rows:
        clean = {}
        for key, value in row.items():
            col = columns.get(key)
            if col is None:
                continue
            if value is not None and isinstance(col.type, DateTime):
                value = datetime.fromisoformat(value)
            elif value is not None and isinstance(col.type, Date):
                value = date.fromisoformat(value)
            clean[key] = value
        out.append(clean)
    return out


def _backup_database():
    """Snapshot the live SQLite file via the sqlite backup API (safe while open)."""
    db_path = db.engine.url.database
    backup_path = os.path.join(os.path.dirname(db_path), PRE_IMPORT_BACKUP_NAME)
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(backup_path)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    return backup_path


def apply_import(zip_path, upload_folder):
    """Replace all data and covers with the archive's contents.

    Covers are fully extracted and validated before the database is touched,
    and the row replacement is a single transaction — a bad archive or a
    failure before commit leaves the database unchanged. The cover-file swap
    happens after commit and cannot be rolled back; if it fails, the imported
    rows stand and ImportCoverError is raised so the caller can say so.
    """
    with zipfile.ZipFile(zip_path) as zf:
        manifest = _load_manifest(zf)
        data = json.loads(zf.read('data.json'))
        _check_cover_names(data)
        covers = _cover_members(zf)

        # Stage covers in a hidden folder inside the uploads folder. It's the
        # one place sure to be writable (the app doesn't run as root, so the
        # folder above it, part of the image, isn't), and on the same
        # filesystem, so the final moves are renames rather than copies. The
        # swap below and the thumbnail backfill skip dot-entries. A folder
        # left by an import that was cut off is cleared first.
        for leftover in glob.glob(os.path.join(upload_folder, IMPORT_STAGING_PREFIX + '*')):
            shutil.rmtree(leftover, ignore_errors=True)
        staging = tempfile.mkdtemp(prefix=IMPORT_STAGING_PREFIX, dir=upload_folder)
        try:
            for arcname, basename in covers:
                with zf.open(arcname) as src, open(os.path.join(staging, basename), 'wb') as dst:
                    shutil.copyfileobj(src, dst)

            _backup_database()

            # Before v15 a queue entry could stand in for a book not in the
            # library. Those rows have no book_id, which the queue no longer
            # allows, so they're held back and become books you don't own.
            external_queue = [row for row in data.get('reading_queue', []) if not row.get('book_id')]
            if external_queue:
                data['reading_queue'] = [row for row in data['reading_queue'] if row.get('book_id')]

            try:
                for name, table in reversed(EXPORT_TABLES):
                    db.session.execute(table.delete())
                for name, table in EXPORT_TABLES:
                    rows = _deserialize_rows(data.get(name, []), table)
                    if rows:
                        db.session.execute(table.insert(), rows)
                # An older export's rows predate some of this schema's data
                # rules — most importantly the match_key normalisation, which
                # left unfixed makes the next series check read the whole
                # backlist as newly released and announce it. Inside the
                # transaction, so a failure here rolls the import back too.
                migrated = migrate_imported_data(manifest.get('schema_version', 0))
                if external_queue:
                    cursor = db.session.connection().connection.cursor()
                    for row in external_queue:
                        if not row.get('external_title'):
                            continue
                        added_at = str(datetime.fromisoformat(row['added_at'])) if row.get('added_at') else str(datetime.now())
                        book_id = book_from_external_queue_entry(
                            cursor, row['external_title'], row.get('external_author'),
                            row.get('external_url'), added_at)
                        cursor.execute("INSERT INTO reading_queue (id, position, book_id, added_at) "
                                       "VALUES (?, ?, ?, ?)", (row['id'], row['position'], book_id, added_at))
                # Last, so it also covers the books just made from old queue
                # entries, and an older export with no ASIN columns at all
                fill_amazon_asins(db.session.connection().connection.cursor())
                db.session.commit()
                if migrated:
                    logger.info('Import: applied data migrations %s to the imported rows',
                                 ', '.join(f'v{v}' for v in migrated))
            except Exception:
                db.session.rollback()
                raise

            # Past this point the import is committed and cannot be undone.
            try:
                for entry in os.listdir(upload_folder):
                    if entry.startswith('.'):
                        continue
                    path = os.path.join(upload_folder, entry)
                    if os.path.isfile(path):
                        os.unlink(path)
                # Thumbnails belong to the replaced covers; the caller regenerates them
                shutil.rmtree(os.path.join(upload_folder, THUMB_SUBFOLDER), ignore_errors=True)
                for entry in os.listdir(staging):
                    shutil.move(os.path.join(staging, entry), os.path.join(upload_folder, entry))
            except Exception as e:
                raise ImportCoverError(
                    f'The data was imported, but replacing the cover images failed '
                    f'partway ({e}). Some covers may be missing until they are '
                    f're-uploaded or the import is run again.')
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    return {
        'books': len(data.get('book', [])),
        'authors': len(data.get('author', [])),
        'series': len(data.get('series', [])),
        'reads': len(data.get('read', [])),
        'covers': len(covers),
    }
