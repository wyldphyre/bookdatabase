import logging

from sqlalchemy import event
from sqlalchemy.engine import Engine

from models import db, BookFormat, AuthorGender, NOT_SPECIFIED_FORMAT

logger = logging.getLogger(__name__)

CURRENT_SCHEMA_VERSION = 23


@event.listens_for(Engine, 'connect')
def _use_unicode_lower(dbapi_connection, connection_record):
    """Make SQL lower() fold non-ASCII letters, as Python's str.lower() does.

    SQLite's built-in lower() only touches A-Z, so a case-insensitive lookup
    written as `db.func.lower(Tag.name) == name.lower()` silently fails to
    match anything with an uppercase accented letter: the column side leaves
    'Éducation' alone while the Python side produces 'éducation'. The row is
    then judged absent and re-inserted, which the UNIQUE constraint on the
    name rejects — a 500 from pasting a tag list, or a failed book import.

    That comparison appears at fifteen call sites across tags, series, authors
    and formats, so this replaces the function they all rely on rather than
    correcting each one and waiting for the sixteenth to be written. An
    application-defined function takes precedence over SQLite's built-in.
    Declared deterministic so it stays usable wherever SQLite requires that.
    """
    if not hasattr(dbapi_connection, 'create_function'):
        return                       # not SQLite; nothing to correct
    try:
        dbapi_connection.create_function(
            'lower', 1, lambda value: value.lower() if value is not None else None,
            deterministic=True)
    except TypeError:                # deterministic= needs Python 3.8+/SQLite 3.8.3+
        dbapi_connection.create_function(
            'lower', 1, lambda value: value.lower() if value is not None else None)


def _get_schema_version(cursor):
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
    )
    cursor.execute("SELECT version FROM schema_version")
    row = cursor.fetchone()
    return row[0] if row else 0


def _set_schema_version(cursor, conn, version):
    cursor.execute("DELETE FROM schema_version")
    cursor.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
    conn.commit()


def _migrate_data_baseline_done(cursor):
    """v11 data step: any series that already has releases has been baselined."""
    cursor.execute("UPDATE series SET baseline_done = 1 WHERE id IN "
                   "(SELECT DISTINCT series_id FROM series_release)")


def _migrate_data_match_keys(cursor):
    """v12 data step: match_key now normalises "Title: Book 2" and "Title #2"
    to the same key, so keys recorded by the old rule no longer match what a
    check computes. Left alone, every affected book would read as newly
    released and be announced a second time."""
    from series_monitor import match_key
    cursor.execute("SELECT id, title FROM series_release")
    for release_id, title in cursor.fetchall():
        cursor.execute("UPDATE series_release SET match_key = ? WHERE id = ?",
                       (match_key(title), release_id))


def _migrate_data_notified_price(cursor):
    """v14 data step: start every watch as already notified at its current
    price. Drops before this version were sent (or lost) under the old rule;
    there is no record of which, so the safe baseline is "nothing pending"."""
    cursor.execute("UPDATE price_watch SET notified_price = current_price "
                   "WHERE notified_price IS NULL")


def fill_amazon_asins(cursor):
    """Store each Amazon link's ASIN in its own column (book.amazon_asin,
    price_watch.asin), first cleaning the link to the standard
    https://<site>/dp/<ASIN> form where it isn't already.

    For rows written with plain SQL, which the models' sync doesn't see: run
    by migration v17 and after every import, since an import's rows (and the
    books it makes from old queue entries) arrive that way. Safe to repeat."""
    from utils import amazon_asin, clean_external_url
    for table, asin_column in (('book', 'amazon_asin'), ('price_watch', 'asin')):
        cursor.execute(f"UPDATE {table} SET {asin_column} = NULL WHERE amazon_url IS NULL OR amazon_url = ''")
        cursor.execute(f"SELECT id, amazon_url FROM {table} WHERE amazon_url IS NOT NULL AND amazon_url != ''")
        for row_id, url in cursor.fetchall():
            cleaned = clean_external_url(url) or url
            if cleaned != url and table == 'price_watch':
                # Watch links are unique; leave this one as it is if its clean
                # form is already another watch's
                cursor.execute("SELECT 1 FROM price_watch WHERE amazon_url = ? AND id != ?", (cleaned, row_id))
                if cursor.fetchone():
                    cleaned = url
            cursor.execute(f"UPDATE {table} SET amazon_url = ?, {asin_column} = ? WHERE id = ?",
                           (cleaned, amazon_asin(cleaned), row_id))


def _not_specified_format_id(cursor):
    """The id of the 'Not Specified' format, creating it if needed. seed_data()
    runs after migrations, and an import replaces the format table outright,
    so neither can be relied on to have created it yet."""
    cursor.execute("SELECT id FROM book_format WHERE name = ?", (NOT_SPECIFIED_FORMAT,))
    row = cursor.fetchone()
    if row:
        return row[0]
    cursor.execute("INSERT INTO book_format (name) VALUES (?)", (NOT_SPECIFIED_FORMAT,))
    return cursor.lastrowid


def book_from_external_queue_entry(cursor, title, author, url, added_at):
    """v15: turn a pre-v15 "external" queue entry into a book you don't own.

    Those entries were the only way to queue a book not in the library; now
    that a book can be marked not owned, the queue holds only real books. The
    new book is on the Want to Read list, since queueing it said as much, and
    is dated by when it was queued. Returns the new book's id.
    """
    goodreads_url = amazon_url = comment = None
    if url:
        if 'goodreads.com' in url:
            goodreads_url = url
        elif 'amazon.' in url:
            amazon_url = url
        else:
            comment = url
    cursor.execute(
        "INSERT INTO book (title, date_added, format_id, goodreads_url, amazon_url, comment, "
        "is_book_bundle, owned, want_to_read) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 1)",
        (title, added_at, _not_specified_format_id(cursor), goodreads_url, amazon_url, comment))
    book_id = cursor.lastrowid
    if author:
        cursor.execute("SELECT id FROM author WHERE lower(name) = lower(?) ORDER BY id LIMIT 1", (author,))
        row = cursor.fetchone()
        if row:
            author_id = row[0]
        else:
            cursor.execute("INSERT INTO author (name) VALUES (?)", (author,))
            author_id = cursor.lastrowid
        cursor.execute("INSERT INTO book_authors (book_id, author_id) VALUES (?, ?)", (book_id, author_id))
    return book_id


# Every entry here rewrites *data* rather than schema, so it has to be re-run
# against rows arriving from an older export as well as against this
# instance's own rows. Keyed by the version that introduced the step.
# Schema-only migrations don't belong here: an import lands in tables this
# instance already created at the current version.
DATA_MIGRATIONS = {
    11: _migrate_data_baseline_done,
    12: _migrate_data_match_keys,
    14: _migrate_data_notified_price,
}


def migrate_imported_data(from_version):
    """Bring rows from an older export up to what the current code expects.

    run_migrations() is keyed on this instance's own schema_version, which is
    already current by the time an import runs, so none of its steps fire for
    the rows the import just inserted. The tables are this instance's and need
    no schema work; what needs redoing is every step that rewrote data.

    Runs on the caller's open transaction, so it commits and rolls back with
    the import itself. Returns the versions applied.
    """
    if from_version >= CURRENT_SCHEMA_VERSION:
        return []
    cursor = db.session.connection().connection.cursor()
    applied = []
    for version in sorted(DATA_MIGRATIONS):
        if from_version < version:
            DATA_MIGRATIONS[version](cursor)
            applied.append(version)
    return applied


def run_migrations():
    """Apply schema migrations that db.create_all() won't handle on existing tables."""
    conn = db.engine.raw_connection()
    try:
        cursor = conn.cursor()
        version = _get_schema_version(cursor)

        if version < 1:
            # Add parent_id to book table
            cursor.execute("PRAGMA table_info(book)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'parent_id' not in columns:
                cursor.execute("ALTER TABLE book ADD COLUMN parent_id INTEGER REFERENCES book(id)")
            conn.commit()

        if version < 2:
            # Consolidate verbose format names: "Kindle eBook" → "Kindle", "Kobo eBook" → "Kobo"
            for old_name, new_name in [('Kindle eBook', 'Kindle'), ('Kobo eBook', 'Kobo')]:
                cursor.execute("SELECT id FROM book_format WHERE name = ?", (old_name,))
                old_row = cursor.fetchone()
                if old_row:
                    old_id = old_row[0]
                    cursor.execute("SELECT id FROM book_format WHERE name = ?", (new_name,))
                    new_row = cursor.fetchone()
                    if new_row:
                        new_id = new_row[0]
                        cursor.execute("UPDATE book SET format_id = ? WHERE format_id = ?", (new_id, old_id))
                        cursor.execute("DELETE FROM book_format WHERE id = ?", (old_id,))
                    else:
                        cursor.execute("UPDATE book_format SET name = ? WHERE id = ?", (new_name, old_id))
                conn.commit()

        if version < 3:
            # Rename "Apple eBook" → "Apple"
            cursor.execute("UPDATE book_format SET name = 'Apple' WHERE name = 'Apple eBook'")
            conn.commit()

        if version < 4:
            # Migrate fractional ratings to integer 1-5 scale
            cursor.execute("SELECT id, rating FROM book WHERE rating IS NOT NULL")
            rows = cursor.fetchall()
            for row_id, rating in rows:
                new_rating = max(1, min(5, round(float(rating))))
                if float(new_rating) != float(rating):
                    cursor.execute("UPDATE book SET rating = ? WHERE id = ?", (float(new_rating), row_id))
            conn.commit()

        if version < 5:
            cursor.execute("PRAGMA table_info(book)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'goodreads_url' not in columns:
                cursor.execute("ALTER TABLE book ADD COLUMN goodreads_url VARCHAR(500)")
            conn.commit()

        if version < 6:
            cursor.execute("PRAGMA table_info(book)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'amazon_url' not in columns:
                cursor.execute("ALTER TABLE book ADD COLUMN amazon_url VARCHAR(500)")
            conn.commit()

        if version < 7:
            # Add indexes on frequently filtered/joined foreign keys and columns
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_book_date_added ON book(date_added)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_book_series_id ON book(series_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_book_format_id ON book(format_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_book_parent_id ON book(parent_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_author_alias_of_id ON author(alias_of_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_read_book_id ON read(book_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_read_status ON read(status)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_reading_queue_book_id ON reading_queue(book_id)")
            conn.commit()

        if version < 8:
            # ix_author_alias_of_id had terrible selectivity (~97% of authors have
            # alias_of_id IS NULL, which is the common query direction), causing SQLite
            # to pick a worse plan than a plain scan. Drop it and index name instead,
            # which is what author listing/search actually orders by.
            cursor.execute("DROP INDEX IF EXISTS ix_author_alias_of_id")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_author_name ON author(name)")
            conn.commit()

        if version < 9:
            cursor.execute("PRAGMA table_info(author)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'notes' not in columns:
                cursor.execute("ALTER TABLE author ADD COLUMN notes TEXT")
            conn.commit()

        if version < 10:
            # Series monitoring. The series_release table itself is created by
            # db.create_all(); only added columns need handling here.
            cursor.execute("PRAGMA table_info(series)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'monitored' not in columns:
                cursor.execute("ALTER TABLE series ADD COLUMN monitored BOOLEAN NOT NULL DEFAULT 0")
            if 'last_checked_at' not in columns:
                cursor.execute("ALTER TABLE series ADD COLUMN last_checked_at DATETIME")
            if 'last_check_error' not in columns:
                cursor.execute("ALTER TABLE series ADD COLUMN last_check_error VARCHAR(300)")
            conn.commit()

        if version < 11:
            cursor.execute("PRAGMA table_info(series)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'baseline_done' not in columns:
                cursor.execute("ALTER TABLE series ADD COLUMN baseline_done BOOLEAN NOT NULL DEFAULT 0")
                _migrate_data_baseline_done(cursor)
            conn.commit()

        if version < 12:
            _migrate_data_match_keys(cursor)
            conn.commit()

        # v13 added book.genre_source for the genre fetchers, removed in
        # v1.9.0. Databases that have the column keep it unused: dropping a
        # column in SQLite means rebuilding the table, which isn't worth it.

        if version < 14:
            cursor.execute("PRAGMA table_info(price_watch)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'notified_price' not in columns:
                cursor.execute("ALTER TABLE price_watch ADD COLUMN notified_price FLOAT")
            _migrate_data_notified_price(cursor)
            conn.commit()

        if version < 15:
            cursor.execute("PRAGMA table_info(book)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'owned' not in columns:
                cursor.execute("ALTER TABLE book ADD COLUMN owned BOOLEAN NOT NULL DEFAULT 1")
            if 'want_to_read' not in columns:
                cursor.execute("ALTER TABLE book ADD COLUMN want_to_read BOOLEAN NOT NULL DEFAULT 0")
            cursor.execute("PRAGMA table_info(reading_queue)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'external_title' in columns:
                cursor.execute("SELECT id, external_title, external_author, external_url, added_at "
                               "FROM reading_queue WHERE book_id IS NULL")
                for queue_id, title, author, url, added_at in cursor.fetchall():
                    if not title:
                        cursor.execute("DELETE FROM reading_queue WHERE id = ?", (queue_id,))
                        continue
                    book_id = book_from_external_queue_entry(cursor, title, author, url, added_at)
                    cursor.execute("UPDATE reading_queue SET book_id = ? WHERE id = ?", (book_id, queue_id))
                for column in ('external_title', 'external_author', 'external_url'):
                    cursor.execute(f"ALTER TABLE reading_queue DROP COLUMN {column}")
            conn.commit()

        if version < 16:
            cursor.execute("PRAGMA table_info(book)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'kobo_url' not in columns:
                cursor.execute("ALTER TABLE book ADD COLUMN kobo_url VARCHAR(500)")
            conn.commit()

        if version < 17:
            # The ASIN gets its own column instead of being parsed out of the
            # Amazon link each time it's needed
            for table, column in (('book', 'amazon_asin'), ('price_watch', 'asin')):
                cursor.execute(f"PRAGMA table_info({table})")
                if column not in [row[1] for row in cursor.fetchall()]:
                    cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} VARCHAR(10)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_book_amazon_asin ON book (amazon_asin) "
                           "WHERE amazon_asin IS NOT NULL")
            fill_amazon_asins(cursor)
            conn.commit()

        if version < 18:
            # Pre-orders and books not out yet: the date a book is released,
            # and when you were told it was out
            cursor.execute("PRAGMA table_info(book)")
            columns = [row[1] for row in cursor.fetchall()]
            if 'release_date' not in columns:
                cursor.execute("ALTER TABLE book ADD COLUMN release_date DATE")
            if 'release_notified_at' not in columns:
                cursor.execute("ALTER TABLE book ADD COLUMN release_notified_at DATETIME")
            conn.commit()

        if version < 19:
            # Reading progress through bundles: where each book in a bundle
            # starts, and progress entries that belong to a bundle rather
            # than a read. SQLite can't drop the NOT NULL on read_id in
            # place, so a progress table from v1.25.0 is rebuilt.
            cursor.execute("PRAGMA table_info(book)")
            if 'bundle_start_page' not in [row[1] for row in cursor.fetchall()]:
                cursor.execute("ALTER TABLE book ADD COLUMN bundle_start_page INTEGER")
            cursor.execute("PRAGMA table_info(reading_progress)")
            columns = {row[1]: row for row in cursor.fetchall()}
            if 'bundle_id' not in columns:
                cursor.execute("""
                    CREATE TABLE reading_progress_new (
                        id INTEGER NOT NULL PRIMARY KEY,
                        read_id INTEGER REFERENCES read(id),
                        bundle_id INTEGER REFERENCES book(id),
                        logged_at DATETIME NOT NULL,
                        unit VARCHAR(10) NOT NULL,
                        value FLOAT NOT NULL,
                        note VARCHAR(500))""")
                cursor.execute("""
                    INSERT INTO reading_progress_new (id, read_id, logged_at, unit, value, note)
                    SELECT id, read_id, logged_at, unit, value, note FROM reading_progress""")
                cursor.execute("DROP TABLE reading_progress")
                cursor.execute("ALTER TABLE reading_progress_new RENAME TO reading_progress")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_reading_progress_read_id ON reading_progress (read_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_reading_progress_bundle_id ON reading_progress (bundle_id)")
            conn.commit()

        if version < 20:
            # Audiobook progress: a book's length, to measure it in time
            cursor.execute("PRAGMA table_info(book)")
            if 'audio_minutes' not in [row[1] for row in cursor.fetchall()]:
                cursor.execute("ALTER TABLE book ADD COLUMN audio_minutes INTEGER")
            conn.commit()

        if version < 21:
            # Importing audiobooks: a book's Audible page
            cursor.execute("PRAGMA table_info(book)")
            if 'audible_url' not in [row[1] for row in cursor.fetchall()]:
                cursor.execute("ALTER TABLE book ADD COLUMN audible_url VARCHAR(500)")
            conn.commit()

        if version < 22:
            # Audiobook bundles: where each book starts, in minutes
            cursor.execute("PRAGMA table_info(book)")
            if 'bundle_start_minute' not in [row[1] for row in cursor.fetchall()]:
                cursor.execute("ALTER TABLE book ADD COLUMN bundle_start_minute INTEGER")
            conn.commit()

        if version < 23:
            # Dismissing a book from the dashboard's Releases list
            cursor.execute("PRAGMA table_info(book)")
            if 'release_dismissed_at' not in [row[1] for row in cursor.fetchall()]:
                cursor.execute("ALTER TABLE book ADD COLUMN release_dismissed_at DATETIME")
            conn.commit()

        if version < CURRENT_SCHEMA_VERSION:
            _set_schema_version(cursor, conn, CURRENT_SCHEMA_VERSION)
            logger.info('Database schema migrated from version %d to %d', version, CURRENT_SCHEMA_VERSION)
    finally:
        conn.close()


def init_db(app):
    """Initialize the database and create tables."""
    with app.app_context():
        db.create_all()
        run_migrations()
        seed_data()


def seed_data():
    """Add initial seed data for formats and genders."""
    # Seed book formats
    formats = ['Kindle', 'Kobo', 'ePub', 'Hardcover', 'Paperback', 'Comic Archive', 'Audiobook', 'PDF',
               NOT_SPECIFIED_FORMAT]
    for format_name in formats:
        if not BookFormat.query.filter_by(name=format_name).first():
            db.session.add(BookFormat(name=format_name))

    # Seed author genders ('Male and Female' is for two people writing under one name)
    genders = ['Female', 'Male', 'Male and Female', 'Nonbinary', 'Unknown']
    for gender_name in genders:
        if not AuthorGender.query.filter_by(name=gender_name).first():
            db.session.add(AuthorGender(name=gender_name))

    db.session.commit()
