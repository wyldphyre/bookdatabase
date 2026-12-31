import re
from datetime import date, datetime
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from sqlalchemy.orm.attributes import NO_VALUE, NEVER_SET

from utils import amazon_asin as _amazon_asin

db = SQLAlchemy()

RATING_LABELS = {
    1: '🚫 Abandoned',
    2: '☹️ Didn\'t like',
    3: '😑 Ok',
    4: '🙂 Liked',
    5: '🤩 Really liked',
}

# Association table for Book-Author many-to-many relationship
book_authors = db.Table('book_authors',
    db.Column('book_id', db.Integer, db.ForeignKey('book.id'), primary_key=True),
    db.Column('author_id', db.Integer, db.ForeignKey('author.id'), primary_key=True)
)

# Association tables for Tag many-to-many relationships
book_tags = db.Table('book_tags',
    db.Column('book_id', db.Integer, db.ForeignKey('book.id'), primary_key=True),
    db.Column('tag_id', db.Integer, db.ForeignKey('tag.id'), primary_key=True)
)

author_tags = db.Table('author_tags',
    db.Column('author_id', db.Integer, db.ForeignKey('author.id'), primary_key=True),
    db.Column('tag_id', db.Integer, db.ForeignKey('tag.id'), primary_key=True)
)

series_tags = db.Table('series_tags',
    db.Column('series_id', db.Integer, db.ForeignKey('series.id'), primary_key=True),
    db.Column('tag_id', db.Integer, db.ForeignKey('tag.id'), primary_key=True)
)


class Tag(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)

    books = db.relationship('Book', secondary=book_tags, back_populates='tags')
    authors = db.relationship('Author', secondary=author_tags, back_populates='tags')
    series = db.relationship('Series', secondary=series_tags, back_populates='tags')

    @classmethod
    def find_or_create(cls, name):
        """The tag called `name`, matched case-insensitively so a lowercase
        'litrpg' finds the existing 'LitRPG' rather than becoming a second tag.
        A new tag is flushed, so it has an id, but the caller commits."""
        tag = cls.query.filter(db.func.lower(cls.name) == name.lower()).first()
        if not tag:
            tag = cls(name=name)
            db.session.add(tag)
            db.session.flush()
        return tag


# Placeholder format for a book whose edition isn't settled yet — typically
# one you don't own — so format can stay required on every book.
NOT_SPECIFIED_FORMAT = 'Not Specified'


class BookFormat(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False, unique=True)

    books = db.relationship('Book', backref='format', lazy=True)


class AuthorGender(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False, unique=True)

    authors = db.relationship('Author', backref='gender', lazy=True)


class Series(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    number_in_series = db.Column(db.Integer)
    goodreads_url = db.Column(db.String(500))
    amazon_url = db.Column(db.String(500))
    storygraph_url = db.Column(db.String(500))

    # Opt-in: only series flagged here are checked for new releases.
    monitored = db.Column(db.Boolean, nullable=False, default=False, index=True)
    last_checked_at = db.Column(db.DateTime)
    last_check_error = db.Column(db.String(300))
    # Set once a check has successfully read the series page. Tracked explicitly
    # rather than inferred from "no releases recorded yet": a failed parse also
    # records nothing, and inferring would make the next book to appear look
    # like backlist and be swallowed silently.
    baseline_done = db.Column(db.Boolean, nullable=False, default=False)

    books = db.relationship('Book', backref='series', lazy=True, order_by='Book.series_number')
    tags = db.relationship('Tag', secondary=series_tags, back_populates='series')
    releases = db.relationship('SeriesRelease', backref='series', lazy=True,
                               cascade='all, delete-orphan')


class SeriesRelease(db.Model):
    """A book seen on a monitored series' page.

    Deliberately separate from Book, which means "a book I have" throughout the
    app. Keeping discovered-but-unowned titles here means none of the book
    counts, statistics or exports have to learn about a second kind of book.

    Rows recorded on a series' first check are marked is_baseline, so enabling
    monitoring on a long-running series doesn't announce its whole backlist —
    they exist only to diff against on later checks."""
    __tablename__ = 'series_release'
    id = db.Column(db.Integer, primary_key=True)
    series_id = db.Column(db.Integer, db.ForeignKey('series.id'), nullable=False, index=True)
    title = db.Column(db.String(300), nullable=False)
    # Normalised title, so a later check doesn't re-announce the same book
    # because of punctuation or capitalisation drift.
    match_key = db.Column(db.String(300), nullable=False, index=True)
    series_number = db.Column(db.Float)
    external_url = db.Column(db.String(500))
    discovered_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    is_baseline = db.Column(db.Boolean, nullable=False, default=False)
    notified_at = db.Column(db.DateTime)
    dismissed_at = db.Column(db.DateTime)
    # Set when the title matches a book already in the library, or once you add it.
    book_id = db.Column(db.Integer, db.ForeignKey('book.id'), index=True)

    book = db.relationship('Book')


class Author(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False, index=True)
    pronouns = db.Column(db.String(50))
    gender_id = db.Column(db.Integer, db.ForeignKey('author_gender.id'))
    goodreads_url = db.Column(db.String(500))
    amazon_url = db.Column(db.String(500))
    storygraph_url = db.Column(db.String(500))
    website = db.Column(db.String(500))
    notes = db.Column(db.Text)
    alias_of_id = db.Column(db.Integer, db.ForeignKey('author.id'))

    # Self-referential relationship for aliases
    alias_of = db.relationship('Author', remote_side=[id], backref='aliases')

    books = db.relationship('Book', secondary=book_authors, back_populates='authors', order_by='Book.title')
    tags = db.relationship('Tag', secondary=author_tags, back_populates='authors')


class Book(db.Model):
    # Only the few books with an Amazon link have an ASIN; a partial index
    # covers just those, rather than an index that's nearly all NULLs.
    __table_args__ = (db.Index('ix_book_amazon_asin', 'amazon_asin',
                               sqlite_where=db.text('amazon_asin IS NOT NULL')),)

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(300), nullable=False)
    subtitle = db.Column(db.String(300))
    date_purchased = db.Column(db.DateTime)
    date_added = db.Column(db.DateTime, nullable=False, default=datetime.now, index=True)
    description = db.Column(db.Text)
    page_count = db.Column(db.Integer)
    # An audiobook's length, in minutes. A book with one is listened to: its
    # progress is measured in time rather than pages (see measured_in_time).
    audio_minutes = db.Column(db.Integer)
    series_id = db.Column(db.Integer, db.ForeignKey('series.id'), index=True)
    series_number = db.Column(db.Float)
    format_id = db.Column(db.Integer, db.ForeignKey('book_format.id'), nullable=False, index=True)
    cost = db.Column(db.Float)
    paid = db.Column(db.Float)
    discounts = db.Column(db.Float)
    is_book_bundle = db.Column(db.Boolean, default=False)
    bundled_books = db.Column(db.String(100))
    cover_image = db.Column(db.String(300))
    rating = db.Column(db.Float)
    comment = db.Column(db.Text)
    goodreads_url = db.Column(db.String(500))
    amazon_url = db.Column(db.String(500))
    # The ASIN in amazon_url, set whenever amazon_url is (see _sync_asin)
    amazon_asin = db.Column(db.String(10))
    kobo_url = db.Column(db.String(500))
    audible_url = db.Column(db.String(500))
    parent_id = db.Column(db.Integer, db.ForeignKey('book.id'), index=True)
    # Independent flags: a book you don't own can be one you want to read, and
    # so can one you do. Not indexed — nearly every book is owned and not on
    # the list, and an index that lopsided steers SQLite to worse plans.
    owned = db.Column(db.Boolean, nullable=False, default=True, server_default='1')
    want_to_read = db.Column(db.Boolean, nullable=False, default=False, server_default='0')
    # The day a book comes out, for one that isn't out yet when added: a
    # pre-order if you own it (have paid), otherwise one you're waiting on.
    # Kept after release, as a record. Not indexed: only a handful of books
    # ever have one, and the table is small enough to scan.
    release_date = db.Column(db.Date)
    # When you were notified it was out, so each release is announced once.
    # Cleared when the date changes, so a delayed release is announced again.
    release_notified_at = db.Column(db.DateTime)
    # When it was dismissed from the dashboard's Releases list, which also
    # stops its release notification. The date itself is kept, for the book's
    # page and the statistics. Cleared when the date changes, so a new date is
    # tracked again.
    release_dismissed_at = db.Column(db.DateTime)
    # For a book in a bundle: the page of the bundle it starts on. It runs to
    # the page before the next book's start, or to the end of the bundle. Its
    # own page_count is its standalone edition's, which seldom matches its
    # share of the bundle, so this is what places it. Cleared when the book
    # leaves the bundle.
    bundle_start_page = db.Column(db.Integer)
    # The same for a book in an audiobook bundle (Book.bundle_in_time): the
    # minute of the bundle it starts at, 0 for the first. Its own column, as
    # a minute read as a page would place the book wrongly.
    bundle_start_minute = db.Column(db.Integer)

    authors = db.relationship('Author', secondary=book_authors, back_populates='books')
    tags = db.relationship('Tag', secondary=book_tags, back_populates='books')
    reads = db.relationship('Read', backref='book', lazy=True, order_by='Read.start_date.desc()')

    # Self-referential relationship for bundle parent/children
    parent = db.relationship('Book', remote_side='Book.id', foreign_keys=[parent_id], backref='bundle_children')

    @property
    def is_unreleased(self):
        """Not out yet: its release date is still to come."""
        return self.release_date is not None and self.release_date > date.today()

    @property
    def is_preorder(self):
        """Paid for (owned) but not out yet."""
        return self.owned and self.is_unreleased

    @property
    def days_until_release(self):
        return (self.release_date - date.today()).days if self.is_unreleased else None

    @property
    def saved(self):
        """cost - paid, or None until both are known. A missing paid isn't
        zero: a book you don't own (or haven't recorded the price of) would
        otherwise show its whole cost as saved. Matches the year stats, which
        only total savings where both are set."""
        if self.cost is None or self.paid is None:
            return None
        return self.cost - self.paid

    @property
    def bundle_expected_count(self):
        """Parse bundled_books range string (e.g. '1-3' or '1-3, 5-7') into expected child count.
        Returns None if the field is absent or unparseable."""
        if not self.bundled_books:
            return None
        total = 0
        for part in self.bundled_books.split(','):
            part = part.strip()
            m = re.match(r'^(\d+)-(\d+)$', part)
            if m:
                lo, hi = int(m.group(1)), int(m.group(2))
                if hi >= lo:
                    total += hi - lo + 1
                else:
                    return None
            elif re.match(r'^\d+$', part):
                total += 1
            else:
                return None
        return total if total > 0 else None

    @property
    def is_completed(self):
        """True if this book (or all children of a bundle) has been completed."""
        if self.bundle_children:
            return len(self.bundle_children) > 0 and all(
                any(r.status == 'Completed' for r in child.reads)
                for child in self.bundle_children
            )
        return any(r.status == 'Completed' for r in self.reads)

    @property
    def display_rating(self):
        """Return the rating to display: own rating if set, otherwise average of rated child books."""
        if self.rating is not None:
            return self.rating
        if self.bundle_children:
            rated = [c.rating for c in self.bundle_children if c.rating is not None]
            if rated:
                avg = sum(rated) / len(rated)
                return float(round(avg))  # round to nearest integer
        return None

    @property
    def rating_label(self):
        """Return the emoji label for the display rating."""
        r = self.display_rating
        if r is None:
            return None
        return RATING_LABELS.get(int(round(r)))

    @property
    def active_read(self):
        # If reads are already loaded in memory (eager-loaded), filter in Python
        if 'reads' in self.__dict__:
            for read in self.reads:
                if read.status == 'Reading':
                    return read
            return None
        # Otherwise do a targeted query to avoid loading the full reads collection
        from sqlalchemy.orm import object_session
        session = object_session(self)
        if session is not None:
            return session.query(Read).filter_by(book_id=self.id, status='Reading').first()
        for read in self.reads:
            if read.status == 'Reading':
                return read
        return None

    @property
    def ordered_bundle_children(self):
        """The books in this bundle in series order (unnumbered ones last, by
        title): the order they're read in, and the order an extractor file
        lists them in."""
        return sorted(self.bundle_children,
                      key=lambda c: (c.series_number is None, c.series_number or 0, c.title.lower()))

    @property
    def bundle_in_time(self):
        """Whether this is an audiobook bundle: one with a length. Its books
        are placed by the minute they start at, and its progress is in time.

        It's placed with the page machinery, fed minutes: N minutes into the
        bundle stands for N pages read, the length for the page count, and a
        book starting at minute S for one starting on page S + 1. BundleRange
        then needs nothing new."""
        return bool(self.audio_minutes) and bool(self.bundle_children)

    @property
    def bundle_total(self):
        """How long the bundle is in its own units: minutes or pages."""
        return self.audio_minutes if self.bundle_in_time else self.page_count

    def bundle_start_of(self, child):
        """Where one of this bundle's books starts, in the bundle's units (a
        start minute as its page, see bundle_in_time), or None if unplaced."""
        if self.bundle_in_time:
            return None if child.bundle_start_minute is None else child.bundle_start_minute + 1
        return child.bundle_start_page or None

    def bundle_position_for(self, unit, value, page_count=None):
        """Where an update entered as `value` in `unit` puts you in this
        bundle, in its units: minutes listened in an audiobook bundle, else
        the page (a percentage of `page_count`, or the bundle's own)."""
        if value is None:
            return None
        if self.bundle_in_time:
            return {'time': value, 'left': self.audio_minutes - value,
                    'percent': value / 100 * self.audio_minutes}.get(unit)
        if unit == 'page':
            return value
        pages = page_count or self.page_count
        return value / 100 * pages if unit == 'percent' and pages else None

    @property
    def bundle_ranges(self):
        """Where each book in this bundle sits in it, in order. Only books with
        a start are placed; none are without the bundle's page count (or, for
        an audiobook bundle, its length), and none that start past the end
        (the book form refuses that, but it's left out rather than given no
        pages)."""
        total = self.bundle_total
        if not total:
            return []
        starts = sorted(((self.bundle_start_of(c), c) for c in self.bundle_children
                         if self.bundle_start_of(c) is not None and self.bundle_start_of(c) <= total),
                        key=lambda pair: pair[0])
        return [BundleRange(child, start, starts[i + 1][0] - 1 if i + 1 < len(starts) else total)
                for i, (start, child) in enumerate(starts)]

    @property
    def latest_bundle_progress(self):
        return self.bundle_progress[-1] if self.bundle_progress else None

    @property
    def bundle_progress_unit(self):
        """The unit the next update on this bundle is entered in."""
        latest = self.latest_bundle_progress
        return self.unit_for(latest.unit) if latest else self.default_progress_unit

    @property
    def bundle_position(self):
        """Where in this bundle its latest progress update puts you (in its
        units, see bundle_in_time), or None."""
        latest = self.latest_bundle_progress
        return latest.bundle_position if latest else None

    def bundle_range_at(self, page):
        """The place of the book in this bundle that being at `page` puts you
        in, or None (front matter, or no start pages)."""
        if page is None:
            return None
        return next((r for r in self.bundle_ranges if r.contains(page)), None)

    @property
    def bundle_range(self):
        """This book's place in its bundle, or None if it hasn't one."""
        if self.parent is None or self.parent.bundle_start_of(self) is None:
            return None
        return next((r for r in self.parent.bundle_ranges if r.child is self), None)

    @property
    def progress_in_bundle(self):
        """How far through this book its bundle's latest progress update puts
        you, 0 to 1; None if that can't be told (not in a bundle, no start
        page, or nothing logged on the bundle)."""
        place = self.bundle_range
        position = self.parent.bundle_position if place else None
        return None if position is None else place.fraction_at(position)

    @property
    def is_audiobook(self):
        """Listened to rather than read: its format is Audiobook, or it has a
        length. Its length matters, not its page count."""
        return bool(self.audio_minutes) or bool(self.format and self.format.name == 'Audiobook')

    @property
    def measured_in_time(self):
        """Whether progress through this book is measured in time: it's an
        audiobook with a length. Its percentages are shown as a time, not a
        page, and listening isn't counted as pages read. A bundle's progress
        places its books by page, so a bundle never is."""
        return bool(self.audio_minutes) and not self.bundle_children

    @property
    def in_time(self):
        """Whether progress through this book is in time: an audiobook with a
        length, or an audiobook bundle."""
        return self.measured_in_time or self.bundle_in_time

    @property
    def default_progress_unit(self):
        """How progress is first entered: time for an audiobook with a length
        (players show the time), pages for a printed book or comic with a
        page count (they show page numbers), percent otherwise (e-readers
        show a percentage)."""
        if self.in_time:
            return 'time'
        if self.page_count and self.format and self.format.name in PAGE_FORMATS:
            return 'page'
        return 'percent'

    def unit_for(self, unit):
        """`unit` (the last update's, carried on to the next) if this book can
        still be logged in it, otherwise its usual unit: time needs a length,
        and a book in time isn't logged by page. A length can be added or
        removed after updates have been logged."""
        if (unit in TIME_UNITS and not self.in_time) or (unit == 'page' and self.in_time):
            return self.default_progress_unit
        return unit

    @property
    def author_names(self):
        return ', '.join([a.name for a in self.authors])


# A read is one of these; 'Reading' is the active one (at most one per book)
READ_STATUSES = ('Reading', 'Completed', 'Abandoned')


class Read(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    book_id = db.Column(db.Integer, db.ForeignKey('book.id'), nullable=False, index=True)
    start_date = db.Column(db.DateTime)
    finish_date = db.Column(db.DateTime)
    status = db.Column(db.String(20), nullable=False, default='Reading', index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    # Oldest first, so the last entry is where you are now
    progress = db.relationship('ReadingProgress', backref='read', lazy=True, cascade='all, delete-orphan',
                               order_by='[ReadingProgress.logged_at, ReadingProgress.id]')

    @property
    def latest_progress(self):
        return self.progress[-1] if self.progress else None

    @property
    def progress_unit(self):
        """The unit the next update is entered in: the same as the last one,
        or the book's usual one for a first update."""
        latest = self.latest_progress
        return self.book.unit_for(latest.unit) if latest else self.book.default_progress_unit


class BundleRange:
    """A book's pages within a bundle, first to last."""

    def __init__(self, child, first, last):
        self.child, self.first, self.last = child, first, last

    @property
    def length(self):
        return self.last - self.first + 1

    def contains(self, page):
        """Whether being at `page` of the bundle puts you in this book. A
        percentage gives a page between two whole ones, so this runs up to
        the next book's first page."""
        return self.first <= page < self.last + 1

    def fraction_at(self, page):
        """How far through this book being at `page` of the bundle puts you."""
        return min(max(page - self.first + 1, 0), self.length) / self.length

    def start_percent(self, total):
        """Where this book starts, as a percentage of the bundle."""
        return (self.first - 1) / total * 100


# How a progress entry was entered: 'time' is minutes into an audiobook,
# 'left' minutes still to go (what some players show)
PROGRESS_UNITS = ('percent', 'page', 'time', 'left')
TIME_UNITS = ('time', 'left')
# Formats that show page numbers rather than a percentage
PAGE_FORMATS = ('Hardcover', 'Paperback', 'Comic Archive')


class ReadingProgress(db.Model):
    """Where you were in a read at a point in time: a position ("at 37%",
    "at page 412"), not an amount read, so fixing or removing one entry never
    changes the others. Amounts read, pace and streaks come from neighbouring
    entries.

    The value is kept as it was entered. The other figure (the page for a
    percentage, the percentage for a page) is worked out when shown, so it
    follows a corrected page count, and a whole-number e-reader percentage
    isn't stored as an exact page.

    An entry belongs to a read, or (with no read) to a bundle: a bundle has no
    reads of its own, and its position is logged whichever of its books is
    being read, or none. How far through each book that puts you is worked
    out from the books' start pages, never stored."""
    id = db.Column(db.Integer, primary_key=True)
    read_id = db.Column(db.Integer, db.ForeignKey('read.id'), index=True)
    bundle_id = db.Column(db.Integer, db.ForeignKey('book.id'), index=True)
    logged_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    unit = db.Column(db.String(10), nullable=False)        # one of PROGRESS_UNITS
    value = db.Column(db.Float, nullable=False)
    note = db.Column(db.String(500))

    # Oldest first, as Read.progress
    bundle = db.relationship('Book', backref=db.backref(
        'bundle_progress', lazy=True, cascade='all, delete-orphan',
        order_by='[ReadingProgress.logged_at, ReadingProgress.id]'))

    @property
    def book(self):
        """The book (or bundle) the position is in."""
        return self.bundle if self.bundle_id is not None or self.read is None else self.read.book

    @property
    def entries(self):
        """Every entry in the same log as this one, oldest first."""
        return self.bundle.bundle_progress if self.read is None else self.read.progress

    @property
    def position_page(self):
        """The page this entry puts you at, as a number that can fall between
        pages (a percentage of the page count); None without a page count, or
        in an audiobook, with a length or without (its page count is the print
        edition's, and listening isn't pages read)."""
        if self.unit == 'page':
            return self.value
        if self.unit in TIME_UNITS or self.book.is_audiobook:
            return None
        pages = self.book.page_count
        return self.value / 100 * pages if pages else None

    @property
    def fraction(self):
        """How far through the book, 0 to 1; None for a page or time with no
        page count or length to measure it against."""
        if self.unit == 'percent':
            return self.value / 100
        whole = self.book.audio_minutes if self.unit in TIME_UNITS else self.book.page_count
        if not whole:
            return None
        if self.unit == 'left':
            return max(1 - self.value / whole, 0.0)
        return min(self.value / whole, 1.0)

    @property
    def minutes(self):
        """How far into an audiobook (or audiobook bundle) this entry puts
        you, in minutes; None unless it's measured in time."""
        if self.unit == 'time':
            return self.value
        fraction = self.fraction
        if fraction is None or not self.book.in_time:
            return None
        return fraction * self.book.audio_minutes

    @property
    def bundle_position(self):
        """For a bundle's update, where it puts you in the bundle, in the
        bundle's units (see Book.bundle_in_time); None otherwise."""
        if self.bundle is None:
            return None
        return self.bundle.bundle_position_for(self.unit, self.value)

    @property
    def percent(self):
        fraction = self.fraction
        return None if fraction is None else fraction * 100

    @property
    def page(self):
        position = self.position_page
        return None if position is None else round(position)

    @property
    def is_finished(self):
        fraction = self.fraction
        return fraction is not None and fraction >= 1


class ReadingQueue(db.Model):
    __tablename__ = 'reading_queue'
    id = db.Column(db.Integer, primary_key=True)
    position = db.Column(db.Integer, nullable=False)
    book_id = db.Column(db.Integer, db.ForeignKey('book.id'), nullable=False, index=True)
    added_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    book = db.relationship('Book', backref='queue_items')


class AuthorInfoSuggestion(db.Model):
    """A gender/pronoun suggestion found by the author info scan, awaiting
    review on the System page."""
    __tablename__ = 'author_info_suggestion'
    id = db.Column(db.Integer, primary_key=True)
    author_id = db.Column(db.Integer, db.ForeignKey('author.id'), nullable=False, unique=True)
    suggested_gender_id = db.Column(db.Integer, db.ForeignKey('author_gender.id'))
    suggested_pronouns = db.Column(db.String(50))
    evidence = db.Column(db.Text)
    source_url = db.Column(db.String(500))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    author = db.relationship('Author', backref=db.backref('info_suggestion', uselist=False))
    suggested_gender = db.relationship('AuthorGender')


class AppSetting(db.Model):
    """Key/value store for user-configurable settings that don't warrant a
    table of their own (e.g. the Pushover notification priority)."""
    __tablename__ = 'app_setting'
    key = db.Column(db.String(50), primary_key=True)
    value = db.Column(db.String(200))


def get_setting(key, default=None):
    """Read a setting, or `default` when unset. Requires an app context."""
    row = db.session.get(AppSetting, key)
    if row is None or row.value is None:
        return default
    return row.value


def set_setting(key, value):
    """Create or update a setting. Requires an app context."""
    row = db.session.get(AppSetting, key)
    if row is None:
        db.session.add(AppSetting(key=key, value=str(value)))
    else:
        row.value = str(value)
    db.session.commit()


class PriceWatch(db.Model):
    __tablename__ = 'price_watch'
    id = db.Column(db.Integer, primary_key=True)
    amazon_url = db.Column(db.String(500), nullable=False, unique=True)
    # The ASIN in amazon_url, set whenever amazon_url is (see _sync_asin). A
    # library book is the one being watched when its amazon_asin matches, on
    # whichever Amazon site either link is from.
    asin = db.Column(db.String(10))
    title = db.Column(db.String(300))
    cover_url = db.Column(db.String(500))
    initial_price = db.Column(db.Float)
    current_price = db.Column(db.Float)
    # The price you were last told about (or that a rise silently moved it to).
    # Drops are measured from here rather than from current_price, and it only
    # moves down once Pushover has accepted the alert — so a drop that couldn't
    # be sent is retried on the next check instead of being quietly absorbed.
    notified_price = db.Column(db.Float)
    currency = db.Column(db.String(10))
    last_checked_at = db.Column(db.DateTime)
    last_error = db.Column(db.String(300))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    @property
    def dropped(self):
        return self.current_price is not None and self.initial_price is not None and self.current_price < self.initial_price

    @property
    def drop_unnotified(self):
        """A drop has been seen but no alert for it has gone out yet."""
        return (self.current_price is not None and self.notified_price is not None
                and self.current_price < self.notified_price)


# The ASIN columns follow their Amazon link: every way of setting the link,
# the forms, a capture, a new price watch, updates the ASIN with it. Rows
# written with plain SQL (migrations, imports) get theirs from
# database.fill_amazon_asins.
@event.listens_for(Book.amazon_url, 'set')
def _sync_book_asin(book, value, oldvalue, initiator):
    book.amazon_asin = _amazon_asin(value)


@event.listens_for(Book.parent_id, 'set', active_history=True)
def _leave_bundle(book, value, oldvalue, initiator):
    """A book's start page (or minute) is a place in the bundle it was in; it
    means nothing in another bundle or none."""
    if oldvalue is not None and oldvalue is not NO_VALUE and oldvalue is not NEVER_SET and value != oldvalue:
        book.bundle_start_page = None
        book.bundle_start_minute = None


@event.listens_for(PriceWatch.amazon_url, 'set')
def _sync_watch_asin(watch, value, oldvalue, initiator):
    watch.asin = _amazon_asin(value)
