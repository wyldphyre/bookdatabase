"""How far each progress update moved on from the one before it, and what
was read on each day: shared by the Journal and the statistics page.

An update counts on the day it was logged, so one logged after two days'
reading counts both days' pages on the second.
"""
from datetime import timedelta

from sqlalchemy.orm import joinedload, subqueryload

from models import db, Book, Read, ReadingProgress


class Update:
    """A progress update and how far it moved on from the one before it in
    the same log. The first update of a read counts from the start of the
    book only if the read started that day; otherwise tracking began partway
    through and there's nothing to measure from (`before` is None)."""

    def __init__(self, entry, before, from_start):
        self.entry = entry
        self.before = before
        self.from_start = from_start
        self.events = []  # reads this update started or finished (see routes/journal.py)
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


def updates_in(start, end):
    """The progress updates logged in [start, end), oldest first, each with
    the one before it in its log (which may be from before `start`)."""
    touched = (db.session.query(ReadingProgress.read_id, ReadingProgress.bundle_id)
               .filter(ReadingProgress.logged_at >= start, ReadingProgress.logged_at < end)
               .distinct().all())
    if not touched:
        return []
    read_ids = {r for r, _ in touched if r is not None}
    bundle_ids = {b for _, b in touched if b is not None}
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


def empty_totals():
    return {'pages': 0, 'minutes': 0, 'unmeasured': 0, 'updates': 0}


def add_update(totals, update):
    """Count an update into a day's (or month's) totals. Going back takes
    nothing off: it's a correction, or a re-read of a passage. An update in
    percent through a book without a page count is unmeasured."""
    totals['updates'] += 1
    if update.pages is not None:
        totals['pages'] += max(update.pages, 0)
    elif update.minutes is not None:
        totals['minutes'] += max(update.minutes, 0)
    elif update.percent is not None:
        totals['unmeasured'] += 1


def totals_by_day(start, end):
    """{date: totals} for every day in [start, end), days with no updates
    included (all zero)."""
    days, day, last = {}, start.date(), (end - timedelta(microseconds=1)).date()
    while day <= last:
        days[day] = empty_totals()
        day += timedelta(days=1)
    for update in updates_in(start, end):
        add_update(days[update.entry.logged_at.date()], update)
    return days


def first_logged():
    """When the first progress update was logged, or None."""
    return db.session.query(db.func.min(ReadingProgress.logged_at)).scalar()
