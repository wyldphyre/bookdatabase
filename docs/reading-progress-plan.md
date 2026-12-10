# Reading progress: plan and tracking

Track progress through a read as a log of entries (StoryGraph-style), show it
on the dashboard, and work out progress through each book in a bundle from the
bundle's progress, replacing the separate OmniTrack app.

The work is split into phases that can ship separately. Tick items off as they
land and note the version they shipped in.

## Decisions made

- **The log stores positions, not amounts read.** An entry says "on this date I
  was at 37%" or "at page 412", not "I read 40 pages". Editing, adding or
  deleting one entry never changes the others. Pages per session, pace and
  streaks are worked out from neighbouring entries.
- **An entry keeps what was entered** (its unit and value, e.g. 37 percent).
  The converted figure (≈ page 925) is shown, not stored, so it stays right if
  the page count is corrected, and a whole-number Kindle percentage isn't
  passed off as an exact page.
- **Entries belong to a read**, not just a book: a reread starts again from 0,
  and an abandoned read keeps where it stopped.
- **Prompt, don't assume.** Reaching 100% offers to complete the read. In a
  bundle, crossing into the next book asks before starting it, and finishing a
  book at the boundary asks before completing it. Revisit once it's been used
  for a while.
- **Fixing the log never rewrites reads.** Once a read has been started or
  finished (by hand or from a prompt), it's an ordinary read. Deleting the log
  entry that finished it doesn't un-finish it; at most the page warns that the
  two disagree.
- **Entries record the time of day as well as the date.** It may never be
  used, but it can't be recovered later if it isn't recorded.
- **Mainly used from the dashboard on a phone.** The quick update there is a
  box to type where you are now (as StoryGraph does), not +/- buttons:
  sessions of 10–20% would mean a lot of tapping. The book page and a laptop
  are the other places it gets used.
- **No OmniTrack data migration.** A bundle in progress needs one log entry at
  its current percentage; OmniTrack kept no history to lose.

## Things found in the data (Dec 2026)

- **The books in a bundle don't add up to the bundle's page count.** Across
  the 23 bundles, the books' own page counts total 59% to 163% of the
  bundle's (e.g. Bonded Summoner Omnibus 1–3: 1960 pages, books total 1165;
  The Weary Dragon Inn 1–3: 568 pages, books total 926). Their counts come
  from the standalone editions. So a bundle percentage can't be split across
  its books by page count. Instead each book needs the **page it starts on
  within the bundle**, as OmniTrack does.
- `~/Git/omnibus_toc_extractor` already produces those start pages from an
  epub (JSON: `total_pages` and a `start_page` per book), and its total
  matches the bundle page count in the database (Bonded Summoner: 1960).
- 11 books have no page count, so logging by page needs one first.
- Only 1 audiobook in the library, so audio can wait.

## Phase 1: the log (done in v1.25.0)

- [x] `ReadingProgress` table: read, date and time logged, unit
      (`page` / `percent`), value, optional note
- [x] Work out the fraction of the book read from an entry: pages need the
      book's page count; percent doesn't
- [x] Book page: the active read's log as a list, with add, edit and delete
      (any date and time can be entered, defaulting to now, so missed days
      can be filled in later)
- [x] Positions are expected to go up but going backwards is allowed (warn,
      don't block)
- [x] Logging on a book with no active read offers to start one, dated the
      day of the entry
- [x] Logging on a book with no page count, by page: ask for the page count
- [x] Reaching 100% (or a page at or past the page count) offers to mark the
      read Completed
- [x] Dashboard Currently Reading cards: progress bar with "62% · p. 412 of
      660"; nothing shown until a read's first entry
- [x] Dashboard quick update on each card, without leaving the page: type
      where you are now (percent, or page for a book logged in pages) and
      save. A number keypad on a phone, and the box shows the last position
      so it's clear what's being replaced. Check it on a phone-width screen
- [x] Past reads on the book page show where they finished or were abandoned
- [x] Backup export/import (`data_transfer.py`) includes the new table
- [x] Tests; changelog entry

How it was built, where that isn't obvious from the list:
- Entries are `ReadingProgress` rows on `Read.progress` (oldest first, so the
  last is where you are). The quick update is `templates/books/_read_progress.html`,
  in the dashboard cards and the book page header; the full form and the log
  are on the Reading History tab.
- At 100% the progress block says "At the end: mark it complete?" next to
  the existing Complete / Mark Complete buttons rather than adding another.
- The quick update saves in place (htmx) only on the dashboard. On the book
  page it reloads the page, so the log on the Reading History tab stays in step.
- A first update defaults to pages for Hardcover, Paperback and Comic Archive
  books with a page count, and percent for everything else. Later updates
  use the unit of the last one.
- An entry's date has to fall within its read (from its start date to its
  finish date). The read isn't changed to fit.

## Phase 2: bundles (replaces OmniTrack) (done in v1.25.0)

- [x] Start page within the bundle for each book in it (a new column on the
      child book). A book ends the page before the next one starts; the last
      ends at the bundle's page count. Pages before the first start are front
      matter and belong to no book
- [x] Bundle form: enter the start pages, checking they rise in order and
      don't exceed the bundle's page count
- [x] Import start pages from the extractor's JSON (match books by series
      number/order, show the match before saving)
- [x] Log entries on a bundle record the bundle's position. Each book's
      progress is worked out from it, never stored. Bundles still don't get
      their own read; their books do
- [x] Each book's progress as a percentage (for entering in StoryGraph) and in
      its own pages (its percentage × its own page count)
- [x] An entry past a book's end asks to complete that book's read
- [x] An entry inside a book with no read asks to start it. If the answer is
      no (the overflow was percentage rounding), the book shows as not
      started. Possibly ask only when within one percentage step of the
      boundary, and start without asking beyond that; decide when building
- [x] A "finished this book" action before the boundary, for afterwords and
      preview chapters that sit inside a book's page range
- [x] An entry that skips right over a book asks to confirm (or set real
      dates for) that book's start and finish
- [x] Dashboard: the current book's bar plus a thin bundle bar split into one
      segment per book
- [x] Backup export/import includes the start pages
- [x] Tests; changelog entry
- [ ] Stop using OmniTrack (yours, once it has been used for a while)

How it was built, where that isn't obvious from the list:
- A bundle's entries are `ReadingProgress` rows with `bundle_id` and no
  `read_id` (`Book.bundle_progress`); schema v19 rebuilt the v1.25.0 table to
  allow that. Start pages are `Book.bundle_start_page`, cleared when a book
  leaves its bundle. `Book.bundle_ranges` places the books; `bundle_progress.py`
  works out the questions.
- Start pages are set on the bundle's page (Books in this Bundle, Start
  Pages…) rather than the edit form, along with the bundle's page count,
  which the extractor's file can change: its start pages are counted in its
  own total, which may not match the page count from Amazon.
- Start pages only have to be different and within the bundle; the ranges
  follow them in page order, whatever the series numbers.
- Crossing into a book always asks. Within one percent of the book's start
  (percentages only; a page number is exact) the suggested answer is "not
  started"; further in, "started".
- "Finished this book" before the boundary is the existing Complete button.
  Nothing is then asked about that book for updates still within it.
- The questions show in the dashboard card (or as a page, from the bundle's
  page); once answered, the dashboard reloads, since which cards it shows
  may have changed.
- A book in a bundle is logged on the bundle everywhere: its header box and
  its Reading History's + Log Progress (a link to the bundle's).

Later, maybe: drop an epub on the bundle form and extract the start pages in
the app, folding `omnibus_toc_extractor` in.

## Phase 3: journal (done in v1.26.0)

A Journal page: your reading activity in date order, newest first, across
every book. Where the book page's Reading History shows one book's log, this
shows what you read and when, so a missed or wrong update is easy to spot.

- [x] Journal page (`/journal`), in the sidebar after To Be Read
- [x] Grouped by day, newest first, and newest first within a day too. Each
      day lists:
      - progress updates on books and bundles: the book, where you got to
        and how far that is from the update before it in the same log
        ("34% → 62%, +116 pages"), and the note if there is one. For a
        bundle, which book in it that put you in ("in Fortress Assault, 30%")
      - reads started, finished and abandoned, from the reads' dates (no
        time of day: a read's dates have none)
- [x] A day's total pages read, where the page counts allow it
- [x] The first update of a read counts from 0 only if the read started that
      day; otherwise there's nothing to measure it from, and no amount is
      shown (tracking started partway through the book)
- [x] An update further back than the one before it shows as going back,
      and isn't taken off the day's total
- [x] A month at a time, with earlier/later links, so the page stays quick
      however long the history gets. Reads from before the log existed
      still appear, as started and finished
- [x] Each entry links to its book; updates have Edit and delete, as on the
      book page, with changes coming back to the Journal
- [x] Add a missed update from the Journal: choose the book (one being read,
      or a bundle), then the same form as the book page's + Log Progress
- [x] Tests; changelog entry

Decided when building:
- Called the Journal. `routes/journal.py`, `templates/journal.html`.
- Quiet days aren't shown. A calendar or streak view (Phase 5) can add them.
- No filters: one book's history is its page's Reading History tab.
- The page opens on this month, which may be empty; the earlier link goes to
  the last month with anything in it.
- A read started or finished on a day with an update for it goes on that
  update, as a label after the title, rather than a row of its own: the
  read's first update of the day it started, its last of the day it
  finished. For a book in a bundle it's the bundle's update that finished
  it, or the day's first in its pages, with the label naming the book.
  Otherwise it has its own row, and a start counts as the start of its day
  and a finish with no time of day as the end of it (Read dates are often
  midnight), so with the newest first a start sits at the bottom of its day
  and a finish at the top. One with a time of day (a finish from the
  bundle questions, say) shows it and sorts by it.
- Labels go after titles, so titles line up down the day.
- Edits, deletes and updates added from the Journal come back to it through
  a `journal=YYYY-MM` field, which `_progress_back` in routes/books.py
  checks before redirecting.
- `ReadingProgress.logged_at` is still not indexed: the local database has no
  progress yet, so there was no real data to check a plan against. Revisit
  once there's a few months of updates, if the Journal gets slow.

## Phase 4: audio (done in v1.27.0)

- [x] Length of an audiobook on the book (hours and minutes)
- [x] Log entries in hours and minutes (a third unit), and a percentage shown
      as a time for an audiobook
- [x] Book form, display and backup export/import of the length
- [x] Tests; changelog entry

Decided when building:
- `Book.audio_minutes`, in whole minutes (schema v20). An entry's `time`
  value is minutes into the book.
- A book with a length is measured in time (`Book.measured_in_time`),
  whatever its format: its percentages show as a time, it's logged by time
  or percentage (not page), and its updates have no page position, so the
  Journal counts them as time listened, not pages read. Its page count is
  the print edition's and is left alone.
- A time is typed into two boxes, hours and minutes, as a phone's number
  keypad has no colon. The unit picker in the full form swaps them in for
  the number box (`progressUnitChanged` in base.html).
- Bundles stay in percent and pages: their books are placed by page.
- The time left can be logged instead (unit `left`, kept as entered, like
  the others): "9h 8m left of 11h 40m". It's picked in the full form; the
  dashboard's quick update, as with % and pages, follows the last update's
  unit, so it asks for the time left after one has been logged.
- Not done: playback speed.
- Importing audiobooks: Amazon audiobook pages give their length ("Listening
  Length") and leave the narrator and publisher out of the authors; Audible
  pages are read from their schema.org Audiobook data (capture only, like
  Kobo). Books gain `audible_url` (schema v21). Kobo audiobook pages still
  give no length: there's no saved one to build it against yet.

## Phase 5: extras (pick from as wanted)

- [ ] Pace and estimated days left, from recent entries
- [ ] Chart of position over time on the book page
- [ ] Calendar of reading days / streaks (could be a view of the Journal)
- [ ] Pages read per day/month in the statistics, from the log
- [ ] Progress endpoint in `routes/api.py` for an iOS Shortcut
