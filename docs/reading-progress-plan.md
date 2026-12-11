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
- Bundles stay in percent and pages: their books are placed by page. Audiobook
  bundles are Phase 5.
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

## Phase 5: audiobook bundles (done in v1.28.0)

An audiobook bundle (Apocalypse Tamer: The Complete Series, 4 books, 78h
39m) logged as time listened or time left, like a single audiobook, with
each book's progress worked out from where it starts in the bundle, as an
ebook bundle's is from start pages.

### The idea: minutes listened work like pages read

Being N minutes into a bundle is the same as having read N pages of it, so
the page machinery can be kept and fed minutes:

- the bundle's length (`audio_minutes`) stands in for its page count
- a book that starts at minute S stands in for one starting on page S + 1
  (the first book starts at 0:00, page 1)
- an update's position in the bundle is its minutes listened (time, time
  left or a percentage of the length) rather than its page

`BundleRange`'s `contains` and `fraction_at` then give the right answers
unchanged: at minute S + L/2 of a book L minutes long, `fraction_at` is
(S + L/2 − (S + 1) + 1) / L = ½. At 0 minutes you're in no book yet, as at
page 0. So the work is choosing the right units in a handful of places,
not new bundle logic.

### Tasks

- [x] `Book.bundle_start_minute` (schema v22): where a book starts in its
      audiobook bundle, in whole minutes. Cleared with `bundle_start_page`
      when the book leaves its bundle (the `parent_id` listener in models.py)
- [x] `Book.bundle_in_time`: a bundle with a length. `measured_in_time`
      keeps excluding bundles; this is the bundle's own test
- [x] Units in one place, on Book: `bundle_total` (`audio_minutes` or
      `page_count`) and each child's `bundle_start` (`bundle_start_minute + 1`
      or `bundle_start_page`). `bundle_ranges` uses those instead of
      reading the page fields directly
- [x] `ReadingProgress.bundle_position`: the entry's place in its bundle, in
      the bundle's units: minutes listened in a time bundle (time → value,
      time left → length − value, percent → share of the length), the page
      (`position_page`) otherwise. Switch the bundle callers from
      `position_page` to it:
      - `Book.bundle_position` (models.py)
      - `bundle_progress.questions`: `before_position`, and the "near the
        start" allowance (`page_count / 100` becomes `bundle_total / 100`)
      - `_bundle_progress_add` (routes/books.py): the `position`/`total` it
        computes from the form
      - `routes/journal.py`: `_attach`'s `contains`/`first` checks; the
        Update amount for a time bundle in minutes ("+45m", counted as
        listened), not pages
      - templates: `_bundle_progress.html`, `bundle_place` and the
        `bundle_bar` ticks in `_progress.html`, and the log's bundle place
- [x] Time units on a time bundle: `_progress_from_form` allows `time` and
      `left` (and not `page`) when `bundle_in_time`; the unit picker in
      `progress_fields` and the quick boxes in `_bundle_progress.html` /
      `_read_progress.html` offer them as for a single audiobook. The
      bundle's first update defaults to `time`
- [x] `ReadingProgress.minutes` and `fraction` work for a time bundle's
      entries (today they need `measured_in_time`, which a bundle never is),
      so a bundle update shows "3h 12m of 78h 39m · 4%"
- [x] Start times on the bundle's page: the Start Pages form becomes Start
      Times for a time bundle: the total length (hours and minutes) and an
      hours-and-minutes pair per book. Checked as start pages are: within
      the length, no two the same, the first book at 0:00 (or blank)
- [x] "Fill from the books' lengths": each book's start is the sum of the
      lengths of the books before it, for books captured on their own
      (Audible gives each one's length). The bundle's own length usually
      runs a little over the sum (intros, credits), so it fills, shows the
      difference, and leaves the boxes to adjust. A button beside the
      form, as the extractor fill is for start pages
- [x] Book cards in the bundle show "0:00–19h 40m · 25%" instead of
      "pp. X–Y"; a child's header line ("≈ p. 120 of 400") shows its time
      in the book when it has its own length, nothing otherwise
- [x] The "no length" banner on a time bundle's page (its own length is
      what places the books); its books keep their own banners
- [x] Tests: ranges and fractions from start minutes, an update in time
      and in time left splitting across books, the boundary questions in
      minutes, the Journal amount, the start-times form and the fill from
      lengths, the migration; changelog entry

### Decided when planning

- A bundle is in time when it has a length; there's no switch. An ebook
  bundle never gets one (the length field is for audiobooks), and an
  audiobook bundle has no page count to fall back on.
- Start times are kept in their own column, not in `bundle_start_page`:
  they're a different unit, and a minute that looks like a page number
  would be misread by anything that only knows pages.
- Whole minutes are precise enough for where a book starts.
- Existing time-bundle progress: none. The progress logged on an audiobook
  bundle before this, as a percentage, stays valid: a percentage is a
  share of the length either way.

### Decided when building

- Units live on the bundle: `Book.bundle_total`, `Book.bundle_start_of(child)`
  and `Book.bundle_position_for(unit, value)`, which the form route uses
  before an entry exists; `ReadingProgress.bundle_position` calls it.
  A time bundle's entries have no `position_page`, so nothing that only
  knows pages misreads its minutes.
- A start at minute 0 is a start: the code tests for None, not truthiness.
  A blank start leaves the book unplaced, as a blank start page does.
- Start Times shows for a bundle in the Audiobook format, or one with a
  length, and saves the length with the starts, so a bundle with no length
  yet gets one there. Refused: a start at or past the end, two the same, a
  time that isn't one, starts with no length.
- The fill from lengths adds up the books' lengths in series order. A book
  without one still gets its start, but the books after it are left
  unfilled, each saying why; the difference from the
  bundle's length is shown and the boxes are left to adjust (in the page's
  script, nothing saved until Save).
- Logging with no book in the bundle being read asks to start the one the
  update is in, as for pages.
- A child's header line in a time bundle is "≈ 3h of 20h 50m" when the book
  has its own length, and nothing otherwise.
- Backups needed no change: they copy every column.

### Still to check

- How a book captured from Audible on its own gives its series number
  ("Book 2" in the series `part`): needs a saved page of one of the
  individual books (only the bundle's has been seen).
- Whether the player's chapter list is the easier source of start times
  than the books' lengths, in practice.

## Phase 6: extras (pick from as wanted)

Only the statistics one is wanted for now (decided 2026-12-11); the rest
stay here for later.

- [ ] Pace and estimated days left, from recent entries
- [ ] Chart of position over time on the book page
- [ ] Calendar of reading days / streaks (could be a view of the Journal)
- [x] Pages read per day/month in the statistics, from the log (v1.29.0)
- [ ] Progress endpoint in `routes/api.py` for an iOS Shortcut

### Pages per day and month: decided when building

- On the Reading tab, after its charts: "From the Progress Log", with the
  last 30 days' pages, reading days and pages per reading day, a chart of
  pages per day (30 days) and per month (twelve, or from the month logging
  began).
- An update's amount is the Journal's: how far it moved on from the one
  before it in its log, counted on the day it was logged; going back takes
  nothing off; a read's first update counts from page 0 only if the read
  started that day. The Journal and the statistics share this
  (`reading_log.py`, moved out of routes/journal.py).
- Time listened has its own charts, shown only once there's some, rather
  than sharing an axis with pages. Updates in percent through a book with
  no page count are counted as unmeasured and mentioned under the heading.
- A reading day is a day with an update; pages per reading day averages
  over the days with pages, so a day spent listening doesn't lower it.

### The chart: revisit once there's real data

Mocked up on 2026-12-11 with sample updates, as the database then had one
update per book (logging started 6 Dec). Revisit after a few weeks of
logging, when the real lines can be judged.

- Expected logging: about one update a day while reading a book, two or
  three on a weekend day with more reading. That's enough points for a line
  to tell a story.
- Mocked up, and worth keeping:
  - One read: pages (or time) against date, at the top of the Reading
    History tab, above the update list. The pace estimate can be drawn as
    a faint dashed line from the latest update to the end, labelled with
    the date ("≈ 16 Dec at your pace"), so the two extras fit together.
  - A bundle: a shaded band per book from its start pages or times. The
    catch: in a long omnibus the line sits low for weeks. Zooming in to
    the current book would lose the whole-bundle view.
  - Comparing reads of the same book (re-reads do happen): percentage
    against days since each read started, the current read in the accent
    colour and earlier ones muted grey, each named at its end. Only shown
    when there are two or more reads with several updates each.
- No chart for a read with fewer than about three updates.
- Lines join updates directly. A shallow stretch is a gap between updates
  rather than slow reading, which the chart can't tell apart.
