"""Logging progress through a bundle, and what it means for the reads of the
books in it.

Progress through a bundle is logged as a position in the bundle (37% of the
omnibus, as an e-reader shows it, or 3h 12m into an audiobook bundle). Where
that puts you in each book comes from the books' start pages or minutes
(Book.bundle_range), so nothing about the books is stored with the entry.
Positions here are in the bundle's units: pages, or for an audiobook bundle
minutes listened (see Book.bundle_in_time).

What an update can change is which books are being read: moving past the end
of one book, into the next, or right over one. None of that is assumed. An
update that does any of it asks first, with a suggested answer for each
question.
"""
from datetime import datetime

from utils import finishes_before


class Question:
    """Something to ask before saving an update on a bundle.

    kind is 'complete' (you're past the end of a book you're reading),
    'start' (you're in a book you aren't reading) or 'skipped' (the update
    jumps right over a book). `default` is the suggested answer."""

    def __init__(self, kind, child, default, read=None, since=None):
        self.kind, self.child, self.default, self.read, self.since = kind, child, default, read, since

    @property
    def key(self):
        return f'{self.kind}-{self.child.id}'


def previous_entry(bundle, logged_at):
    """The update logged before `logged_at` on the bundle, if any."""
    before = [e for e in bundle.bundle_progress if e.logged_at <= logged_at]
    return before[-1] if before else None


def questions(bundle, position, unit, logged_at):
    """What to ask about the bundle's books before logging an update that puts
    you at `position` in it (Book.bundle_position_for: a page, or minutes
    listened in an audiobook bundle).

    - A book being read whose end you've reached: finished it? Suggested yes.
    - A book you're now in but aren't reading: started it? Suggested yes,
      unless the update is within one percent of the book's start. A whole
      percentage of a long bundle covers many pages, so landing just past a
      book's first page is as likely to be rounding at the end of the one
      before as a start on this one.
    - A book the update jumps right over: read it in between? Suggested yes.

    Nothing is asked while going backwards (a book being read starts after
    the new position), and nothing about a book finished since the previous
    update: you may have marked it complete before reaching its last page,
    with an afterword or preview chapters still to come. Nor whether you've
    finished a book in an update dated before its read began."""
    ranges = bundle.bundle_ranges
    if not ranges or position is None:
        return []
    before = previous_entry(bundle, logged_at)
    before_position = before.bundle_position if before else None
    since = before.logged_at if before else None

    reading = [(place, place.child.active_read) for place in ranges]
    reading = [(place, read) for place, read in reading if read is not None]
    if any(place.first > position for place, _ in reading):
        return []

    def finished_lately(child):
        return since is not None and any(r.finish_date and r.finish_date >= since for r in child.reads)

    # Not for an update dated before the read began (logging a missed one
    # late): it would save a finish before the start
    asked = [Question('complete', place.child, True, read=read)
             for place, read in reading
             if position >= place.last and not finishes_before(read.start_date, logged_at)]

    current = next((place for place in ranges if place.contains(position)), None)
    if before_position is not None:
        for place in ranges:
            if (place is not current and place.first - 1 >= before_position and position >= place.last + 1
                    and place.child.active_read is None and not finished_lately(place.child)):
                asked.append(Question('skipped', place.child, True, since=since))

    if current is not None and current.child.active_read is None and not finished_lately(current.child):
        into = position - (current.first - 1)
        near_start = unit == 'percent' and into <= bundle.bundle_total / 100
        asked.append(Question('start', current.child, not near_start))
    return asked


def start_of_day(moment):
    return datetime.combine(moment.date(), datetime.min.time())
