import logging
import re
import os
import html
from datetime import date, datetime, timedelta
from flask import Blueprint, current_app, render_template, request, redirect, url_for, flash, session, jsonify
from werkzeug.utils import secure_filename
from sqlalchemy.orm import joinedload, subqueryload
from models import (db, Book, Author, Read, ReadingProgress, ReadingQueue, BookFormat, Tag, Series,
                    SeriesRelease, PriceWatch, book_tags, NOT_SPECIFIED_FORMAT, READ_STATUSES,
                    PROGRESS_UNITS, TIME_UNITS)
from utils import (allowed_file, cover_file_path, days_between, finishes_before, form_link, format_duration,
                   parse_date, parse_date_time, parse_duration, parse_float, parse_id_list, validate_rating,
                   fetch_cover_image,
                   cover_image_extension, NotACoverImageError,
                   clean_external_url, generate_thumbnail, delete_thumbnail,
                   MAX_COVER_DOWNLOAD_BYTES)
import bundle_progress
from bundle_progress import start_of_day
import capture
from scrapers import (scrape_amazon, scrape_goodreads, search_amazon_for_book,
                      search_goodreads_for_book, book_page_parser, ScrapeBlockedError)

books_bp = Blueprint('books', __name__)

JOURNAL_MONTH = re.compile(r'\d{4}-\d{2}')

logger = logging.getLogger(__name__)

# A book with a release date stays on the dashboard this long after it comes
# out: one you were waiting on as a prompt to buy it (until you mark it owned),
# a pre-order as a prompt to read it (until you start it)
OUT_NOW_DAYS = 30


def dashboard_releases():
    """The dashboard's Releases list: books that came out in the last
    OUT_NOW_DAYS and still want something doing (bought, or started), newest
    first, then books not out yet (pre-orders and ones you're waiting on),
    soonest first. A dismissed book isn't listed."""
    today = date.today()
    books = (Book.query.options(subqueryload(Book.authors), subqueryload(Book.bundle_children))
             .filter(Book.release_date.isnot(None),
                     Book.release_dismissed_at.is_(None),
                     db.or_(Book.release_date > today,
                            db.and_(Book.release_date > today - timedelta(days=OUT_NOW_DAYS),
                                    db.or_(Book.owned.is_(False), ~Book.reads.any()))))
             .order_by(Book.release_date, Book.title)
             .all())
    out_now = [b for b in books if not b.is_unreleased]
    out_now.sort(key=lambda b: b.release_date, reverse=True)
    return out_now + [b for b in books if b.is_unreleased]


@books_bp.route('/', endpoint='dashboard')
def dashboard():
    if request.args.get('tab') == 'year':
        return dashboard_year()

    active_reads = Read.query.options(
        joinedload(Read.book).subqueryload(Book.authors),
        joinedload(Read.book).joinedload(Book.series),
        joinedload(Read.book).joinedload(Book.format),
        subqueryload(Read.progress),
        # A book in a bundle shows its progress through the bundle
        joinedload(Read.book).joinedload(Book.parent).subqueryload(Book.bundle_progress),
        joinedload(Read.book).joinedload(Book.parent).subqueryload(Book.bundle_children)
    ).filter_by(status='Reading').order_by(Read.start_date.desc()).all()
    total_books = Book.query.filter(Book.owned.is_(True)).count()
    not_owned_count = Book.query.filter(Book.owned.is_(False)).count()
    total_reads = Read.query.filter_by(status='Completed').count()
    recently_added = Book.query.options(
        subqueryload(Book.authors),
        subqueryload(Book.reads),
        subqueryload(Book.bundle_children)
    ).order_by(Book.date_added.desc()).limit(10).all()

    last_finished_sq = db.session.query(
        Read.book_id,
        db.func.max(Read.finish_date).label('last_finished')
    ).filter(Read.status == 'Completed', Read.finish_date.isnot(None)).group_by(Read.book_id).subquery()

    recently_read = Book.query.options(
        subqueryload(Book.authors)
    ).join(
        last_finished_sq, Book.id == last_finished_sq.c.book_id
    ).order_by(last_finished_sq.c.last_finished.desc()).limit(10).all()

    # Books spotted on monitored series pages that aren't in the library yet.
    # Kept out of "Recently Added", which is for books in the library.
    new_releases = (SeriesRelease.query
                    .filter(SeriesRelease.is_baseline.is_(False),
                            SeriesRelease.dismissed_at.is_(None),
                            SeriesRelease.book_id.is_(None))
                    .order_by(SeriesRelease.discovered_at.desc())
                    .limit(12).all())

    return render_template('dashboard.html',
                         tab='overview',
                         year=datetime.now().year,
                         new_releases=new_releases,
                         releases=dashboard_releases(),
                         today=date.today(),
                         active_reads=active_reads,
                         total_books=total_books,
                         not_owned_count=not_owned_count,
                         total_reads=total_reads,
                         recently_added=recently_added,
                         recently_read=recently_read)


def dashboard_year():
    """The dashboard's other tab: how this year has gone so far.

    The previous year is measured over the same number of elapsed days, so the
    comparisons don't hold a part-finished year up against a complete one.
    """
    from stats import year_reading_stats, days_elapsed_in_year

    year = datetime.now().year
    elapsed = days_elapsed_in_year()
    current = year_reading_stats(year, include_books=True)
    previous = year_reading_stats(year - 1, days_elapsed=elapsed)

    return render_template('dashboard.html',
                         tab='year',
                         year=year,
                         current=current,
                         previous=previous,
                         # The window's end is exclusive, so its last day is the one before
                         previous_to=previous['end'] - timedelta(days=1))


@books_bp.route('/books', endpoint='book_list')
def book_list():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 10, type=int)
    filter_status = request.args.get('filter', 'all')
    pages_filter = request.args.get('pages', '')
    # Constrain to valid options
    if per_page not in [10, 25, 50, 100]:
        per_page = 10
    if filter_status not in ['all', 'unread', 'read', 'bundle', 'not_owned', 'want']:
        filter_status = 'all'
    if pages_filter not in ['lt300', '300to499', '500plus', '']:
        pages_filter = ''

    # Build query based on filter
    base = Book.query.options(
        subqueryload(Book.authors),
        subqueryload(Book.reads),
        subqueryload(Book.queue_items),
        subqueryload(Book.bundle_children)
    )
    if filter_status == 'read':
        # Books with at least one completed read
        query = base.filter(
            Book.id.in_(
                db.session.query(Read.book_id).filter(Read.status == 'Completed')
            )
        )
    elif filter_status == 'unread':
        # Books with no completed reads
        query = base.filter(
            ~Book.id.in_(
                db.session.query(Read.book_id).filter(Read.status == 'Completed')
            )
        )
    elif filter_status == 'bundle':
        query = base.filter(Book.is_book_bundle == True)
    elif filter_status == 'not_owned':
        query = base.filter(Book.owned.is_(False))
    elif filter_status == 'want':
        query = base.filter(Book.want_to_read.is_(True))
    else:
        query = base

    if pages_filter == 'lt300':
        query = query.filter(Book.page_count.isnot(None), Book.page_count < 300)
    elif pages_filter == '300to499':
        query = query.filter(Book.page_count.isnot(None), Book.page_count >= 300, Book.page_count < 500)
    elif pages_filter == '500plus':
        query = query.filter(Book.page_count.isnot(None), Book.page_count >= 500)

    books = query.order_by(Book.date_added.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )
    return render_template('books/list.html', books=books, per_page=per_page, filter_status=filter_status, pages_filter=pages_filter)


@books_bp.route('/tags', endpoint='tag_browse')
def tag_browse():
    page = request.args.get('page', 1, type=int)
    per_page = 25

    tag_ids = parse_id_list(request.args.get('ids'))
    selected_tags = Tag.query.filter(Tag.id.in_(tag_ids)).order_by(Tag.name).all() if tag_ids else []

    books = None
    if selected_tags:
        query = Book.query.options(
            subqueryload(Book.authors),
            subqueryload(Book.reads),
            subqueryload(Book.bundle_children)
        )
        for tag in selected_tags:
            query = query.filter(Book.tags.any(Tag.id == tag.id))
        books = query.order_by(Book.title).paginate(page=page, per_page=per_page, error_out=False)

    # Only tags actually applied to at least one book are worth browsing here
    tag_counts = db.session.query(Tag, db.func.count(book_tags.c.book_id)) \
        .join(book_tags, Tag.id == book_tags.c.tag_id) \
        .group_by(Tag.id).order_by(Tag.name).all()

    return render_template('tags.html', tag_counts=tag_counts, selected_tags=selected_tags, books=books)


def _reading_history(book):
    """Reads for the book detail page, newest first, plus summary stats.

    A bundle has no reads of its own — its history is the union of its
    children's reads, each attributed back to the child it belongs to."""
    if book.bundle_children:
        pairs = [(r, child) for child in book.bundle_children for r in child.reads]
    else:
        pairs = [(r, None) for r in book.reads]

    # Number oldest-first so #1 is the earliest read, but display newest-first.
    # Reads with no start date can't be ordered, so they sort/number last.
    dated = sorted((p for p in pairs if p[0].start_date), key=lambda p: p[0].start_date)
    undated = [p for p in pairs if not p[0].start_date]
    numbered = [{'read': r, 'child': c, 'number': i}
                for i, (r, c) in enumerate(dated + undated, start=1)]
    entries = list(reversed(numbered[:len(dated)])) + numbered[len(dated):]

    completed = [r for r, _ in pairs if r.status == 'Completed']
    durations = [days_between(r.start_date, r.finish_date)
                 for r in completed if r.start_date and r.finish_date]
    starts = [r.start_date for r, _ in pairs if r.start_date]
    finishes = [r.finish_date for r in completed if r.finish_date]
    stats = {
        'total': len(pairs),
        'times_read': len(completed),
        'first_start': min(starts) if starts else None,
        'last_finish': max(finishes) if finishes else None,
        'avg_days': round(sum(durations) / len(durations)) if durations else None,
    }
    return entries, stats


@books_bp.route('/books/<int:id>', endpoint='book_detail')
def book_detail(id):
    book = db.get_or_404(Book, id)
    read_entries, read_stats = _reading_history(book)

    eager_opts = (
        subqueryload(Book.authors),
        subqueryload(Book.reads),
        subqueryload(Book.bundle_children)
    )

    # "More in Series" — other books in the same series, ordered as usual.
    # Also doubles as the exclusion set for "Similar Books" below, so a
    # series entry never shows up twice on the page.
    series_books = []
    exclude_ids = {book.id}
    if book.series_id:
        same_series = Book.query.filter(Book.series_id == book.series_id) \
            .options(*eager_opts).order_by(Book.series_number).all()
        exclude_ids = {b.id for b in same_series}
        series_books = [b for b in same_series if b.id != book.id]

    # "Similar Books" — ranked by how many tags they share with this book.
    similar_books = []
    tag_ids = [t.id for t in book.tags]
    if tag_ids:
        shared_count = db.func.count(book_tags.c.tag_id).label('shared_count')
        similar_books = db.session.query(Book, shared_count) \
            .join(book_tags, Book.id == book_tags.c.book_id) \
            .filter(book_tags.c.tag_id.in_(tag_ids), ~Book.id.in_(exclude_ids)) \
            .group_by(Book.id).order_by(shared_count.desc(), Book.title) \
            .options(*eager_opts).limit(20).all()

    price_watch = PriceWatch.query.filter_by(asin=book.amazon_asin).first() if book.amazon_asin else None

    return render_template('books/detail.html', book=book, now=datetime.now(),
                            price_watch=price_watch,
                            series_books=series_books, similar_books=similar_books,
                            read_entries=read_entries, read_stats=read_stats)


@books_bp.route('/books/new', methods=['GET', 'POST'], endpoint='book_new')
def book_new():
    if request.method == 'POST':
        return save_book(None)

    formats = BookFormat.query.all()

    # Pre-filled data from a page captured in the browser, an import, or a
    # parent_id query param. An import's prefill is taken from the session
    # either way, so one left by an unfinished import can't turn up later.
    session_prefill = session.pop('book_prefill', None)
    prefill = None
    if request.args.get('capture'):
        prefill = capture.collect(request.args.get('capture'))
        if prefill is None:
            flash('That captured page has expired. Capture it again to fill in the form.', 'warning')
    elif session_prefill:
        prefill = session_prefill
    if not prefill and request.args.get('parent_id'):
        prefill = {'parent_id': request.args.get('parent_id', type=int)}
    # ?owned=0 starts the form as a book you don't own (format Not Specified,
    # on the Want to Read list); ?queue=1 also queues it once saved.
    if request.args.get('owned') == '0':
        prefill = dict(prefill or {}, owned=False, want_to_read=True)
        # Nothing's been paid for a book you don't own, sale or not; Cost
        # keeps the full price
        prefill.pop('paid', None)
        if not prefill.get('format_id'):
            not_specified = BookFormat.query.filter_by(name=NOT_SPECIFIED_FORMAT).first()
            prefill['format_id'] = not_specified.id if not_specified else None
    add_to_queue = request.args.get('queue') == '1'

    # Resolve prefill tag IDs to Tag objects
    prefill_tags = []
    if prefill and prefill.get('tag_ids'):
        prefill_tags = Tag.query.filter(Tag.id.in_(prefill['tag_ids'])).all()

    # Resolve parent book for display if importing as bundle child
    prefill_parent = None
    if prefill and prefill.get('parent_id'):
        prefill_parent = db.session.get(Book, prefill['parent_id'])

    return render_template('books/form.html',
                         book=None,
                         editing=False,
                         formats=formats,
                         prefill=prefill,
                         prefill_tags=prefill_tags,
                         prefill_parent=prefill_parent,
                         add_to_queue=add_to_queue)


@books_bp.route('/books/bundle-child-search', endpoint='book_bundle_child_search')
def book_bundle_child_search():
    q = request.args.get('q', '').strip()
    exclude_str = request.args.get('exclude', '')
    exclude_ids = set(int(x) for x in exclude_str.split(',') if x.strip().isdecimal())
    bundle_id = request.args.get('bundle_id', type=int)
    if bundle_id:
        exclude_ids.add(bundle_id)

    if not q:
        return ''

    books = Book.query.options(subqueryload(Book.authors)).filter(Book.title.ilike(f'%{q}%')).order_by(Book.title).limit(20).all()
    results = [b for b in books if b.id not in exclude_ids]

    rows = []
    for b in results:
        author_str = f' — {html.escape(b.authors[0].name)}' if b.authors else ''
        rows.append(
            f'<div class="tag-search-item" data-book-id="{b.id}" data-book-title="{html.escape(b.title, quote=True)}">'
            f'{html.escape(b.title)}{author_str}</div>'
        )
    return '\n'.join(rows)


@books_bp.route('/books/import', methods=['POST'], endpoint='book_import')
def book_import():
    """Import a book's details from its Goodreads or Amazon page, for the Add
    Book form to open pre-filled.

    A POST, so it's covered by the cross-site check: it fetches a page and can
    create tags, which no other website should be able to make it do. And only
    for a Goodreads or Amazon book page link, so it can't be used to fetch
    anything else."""
    url = clean_external_url(request.form.get('url', '').strip())
    parent_id = request.form.get('parent_id', type=int)

    if not url:
        flash('Missing URL', 'error')
        return redirect(url_for('books.book_list'))

    scrapers = {
        'amazon': scrape_amazon,
        'goodreads': scrape_goodreads,
    }
    # The link decides which site it is, whichever was picked in the menu
    source, _ = book_page_parser(url)
    scraper = scrapers.get(source)
    if not scraper:
        flash('That isn\'t a link to a book\'s page on Goodreads or Amazon', 'error')
        return redirect(url_for('books.book_list'))

    try:
        book_data = scraper(url)
        if book_data:
            logger.info('Imported %r from %s for the Add Book form', book_data.get('title'), url)
            book_data = capture.build_prefill(book_data, create_tags=True)
            if parent_id:
                book_data['parent_id'] = parent_id
            session['book_prefill'] = book_data
            flash('Book data imported. Please review and save.', 'success')
        else:
            logger.warning('Importing from %s found no book details', url)
            flash('Could not extract book data from URL', 'warning')
    except ScrapeBlockedError as e:
        flash(str(e), 'error')
    except Exception as e:
        logger.warning('Importing %s from %s failed', source, url, exc_info=True)
        flash(f'Error importing book: {str(e)}', 'error')

    return redirect(url_for('books.book_new'))


@books_bp.route('/books/search-description', endpoint='search_description')
def search_description():
    """Search for a book by title/author and scrape its description."""
    title = request.args.get('title', '').strip()
    author = request.args.get('author', '').strip()
    if not title:
        return jsonify({'error': 'Book title is required'}), 400

    try:
        data = None
        book_url = None

        # Try Goodreads first — Amazon is frequently bot-blocked
        book_url = search_goodreads_for_book(title, author)
        if book_url:
            data = scrape_goodreads(book_url)

        # Fall back to Amazon if Goodreads didn't work
        if not (data and data.get('description')):
            amazon_url = search_amazon_for_book(title, author)
            if amazon_url:
                amazon_data = scrape_amazon(amazon_url)
                if amazon_data and amazon_data.get('description'):
                    return jsonify({'description': amazon_data['description'], 'source_url': amazon_url})

        if not book_url:
            return jsonify({'error': 'Could not find book on Goodreads or Amazon'}), 404

        if data and data.get('description'):
            return jsonify({'description': data['description'], 'source_url': book_url})
        else:
            return jsonify({'error': 'Found book but could not extract description', 'source_url': book_url}), 404

    except ScrapeBlockedError as e:
        return jsonify({'error': str(e)}), 503
    except Exception as e:
        logger.warning('Description search for %r failed', title, exc_info=True)
        return jsonify({'error': f'Failed to search: {str(e)}'}), 500


@books_bp.route('/books/<int:id>/edit', methods=['GET', 'POST'], endpoint='book_edit')
def book_edit(id):
    book = db.get_or_404(Book, id)
    if request.method == 'POST':
        return save_book(book)

    formats = BookFormat.query.all()
    return render_template('books/form.html',
                         book=book,
                         editing=True,
                         formats=formats,
                         bundle_id=book.id if book.is_book_bundle else None)


def _form_amount(field, label, errors):
    """A money or count field: blank is None; otherwise a finite number of
    zero or more, or an error is noted and None returned."""
    text = request.form.get(field, '').strip()
    if not text:
        return None
    value = parse_float(text)
    if value is None or value < 0:
        errors.append(f'{label} must be a number of zero or more, like 12.99')
        return None
    return value


def _book_form_errors(book, is_new):
    """Re-show the form with what was entered, and why it couldn't be saved,
    rather than sending you back to a blank or unchanged one. Nothing has been
    written: the caller rolls back once the page is rendered."""
    parent = db.session.get(Book, book.parent_id) if book.parent_id else None
    with db.session.no_autoflush:
        page = render_template('books/form.html',
                               book=book,
                               editing=not is_new,
                               formats=BookFormat.query.all(),
                               prefill=None,
                               prefill_parent=parent if is_new else None,
                               cover_url=request.form.get('cover_image_url', '').strip(),
                               add_to_queue=request.form.get('add_to_queue') == '1',
                               bundle_id=book.id if book.is_book_bundle and not is_new else None)
    db.session.rollback()
    return page, 400


def save_book(book):
    """Save a new or existing book.

    Every field is read and checked before anything is written. If something
    is wrong, the form comes back with your entries and the reasons, and the
    book is left as it was."""
    is_new = book is None
    if is_new:
        book = Book()
    errors, warnings = [], []

    # Nothing may be flushed while the book is half-filled (a query below
    # would otherwise write it as it stands)
    with db.session.no_autoflush:
        book.title = request.form.get('title', '').strip()
        if not book.title:
            errors.append('Title is required')

        format_id = request.form.get('format_id', type=int)
        if not format_id:
            errors.append('Format is required')

        # The date a book not out yet is released. Setting or changing it means
        # it hasn't come out, so it has to be after today; an existing date left
        # as it is can be in the past, once the book has been released.
        release_text = request.form.get('release_date', '').strip()
        release_date = parse_date(release_text)
        release_date = release_date.date() if release_date else None
        if release_text and release_date is None:
            errors.append('Release date isn\'t a valid date within the next two years')
        elif release_date != book.release_date:
            if release_date is not None and release_date <= date.today():
                errors.append('Release date must be after today: it\'s for a book that isn\'t out yet')
            else:
                book.release_date = release_date
                book.release_notified_at = None
                book.release_dismissed_at = None

        # A book that belongs to a bundle is bought and priced as part of its
        # parent, so form.html hides the purchase, price and bundle fields for one
        # (its has_parent). Those keys therefore never arrive for a child, and
        # assigning them anyway would blank the child's real values on every save
        # — silently destroying the price and purchase date of a book that had
        # them recorded before it was attached to the bundle.
        form_parent_id = request.form.get('parent_id', type=int)
        if form_parent_id is not None and not is_new and form_parent_id == book.id:
            errors.append('A book can\'t be part of its own bundle')
            form_parent_id = None
        has_parent = form_parent_id is not None or book.parent_id is not None
        was_owned = not is_new and book.owned

        book.subtitle = request.form.get('subtitle', '').strip() or None
        book.description = request.form.get('description', '').strip() or None
        page_count = _form_amount('page_count', 'Page count', errors)
        book.page_count = int(page_count) if page_count else None
        if (request.form.get('audio_hours') or '').strip() or (request.form.get('audio_mins') or '').strip():
            book.audio_minutes = parse_duration(request.form.get('audio_hours'), request.form.get('audio_mins'))
            if not book.audio_minutes:
                errors.append('An audiobook length is whole hours and minutes, more than 0')
        else:
            book.audio_minutes = None
        # A bundle can't end before the last of its books starts: that book
        # would have no pages (or minutes) at all
        if not is_new and book.bundle_children:
            last_page = max((c.bundle_start_page or 0 for c in book.bundle_children), default=0)
            if book.page_count and book.page_count < last_page:
                errors.append(f'A book in this bundle starts on page {last_page}, after the last page. '
                              'Change its start page first, or check the page count')
            starts = [c.bundle_start_minute for c in book.bundle_children if c.bundle_start_minute is not None]
            if book.audio_minutes and starts and book.audio_minutes <= max(starts):
                errors.append(f'A book in this bundle starts at {format_duration(max(starts))}, after the end. '
                              'Change its start time first, or check the length')
        book.format_id = format_id
        book.series_id = request.form.get('series_id', type=int) or None
        book.series = db.session.get(Series, book.series_id) if book.series_id else None
        book.series_number = _form_amount('series_number', 'Number in series', errors)
        if not has_parent:
            book.cost = _form_amount('cost', 'Cost', errors)
            book.paid = _form_amount('paid', 'Paid', errors)
            book.discounts = _form_amount('discounts', 'Discounts', errors)
            book.date_purchased = parse_date(request.form.get('date_purchased'))
            book.is_book_bundle = request.form.get('is_book_bundle') == 'on'
            book.bundled_books = request.form.get('bundled_books', '').strip() or None
        book.owned = request.form.get('owned') == 'on'
        book.want_to_read = request.form.get('want_to_read') == 'on'
        book.rating = validate_rating(parse_float(request.form.get('rating')))
        book.comment = request.form.get('comment', '').strip() or None
        book.goodreads_url = form_link(request.form, 'goodreads_url', 'Goodreads link', warnings)
        book.amazon_url = form_link(request.form, 'amazon_url', 'Amazon link', warnings)
        book.kobo_url = form_link(request.form, 'kobo_url', 'Kobo link', warnings)
        book.audible_url = form_link(request.form, 'audible_url', 'Audible link', warnings)

        author_ids = parse_id_list(','.join(request.form.getlist('authors')))
        book.authors = Author.query.filter(Author.id.in_(author_ids)).all() if author_ids else []
        tag_ids = parse_id_list(','.join(request.form.getlist('tags')))
        book.tags = Tag.query.filter(Tag.id.in_(tag_ids)).all() if tag_ids else []

        # Set parent_id if provided in form (e.g. from import flow)
        if form_parent_id is not None:
            book.parent_id = form_parent_id

    # The cover being replaced, if a new one is saved below; its file goes
    # once the save is committed
    previous_cover = book.cover_image

    if errors:
        for message in errors + warnings:
            flash(message, 'error' if message in errors else 'warning')
        return _book_form_errors(book, is_new)
    for message in warnings:
        flash(message, 'warning')

    # Bought (ticked Owned here rather than with Mark as Owned), so there's no
    # longer a price to wait on
    stopped_watching = 0
    if book.owned and not was_owned and book.amazon_url:
        stopped_watching = _stop_price_watch(book)

    # Handle cover image upload (file takes priority over URL)
    if 'cover_image' in request.files:
        file = request.files['cover_image']
        if file and file.filename and allowed_file(file.filename):
            # The global MAX_CONTENT_LENGTH is sized for import zips, so cover
            # uploads need their own cap (mirrors the URL-fetch limit).
            file.stream.seek(0, os.SEEK_END)
            upload_size = file.stream.tell()
            file.stream.seek(0)
            if upload_size > MAX_COVER_DOWNLOAD_BYTES:
                flash('Cover image is too large (over 10MB) — it was not saved', 'warning')
            else:
                content = file.read()
                try:
                    # The extension comes from what the file really is, so a
                    # PNG named .jpg is saved as .png, and a file that isn't
                    # an image at all isn't saved.
                    ext = cover_image_extension(content)
                except NotACoverImageError as e:
                    logger.warning('Cover upload %r for %r refused: %s', file.filename, book.title, e)
                    flash(f'Cover image not saved: {e}', 'warning')
                else:
                    # secure_filename() strips non-ASCII, so "封面.jpg" reduces
                    # to "jpg"; with no name left, call it "cover".
                    base = os.path.splitext(secure_filename(file.filename))[0] or 'cover'
                    # Add timestamp to avoid conflicts
                    filename = f"{base}_{int(datetime.now().timestamp())}{ext}"
                    with open(os.path.join(current_app.config['UPLOAD_FOLDER'], filename), 'wb') as f:
                        f.write(content)
                    generate_thumbnail(current_app.config['UPLOAD_FOLDER'], filename)
                    book.cover_image = filename

    # Handle cover image URL (only if no file uploaded)
    cover_url = request.form.get('cover_image_url', '').strip()
    if cover_url and not (request.files.get('cover_image') and request.files['cover_image'].filename):
        try:
            content, content_type = fetch_cover_image(cover_url)
            ext = cover_image_extension(content, content_type, from_link=True)

            # Generate filename from book title
            safe_title = secure_filename(book.title[:50])
            filename = f"{safe_title}_{int(datetime.now().timestamp())}{ext}"

            # Save the image
            filepath = os.path.join(current_app.config['UPLOAD_FOLDER'], filename)
            with open(filepath, 'wb') as f:
                f.write(content)
            generate_thumbnail(current_app.config['UPLOAD_FOLDER'], filename)
            book.cover_image = filename
        except NotACoverImageError as e:
            logger.warning('Cover for %r from %s refused: %s', book.title, cover_url, e)
            flash(f'Cover image not saved: {e}', 'warning')
        except Exception as e:
            logger.warning('Downloading the cover for %r from %s failed', book.title, cover_url, exc_info=True)
            flash(f'Could not download cover image: {str(e)}', 'warning')

    if is_new:
        db.session.add(book)
    db.session.flush()  # ensure book.id is available for new books

    # Sync bundle children
    if book.is_book_bundle:
        submitted_ids = set(parse_id_list(','.join(request.form.getlist('bundle_children')))) - {book.id}
        for child in list(book.bundle_children):
            if child.id not in submitted_ids:
                child.parent_id = None
        existing_ids = {c.id for c in book.bundle_children}
        for child_id in submitted_ids - existing_ids:
            child = db.session.get(Book, child_id)
            if child:
                child.parent_id = book.id
    else:
        # If no longer a bundle, detach all children
        for child in list(book.bundle_children):
            child.parent_id = None

    if is_new and request.form.get('add_to_queue') == '1':
        max_pos = db.session.query(db.func.max(ReadingQueue.position)).scalar()
        db.session.add(ReadingQueue(book_id=book.id, position=1 if max_pos is None else max_pos + 1))

    db.session.commit()
    if previous_cover and book.cover_image != previous_cover:
        _remove_cover_file(previous_cover)
    logger.info('%s book %d %r%s', 'Added' if is_new else 'Updated', book.id, book.title,
                ' and removed its price watch' if stopped_watching else '')
    flash('Book saved successfully' + (' and its price watch removed' if stopped_watching else ''), 'success')

    return redirect(url_for('books.book_detail', id=book.id))


def _remove_cover_file(name):
    """Delete a cover file and its thumbnail, unless another book still uses
    it (no two should, but a cover is cheap to keep and costly to lose)."""
    if Book.query.filter_by(cover_image=name).first():
        return
    folder = current_app.config['UPLOAD_FOLDER']
    path = cover_file_path(folder, name)
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
        delete_thumbnail(folder, name)
    except OSError:
        logger.warning('Could not remove the replaced cover %s', name, exc_info=True)


@books_bp.route('/books/<int:id>/rate', methods=['POST'], endpoint='book_rate')
def book_rate(id):
    book = db.get_or_404(Book, id)
    rating = validate_rating(parse_float(request.form.get('rating')))
    book.rating = rating
    db.session.commit()
    return redirect(url_for('books.book_detail', id=id))


def _stop_price_watch(book):
    """Remove any price watch on the book's Amazon ASIN, from whichever
    Amazon site; returns how many were removed. The caller commits."""
    if not book.amazon_asin:
        return 0
    watches = PriceWatch.query.filter_by(asin=book.amazon_asin).all()
    for watch in watches:
        db.session.delete(watch)
    return len(watches)


@books_bp.route('/books/<int:id>/mark-owned', methods=['POST'], endpoint='book_mark_owned')
def book_mark_owned(id):
    """You've bought a book you didn't own. Purchase date defaults to today;
    the edit form follows so the price paid and real format can be filled in."""
    book = db.get_or_404(Book, id)
    book.owned = True
    if not book.date_purchased:
        book.date_purchased = datetime.combine(datetime.now().date(), datetime.min.time())
    # Bought, so there's no longer a price to wait on
    stopped_watching = _stop_price_watch(book)
    db.session.commit()
    logger.info('Marked book %d %r as owned%s', id, book.title,
                ' and removed its price watch' if stopped_watching else '')
    flash(f'"{book.title}" marked as owned{" and its price watch removed" if stopped_watching else ""}. '
          f'Fill in what you paid and its format.', 'success')
    return redirect(url_for('books.book_edit', id=id))


@books_bp.route('/books/<int:id>/dismiss-release', methods=['POST'], endpoint='book_dismiss_release')
def book_dismiss_release(id):
    """Take a book off the dashboard's Releases list, and stop its release
    notification if it isn't out yet. Its release date stays, as a record;
    giving it a new date on the edit form puts it back."""
    book = db.get_or_404(Book, id)
    book.release_dismissed_at = datetime.now()
    db.session.commit()
    logger.info('Dismissed release of book %d %r', id, book.title)
    flash(f'Dismissed "{book.title}" from Releases', 'success')
    return redirect(url_for('books.dashboard'))


@books_bp.route('/books/<int:id>/want', methods=['POST'], endpoint='book_toggle_want')
def book_toggle_want(id):
    book = db.get_or_404(Book, id)
    book.want_to_read = not book.want_to_read
    db.session.commit()
    # From the To Be Read page's Want to Read list: the book has just left
    # the list, so its row is swapped out for nothing.
    if request.headers.get('HX-Request'):
        return ''
    return redirect(url_for('books.book_detail', id=id))


@books_bp.route('/books/<int:id>/delete', methods=['DELETE', 'POST'], endpoint='book_delete')
def book_delete(id):
    book = db.get_or_404(Book, id)

    # Delete cover image file if it exists
    cover_path = cover_file_path(current_app.config['UPLOAD_FOLDER'], book.cover_image)
    if cover_path:
        if os.path.exists(cover_path):
            os.remove(cover_path)
        delete_thumbnail(current_app.config['UPLOAD_FOLDER'], book.cover_image)

    # Detach bundle children before deletion
    for child in list(book.bundle_children):
        child.parent_id = None

    # Delete associated reads (and their progress logs, and a bundle's own
    # log) and reading queue entries. Bulk deletes skip the relationship
    # cascade, so the logs go first.
    ReadingProgress.query.filter(
        ReadingProgress.read_id.in_(db.session.query(Read.id).filter_by(book_id=id))
        | (ReadingProgress.bundle_id == id)
    ).delete(synchronize_session=False)
    Read.query.filter_by(book_id=id).delete()
    ReadingQueue.query.filter_by(book_id=id).delete()
    # Unlink any monitored-series release that pointed at this book. SQLite
    # doesn't enforce the foreign key, so leaving it would keep a non-null
    # book_id referring to nothing — and since the dashboard treats a linked
    # release as "already owned", the entry would be hidden forever despite
    # the book being gone. Unlinking puts it back on the list.
    SeriesRelease.query.filter_by(book_id=id).update({'book_id': None})
    title = book.title
    db.session.delete(book)
    db.session.commit()
    logger.info('Deleted book %d %r', id, title)
    flash('Book deleted successfully', 'success')

    if request.headers.get('HX-Request'):
        return '', 200, {'HX-Redirect': url_for('books.book_list')}
    return redirect(url_for('books.book_list'))


def _active_tab():
    """Which book-detail tab the request came from, so the redirect afterwards
    lands back on it. Absent for actions fired from the always-visible hero."""
    return request.form.get('tab') or request.args.get('tab') or None


def _read_started(book):
    """Starting a read takes the book off the queue and the Want to Read list."""
    ReadingQueue.query.filter_by(book_id=book.id).delete()
    book.want_to_read = False


@books_bp.route('/books/<int:book_id>/reads', methods=['POST'], endpoint='read_add')
def read_add(book_id):
    book = db.get_or_404(Book, book_id)
    tab = _active_tab()

    if book.bundle_children:
        # A bundle's reading history is its children's; a read on the parent
        # would be invisible in _reading_history and unreachable from the UI.
        flash('Record the read against a book in the bundle, not the bundle itself', 'error')
        return redirect(url_for('books.book_detail', id=book_id, tab=tab))

    status = request.form.get('status', 'Reading')
    if status not in READ_STATUSES:
        flash('A read is Reading, Completed or Abandoned', 'error')
        return redirect(url_for('books.book_detail', id=book_id, tab=tab))

    # Check for active read
    if status == 'Reading' and book.active_read:
        flash('This book already has an active read', 'error')
        return redirect(url_for('books.book_detail', id=book_id, tab=tab))

    # The Start Reading buttons start it now, to the minute, as Mark Complete
    # finishes it (the time is taken here, not when the page was drawn)
    if request.form.get('start_now') == '1':
        start_date = datetime.now().replace(second=0, microsecond=0)
    else:
        start_date = parse_date_time(request.form.get('start_date'), request.form.get('start_date_time'))
    finish_date = parse_date_time(request.form.get('finish_date'), request.form.get('finish_date_time'))
    if finishes_before(start_date, finish_date):
        flash('Finish date cannot be before the start date', 'error')
        return redirect(url_for('books.book_detail', id=book_id, tab=tab))

    read = Read(
        book_id=book_id,
        start_date=start_date,
        finish_date=finish_date,
        status=status
    )
    db.session.add(read)

    if status == 'Reading':
        _read_started(book)

    db.session.commit()
    flash('Read added successfully', 'success')

    return redirect(url_for('books.book_detail', id=book_id, tab=tab))


@books_bp.route('/reads/<int:id>', methods=['POST'], endpoint='read_update')
def read_update(id):
    read = db.get_or_404(Read, id)
    tab = _active_tab()

    new_status = request.form.get('status', read.status)
    if new_status not in READ_STATUSES:
        flash('A read is Reading, Completed or Abandoned', 'error')
        return redirect(url_for('books.book_detail', id=read.book_id, tab=tab))
    # Check for active read if changing to Reading
    if new_status == 'Reading' and read.status != 'Reading':
        if read.book.active_read:
            flash('This book already has an active read', 'error')
            return redirect(url_for('books.book_detail', id=read.book_id, tab=tab))

    start_date = parse_date_time(request.form.get('start_date'), request.form.get('start_date_time'),
                                 keep=read.start_date)
    finish_date = parse_date_time(request.form.get('finish_date'), request.form.get('finish_date_time'),
                                  keep=read.finish_date)
    if finishes_before(start_date, finish_date):
        flash('Finish date cannot be before the start date', 'error')
        return redirect(url_for('books.book_detail', id=read.book_id, tab=tab))

    if new_status == 'Reading' and read.status != 'Reading':
        read.book.want_to_read = False
    read.start_date = start_date
    read.finish_date = finish_date
    read.status = new_status
    db.session.commit()
    flash('Read updated successfully', 'success')
    return redirect(url_for('books.book_detail', id=read.book_id, tab=tab))


@books_bp.route('/reads/<int:id>/delete', methods=['DELETE', 'POST'], endpoint='read_delete')
def read_delete(id):
    read = db.get_or_404(Read, id)
    book_id = read.book_id
    tab = _active_tab()
    db.session.delete(read)
    db.session.commit()
    flash('Read deleted successfully', 'success')

    target = url_for('books.book_detail', id=book_id, tab=tab)
    if request.headers.get('HX-Request'):
        return '', 200, {'HX-Redirect': target}
    return redirect(target)


@books_bp.route('/reads/<int:id>/complete', methods=['POST'], endpoint='read_complete')
def read_complete(id):
    read = db.get_or_404(Read, id)
    read.status = 'Completed'
    read.finish_date = datetime.now()
    db.session.commit()
    flash('Read marked as completed!', 'success')
    return redirect(url_for('books.book_detail', id=read.book_id, tab=_active_tab()))


@books_bp.route('/reads/<int:id>/abandon', methods=['POST'], endpoint='read_abandon')
def read_abandon(id):
    read = db.get_or_404(Read, id)
    read.status = 'Abandoned'
    read.finish_date = datetime.now()
    db.session.commit()
    flash('Read marked as abandoned', 'success')
    return redirect(url_for('books.book_detail', id=read.book_id, tab=_active_tab()))


# Reading progress: a log of where you are in a read, or in a bundle. See
# ReadingProgress, and bundle_progress for what an update on a bundle can do
# to the reads of the books in it.

def _parse_logged_at(text):
    """A date and time from a datetime-local input, or None."""
    for fmt in ('%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    return None


def _progress_from_form(form, book, read, entry=None):
    """A progress entry's fields from a submitted form, checked.

    `book` is the book (or bundle) the position is in. `read` is the read the
    entry belongs to, or None for a bundle's entry or one that is to start a
    read; `entry` is the entry being edited, whose values stand in for
    anything the form leaves out. Returns (fields, page_count, errors), where
    page_count is a page count entered for a book that had none, to be saved
    along with the entry."""
    errors = []
    if entry:
        default_unit = entry.unit
    elif read:
        default_unit = read.progress_unit
    else:
        default_unit = book.bundle_progress_unit if book.bundle_children else book.default_progress_unit
    unit = form.get('unit') or default_unit
    if unit not in PROGRESS_UNITS:
        return None, None, ['Progress is entered as a percentage, a page number or a time']
    if unit in TIME_UNITS and not book.in_time:
        if book.bundle_children:
            return None, None, ["Logging a bundle by time needs its length. Add it on the bundle's Edit page"]
        return None, None, ["Logging by time needs the audiobook's length. Add it on the book's Edit page"]
    if unit == 'page' and book.in_time:
        return None, None, ['An audiobook is logged by time or percentage']

    page_count = book.page_count
    new_page_count = None
    if not page_count and (form.get('page_count') or '').strip():
        number = parse_float(form.get('page_count').strip())
        if number is None or number < 1 or number != int(number):
            errors.append('The number of pages in the book has to be a whole number')
        else:
            page_count = new_page_count = int(number)

    if unit in TIME_UNITS:
        value = parse_duration(form.get('hours'), form.get('minutes'))
    else:
        value = parse_float((form.get('value') or '').strip().rstrip('%').strip())
    if value is None or value < 0:
        errors.append('Enter where you are as ' + {'percent': 'a percentage', 'page': 'a page number',
                                                    'time': 'hours and minutes',
                                                    'left': 'the hours and minutes left'}[unit])
    elif unit in TIME_UNITS and value > book.audio_minutes:
        errors.append(f"The audiobook is {format_duration(book.audio_minutes)} long. "
                      f"If that's wrong, correct its length")
    elif unit == 'percent' and value > 100:
        errors.append("A percentage can't be more than 100")
    elif unit == 'page':
        if value != int(value):
            errors.append('A page number is a whole number')
        elif not page_count:
            errors.append('Logging by page needs the number of pages in the book')
        elif value > page_count:
            errors.append(f"The book has {page_count} pages. If that's wrong, correct its page count")

    now = datetime.now()
    logged_at = entry.logged_at if entry else now
    text = (form.get('logged_at') or '').strip()
    if text:
        logged_at = _parse_logged_at(text)
        if logged_at is None or logged_at.year < 1900:
            errors.append("That isn't a real date and time")
            logged_at = None
    if logged_at is not None:
        if logged_at > now + timedelta(minutes=1):
            errors.append("The date and time can't be in the future")
        elif read is not None and read.start_date and logged_at.date() < read.start_date.date():
            errors.append(f"That's before this read started ({read.start_date:%-d %b %Y}). "
                          f"If its start date is wrong, edit the read first")
        elif read is not None and read.finish_date and logged_at.date() > read.finish_date.date():
            errors.append(f"That's after this read finished ({read.finish_date:%-d %b %Y}). "
                          f"If its finish date is wrong, edit the read first")

    note = (form.get('note') or '').strip()[:500] or None
    fields = {'unit': unit, 'value': value, 'logged_at': logged_at, 'note': note}
    return fields, new_page_count, errors


def _progress_back(book_id):
    """Where to go after saving, fixing or deleting a progress update: the
    Journal month it was done from (journal=YYYY-MM), or the book's page."""
    month = request.values.get('journal', '')
    if JOURNAL_MONTH.fullmatch(month):
        return url_for('journal.journal', month=month)
    return url_for('books.book_detail', id=book_id, tab=_active_tab())


def _position_label(entry):
    if entry.unit == 'time':
        return format_duration(entry.value)
    if entry.unit == 'left':
        return f'{format_duration(entry.value)} left'
    return f'{entry.value:g}%' if entry.unit == 'percent' else f'page {entry.page}'


def _behind_notice(entry):
    """A word when an entry puts you further back than the one before it.
    It's saved anyway, as going back happens, but it may be a typo."""
    entries = entry.entries
    index = entries.index(entry)
    if index == 0:
        return None
    before = entries[index - 1]
    if before.fraction is not None and entry.fraction is not None and entry.fraction < before.fraction:
        return (f"That's behind the update before it ({_position_label(before)}). "
                f"It's saved, in case you went back")
    return None


@books_bp.route('/books/<int:book_id>/progress', methods=['POST'], endpoint='progress_add')
def progress_add(book_id):
    """Log where you are in a book, on its active read. With start=1 and no
    active read, a read is started first, dated the day of the entry. On a
    bundle, the update is logged on the bundle (see _bundle_progress_add)."""
    book = db.get_or_404(Book, book_id)
    if book.bundle_children:
        return _bundle_progress_add(book)
    from_dashboard = request.form.get('source') == 'dashboard'
    htmx = bool(request.headers.get('HX-Request'))
    back = url_for('books.dashboard') if from_dashboard else _progress_back(book_id)
    read = book.active_read

    def refused(errors):
        # The dashboard's quick update shows what's wrong in place, keeping
        # the card (and how far the row is scrolled) where it was
        if htmx and read is not None:
            return render_template('books/_read_progress.html', read=read, source='dashboard', errors=errors)
        for error in errors:
            flash(error, 'error')
        return redirect(back)

    wanted = request.form.get('read_id', type=int)
    if wanted is not None and (read is None or read.id != wanted):
        # Finished (or replaced) in another tab since this page was loaded
        flash("That read isn't the current one any more, so the progress wasn't saved", 'error')
        if htmx:
            return '', 200, {'HX-Refresh': 'true'}
        return redirect(back)
    if read is None and request.form.get('start') != '1':
        return refused(["This book isn't being read. Start a read to log progress"])

    fields, page_count, errors = _progress_from_form(request.form, book, read)
    if errors:
        return refused(errors)

    if page_count:
        book.page_count = page_count
    started = read is None
    if started:
        read = Read(book=book, status='Reading', start_date=fields['logged_at'])
        db.session.add(read)
        _read_started(book)
    entry = ReadingProgress(read=read, **fields)
    db.session.add(entry)
    db.session.commit()
    notice = _behind_notice(entry)

    if htmx:
        return render_template('books/_read_progress.html', read=read, source='dashboard', notice=notice)
    flash(f'Started reading, at {_position_label(entry)}' if started
          else f'Progress saved: {_position_label(entry)}', 'success')
    if notice:
        flash(notice, 'warning')
    return redirect(back)


def _bundle_progress_add(bundle):
    """Log where you are in a bundle.

    If the update moves you past the end of a book, into one, or over one,
    you're asked first (bundle_progress.questions): the form comes back with
    the questions and the update in hidden fields, and is sent again with
    confirmed=1 and the boxes you left ticked. The reads are then changed to
    match and the update saved.

    From a dashboard card (one of the bundle's books being read) it all
    happens in the card; `read_id` is that card's read. From one of its
    books' pages (`back_book`), it goes back to that page."""
    from_dashboard = request.form.get('source') == 'dashboard'
    htmx = bool(request.headers.get('HX-Request'))
    back_book = request.form.get('back_book', type=int)
    if back_book not in {child.id for child in bundle.bundle_children}:
        back_book = None
    back = url_for('books.dashboard') if from_dashboard else _progress_back(back_book or bundle.id)
    card_read = db.session.get(Read, request.form.get('read_id', type=int) or 0) if from_dashboard else None
    if card_read is not None and card_read.status != 'Reading':
        card_read = None
    if htmx and card_read is None:
        flash("That read isn't the current one any more, so the progress wasn't saved", 'error')
        return '', 200, {'HX-Refresh': 'true'}

    fields, page_count, errors = _progress_from_form(request.form, bundle, None)
    if errors:
        if htmx:
            return render_template('books/_read_progress.html', read=card_read, source='dashboard', errors=errors)
        for error in errors:
            flash(error, 'error')
        return redirect(back)

    position = bundle.bundle_position_for(fields['unit'], fields['value'], page_count)
    asked = bundle_progress.questions(bundle, position, fields['unit'], fields['logged_at'])
    if asked and request.form.get('confirmed') != '1':
        view = dict(bundle=bundle, questions=asked, form=request.form, fields=fields,
                    card_read=card_read, source=request.form.get('source'))
        if htmx:
            return render_template('books/_bundle_confirm.html', **view)
        return render_template('books/bundle_confirm.html', **view)

    if page_count:
        bundle.page_count = page_count
    entry = ReadingProgress(bundle=bundle, **fields)
    db.session.add(entry)
    changed = []
    for question in asked:
        if not request.form.get(question.key):
            continue
        child = question.child
        if question.kind == 'complete':
            question.read.status = 'Completed'
            question.read.finish_date = fields['logged_at']
            changed.append(f'finished {child.title}')
        elif question.kind == 'skipped':
            db.session.add(Read(book=child, status='Completed', start_date=start_of_day(question.since),
                                finish_date=fields['logged_at']))
            changed.append(f'read {child.title}')
        else:
            db.session.add(Read(book=child, status='Reading', start_date=fields['logged_at']))
            _read_started(child)
            changed.append(f'started {child.title}')
    db.session.commit()
    notice = _behind_notice(entry)

    message = f'Progress saved: {_position_label(entry)}'
    if changed:
        message += '. You ' + ', '.join(changed)
    if htmx and not changed:
        return render_template('books/_read_progress.html', read=card_read, source='dashboard', notice=notice)
    flash(message, 'success')
    if notice:
        flash(notice, 'warning')
    if htmx:
        # Changing which books are being read changes the dashboard's cards
        return '', 200, {'HX-Refresh': 'true'}
    return redirect(back)


@books_bp.route('/reads/<int:id>/progress', endpoint='progress_block')
def progress_block(id):
    """A dashboard card's progress block, as it is now: what Cancel puts back
    in place of the questions an update on a bundle asks."""
    read = db.get_or_404(Read, id)
    return render_template('books/_read_progress.html', read=read, source='dashboard')


@books_bp.route('/progress/<int:id>', methods=['POST'], endpoint='progress_update')
def progress_update(id):
    """Fix an entry. Its read's dates and status are left as they are, and on
    a bundle nothing is asked: fixing the log never rewrites reads."""
    entry = db.get_or_404(ReadingProgress, id)
    book = entry.book
    back = _progress_back(book.id)
    fields, page_count, errors = _progress_from_form(request.form, book, entry.read, entry=entry)
    if errors:
        for error in errors:
            flash(error, 'error')
        return redirect(back)
    if page_count:
        book.page_count = page_count
    for name, value in fields.items():
        setattr(entry, name, value)
    db.session.commit()
    flash('Progress update saved', 'success')
    notice = _behind_notice(entry)
    if notice:
        flash(notice, 'warning')
    return redirect(back)


@books_bp.route('/progress/<int:id>/delete', methods=['DELETE', 'POST'], endpoint='progress_delete')
def progress_delete(id):
    entry = db.get_or_404(ReadingProgress, id)
    book_id = entry.book.id
    db.session.delete(entry)
    db.session.commit()
    flash('Progress update deleted', 'success')
    target = _progress_back(book_id)
    if request.headers.get('HX-Request'):
        return '', 200, {'HX-Redirect': target}
    return redirect(target)


@books_bp.route('/books/<int:id>/bundle-start-times', methods=['POST'], endpoint='bundle_start_times')
def bundle_start_times(id):
    """Save the time each book in an audiobook bundle starts at, and the
    bundle's length they're measured against (see Book.bundle_in_time)."""
    bundle = db.get_or_404(Book, id)
    back = url_for('books.book_detail', id=id)
    errors = []

    def entered(prefix):
        """(text was entered, minutes or None) for a pair of boxes."""
        hours, mins = request.form.get(f'{prefix}_hours'), request.form.get(f'{prefix}_mins')
        return bool((hours or '').strip() or (mins or '').strip()), parse_duration(hours, mins)

    total = bundle.audio_minutes
    typed, length = entered('length')
    if typed:
        if not length:
            errors.append("The bundle's length is whole hours and minutes, more than 0")
        else:
            total = length

    starts = {}
    for child in bundle.bundle_children:
        typed, start = entered(f'start_{child.id}')
        if not typed:
            starts[child] = None
        elif start is None:
            errors.append(f'The start of {child.title} is whole hours and minutes')
        elif not total:
            errors.append("Start times need the bundle's length")
        elif start >= total:
            errors.append(f'{child.title} starts after the end of the bundle ({format_duration(total)})')
        else:
            starts[child] = start
    used = [start for start in starts.values() if start is not None]
    if len(used) != len(set(used)):
        errors.append('Two books start at the same time')
    if errors:
        for error in errors:
            flash(error, 'error')
        return redirect(back)

    bundle.audio_minutes = total
    for child, start in starts.items():
        child.bundle_start_minute = start
    db.session.commit()
    flash('Start times saved', 'success')
    return redirect(back)


@books_bp.route('/books/<int:id>/bundle-start-pages', methods=['POST'], endpoint='bundle_start_pages')
def bundle_start_pages(id):
    """Save the page of the bundle each of its books starts on, and the
    bundle's page count they're measured against."""
    bundle = db.get_or_404(Book, id)
    back = url_for('books.book_detail', id=id)
    errors = []

    total = bundle.page_count
    text = (request.form.get('page_count') or '').strip()
    if text:
        number = parse_float(text)
        if number is None or number < 1 or number != int(number):
            errors.append("The bundle's page count has to be a whole number of pages")
        else:
            total = int(number)

    starts = {}
    for child in bundle.bundle_children:
        text = (request.form.get(f'start_{child.id}') or '').strip()
        if not text:
            starts[child] = None
            continue
        number = parse_float(text)
        if number is None or number < 1 or number != int(number):
            errors.append(f'The start page of {child.title} has to be a whole page number')
        elif not total:
            errors.append("Start pages need the bundle's page count")
        elif number > total:
            errors.append(f'{child.title} starts after the last page of the bundle ({total})')
        else:
            starts[child] = int(number)
    used = [page for page in starts.values() if page is not None]
    if len(used) != len(set(used)):
        errors.append('Two books start on the same page')
    if errors:
        for error in errors:
            flash(error, 'error')
        return redirect(back)

    bundle.page_count = total
    for child, page in starts.items():
        child.bundle_start_page = page
    db.session.commit()
    flash('Start pages saved', 'success')
    return redirect(back)
