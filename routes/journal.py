"""The Journal: reading activity across every book in date order, a month at
a time. Progress updates (on books and bundles) with how far each moved on
from the one before it, and reads started, finished and abandoned.

The book page's Reading History shows one book's log; this shows what was
read when, so a missed or wrong update is easy to spot and fix.
"""
import re
from datetime import date, datetime, time

from flask import Blueprint, render_template, request
from sqlalchemy.orm import joinedload, subqueryload

from models import db, Book, Read, ReadingProgress
from utils import format_duration

journal_bp = Blueprint('journal', __name__)

MONTH = re.compile(r'(\d{4})-(\d{2})')


def month_start(text):
    """The first moment of the month named YYYY-MM, or of this month."""
    match = MONTH.fullmatch(text or '')
    if match and 1900 <= int(match[1]) and 1 <= int(match[2]) <= 12:
        return datetime(int(match[1]), int(match[2]), 1)
    today = date.today()
    return datetime(today.year, today.month, 1)


def _next_month(start):
    return datetime(start.year + start.month // 12, start.month % 12 + 1, 1)


class Update:
    """A progress update and how far it moved on from the one before it in
    the same log. The first update of a read counts from the start of the
    book only if the read started that day; otherwise tracking began partway
    through and there's nothing to measure from (`before` is None)."""

    def __init__(self, entry, before, from_start):
        self.entry = entry
        self.before = before
        self.from_start = from_start
        self.events = []  # reads this update started or finished (see _attach)
        self.pages = self.minutes = self.percent = None
        if before is None and not from_start:
            return
        position, previous = entry.position_page, (before.position_page if before else 0)
        listened, listened_before = entry.minutes, (before.minutes if before else 0)
        if position is not None and previous is not None:
            self.pages = round(position - previous)
        elif listened is not None and listened_before is not None:
            self.minutes = round(listened - listened_before)
        else:
            fraction, previous_fraction = entry.fraction, (before.fraction if before else 0)
            if fraction is not None and previous_fraction is not None:
                self.percent = (fraction - previous_fraction) * 100

    @property
    def going_back(self):
        amount = next((a for a in (self.pages, self.minutes, self.percent) if a is not None), None)
        return amount is not None and amount < 0


class ReadEvent:
    """A read started, finished or abandoned. A read's dates usually have no
    time of day (midnight), so a start counts as the day's earliest moment
    and a finish as its latest: with the newest first, a start goes to the
    bottom of its day and a finish to the top."""

    def __init__(self, kind, read, when):
        self.kind, self.read = kind, read
        midnight = when.time() == time()
        self.when = None if midnight else when  # shown only if it has a time of day
        self.sort_at = (datetime.combine(when.date(), time.max) if midnight and kind != 'started' else when)
        self.day = when.date()


def _updates_in(start, end):
    """The month's progress updates, each with the one before it in its log
    (which may be from an earlier month)."""
    touched = (db.session.query(ReadingProgress.read_id, ReadingProgress.bundle_id)
               .filter(ReadingProgress.logged_at >= start, ReadingProgress.logged_at < end)
               .distinct().all())
    read_ids = {r for r, _ in touched if r is not None}
    bundle_ids = {b for _, b in touched if b is not None}
    if not touched:
        return []
    logs = (ReadingProgress.query
            .options(joinedload(ReadingProgress.read).joinedload(Read.book),
                     joinedload(ReadingProgress.bundle).subqueryload(Book.bundle_children))
            .filter(ReadingProgress.read_id.in_(read_ids) | ReadingProgress.bundle_id.in_(bundle_ids))
            .order_by(ReadingProgress.logged_at, ReadingProgress.id)
            .all())
    updates, last = [], {}
    for entry in logs:
        log = ('read', entry.read_id) if entry.read_id is not None else ('bundle', entry.bundle_id)
        before = last.get(log)
        last[log] = entry
        if not start <= entry.logged_at < end:
            continue
        from_start = (before is None and entry.read is not None and entry.read.start_date is not None
                      and entry.read.start_date.date() == entry.logged_at.date())
        updates.append(Update(entry, before, from_start))
    return updates


def _read_events_in(start, end):
    reads = (Read.query.options(joinedload(Read.book).joinedload(Book.parent))
             .filter(((Read.start_date >= start) & (Read.start_date < end))
                     | ((Read.finish_date >= start) & (Read.finish_date < end)))
             .all())
    events = []
    for read in reads:
        if read.start_date and start <= read.start_date < end:
            events.append(ReadEvent('started', read, read.start_date))
        if read.finish_date and start <= read.finish_date < end and read.status in ('Completed', 'Abandoned'):
            events.append(ReadEvent('finished' if read.status == 'Completed' else 'abandoned', read, read.finish_date))
    return events


def _attach(event, updates):
    """The update a read's start or finish goes with, so the Journal shows it
    on that update rather than as a row of its own; None if there isn't one
    (a read added without logging progress that day).

    A book's own read: its first update of the day it started, its last of
    the day it finished. A book in a bundle, whose progress is the bundle's:
    the bundle update that finished it (logged at the finish's moment, or
    the day's last one past its start), or the day's first in its part of
    the bundle."""
    book = event.read.book
    if book.parent_id is not None:
        place = book.bundle_range
        same_day = [u for u in updates if u.entry.bundle_id == book.parent_id and u.entry.logged_at.date() == event.day]
        if event.kind == 'started':
            return next((u for u in same_day if place and u.entry.bundle_position is not None
                         and place.contains(u.entry.bundle_position)), None)
        exact = [u for u in same_day if u.entry.logged_at == event.read.finish_date]
        if exact:
            return exact[-1]
        past = [u for u in same_day if place and u.entry.bundle_position is not None
                and u.entry.bundle_position >= place.first]
        return past[-1] if past else None
    same_day = [u for u in updates if u.entry.read_id == event.read.id and u.entry.logged_at.date() == event.day]
    if not same_day:
        return None
    return same_day[0] if event.kind == 'started' else same_day[-1]


def _activity_month(before=None, after=None):
    """The month of the latest activity before `before`, or the earliest at or
    after `after`, so the month links skip months with nothing in them."""
    pick = db.func.max if before else db.func.min
    found = []
    for column in (ReadingProgress.logged_at, Read.start_date, Read.finish_date):
        query = db.session.query(pick(column))
        query = query.filter(column < before) if before else query.filter(column >= after)
        value = query.scalar()
        if value is not None:
            found.append(value)
    if not found:
        return None
    moment = max(found) if before else min(found)
    return datetime(moment.year, moment.month, 1)


def _day_totals(day):
    """What a day's heading says was read: "40 pages", "1h 20m listened",
    and how many updates couldn't be measured in either, if any could."""
    totals = []
    if day['pages']:
        totals.append(f"{day['pages']} {'page' if day['pages'] == 1 else 'pages'}")
    if day['minutes']:
        totals.append(f"{format_duration(day['minutes'])} listened")
    if totals and day['unmeasured']:
        totals.append(f"{day['unmeasured']} {'update' if day['unmeasured'] == 1 else 'updates'} without a page count")
    return totals


def journal_choices():
    """What a missed update can be logged on from the Journal: each book being
    read, or for one in a bundle, its bundle (where its progress is logged)."""
    reads = (Read.query.options(joinedload(Read.book).joinedload(Book.parent))
             .filter_by(status='Reading').order_by(Read.start_date.desc()).all())
    choices = []
    for read in reads:
        book = read.book.parent or read.book
        if book not in choices:
            choices.append(book)
    return choices


@journal_bp.route('/journal', endpoint='journal')
def journal():
    start = month_start(request.args.get('month'))
    end = _next_month(start)
    this_month = month_start(None)

    updates = _updates_in(start, end)
    items = [('update', u.entry.logged_at, u.entry.logged_at.date(), u) for u in updates]
    for event in _read_events_in(start, end):
        update = _attach(event, updates)
        if update is not None:
            update.events.append(event)
        else:
            items.append(('read', event.sort_at, event.day, event))
    items.sort(key=lambda item: item[1], reverse=True)  # newest first, as the days are

    days = {}
    for kind, _, day, item in items:
        days.setdefault(day, {'date': day, 'items': [], 'pages': 0, 'minutes': 0, 'unmeasured': 0})
        days[day]['items'].append((kind, item))
        if kind == 'update':
            if item.pages is not None:
                days[day]['pages'] += max(item.pages, 0)
            elif item.minutes is not None:
                days[day]['minutes'] += max(item.minutes, 0)
            elif item.percent is not None:
                days[day]['unmeasured'] += 1

    for day in days.values():
        day['totals'] = _day_totals(day)

    later = _activity_month(after=end) if end <= this_month else None
    if later is None and start < this_month:
        later = this_month
    if later is not None and later > this_month:
        later = None
    return render_template('journal.html',
                           month=start, days=sorted(days.values(), key=lambda d: d['date'], reverse=True),
                           earlier=_activity_month(before=start), later=later,
                           choices=journal_choices(), now=datetime.now())


@journal_bp.route('/journal/progress', methods=['POST'], endpoint='journal_progress_add')
def journal_progress_add():
    """Log a missed update from the Journal: the book (or bundle) is chosen on
    the form rather than being the page's. Saving, the questions a bundle can
    ask, and the way back to the Journal are all progress_add's."""
    from routes.books import progress_add
    return progress_add(request.form.get('book_id', type=int) or 0)
