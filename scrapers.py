import re
import json
import logging
import time
import threading
import requests as http_requests
from datetime import date
from bs4 import BeautifulSoup
from urllib.parse import urlparse, urljoin

from utils import AMAZON_PRODUCT_PATH, MAX_REDIRECTS, UnsafeURLError, check_public_url

logger = logging.getLogger(__name__)


# Worth refreshing every so often: claiming a long-obsolete browser is one of
# the cheaper signals sites use to pick out automated traffic. This is the
# "reduced" form modern Chrome sends, where the minor version parts are frozen.
BROWSER_USER_AGENT = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36')

# Smallest gap allowed between two requests to the same host.
#
# The batch scanners already paced themselves, but one-off lookups didn't:
# importing a book and then fetching its tags fired several requests at
# goodreads.com within seconds, which is the shape rate-based bot rules watch
# for. Pacing every request through one place gives ad-hoc lookups the same
# courtesy, and costs nothing when the caller has already waited.
MIN_REQUEST_INTERVAL_SECONDS = 2.0

_last_request_at = {}          # host -> time.monotonic() of its last request
_host_locks = {}               # host -> Lock serialising that host's callers
_host_locks_guard = threading.Lock()


def _host_lock(host):
    with _host_locks_guard:
        lock = _host_locks.get(host)
        if lock is None:
            lock = _host_locks[host] = threading.Lock()
        return lock


def throttle(host, min_interval=MIN_REQUEST_INTERVAL_SECONDS):
    """Block until this host may be contacted again.

    The wait happens while holding that host's lock, so simultaneous callers
    (a background scan and a click, say) queue up instead of all deciding at
    once that enough time has passed. Locking per host means a slow crawl of
    one site doesn't hold up another.
    """
    with _host_lock(host):
        last = _last_request_at.get(host)
        if last is not None:
            wait = min_interval - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        _last_request_at[host] = time.monotonic()


class ScrapeBlockedError(Exception):
    """The site served an anti-bot challenge or rate-limit response instead of
    the page we asked for.

    Worth distinguishing from an ordinary parse failure: nothing is wrong with
    the URL or our selectors, and it is usually transient — the same request
    typically succeeds again a few minutes later."""


# Tokens unique to challenge/captcha interstitials, safe to match anywhere.
_BLOCK_TOKENS = (
    'awswafcookiedomainlist',       # AWS WAF (Goodreads and Amazon are both behind it)
    'aws-waf-token',
    'cf-browser-verification',      # Cloudflare
    'cf_chl_opt',
    '/errors/validatecaptcha',      # Amazon's captcha wall
)

# Weaker phrases that do appear in ordinary page text, so they only count when
# the body is far too small to be a real book/search page.
_BLOCK_PHRASES = ('just a moment', 'enable javascript and cookies', 'are you a robot',
                  'type the characters you see', 'unusual traffic')
_CHALLENGE_MAX_BYTES = 6000

# Statuses sites use to turn away automated traffic (as opposed to a genuine
# 404 for a book that doesn't exist).
_BLOCK_STATUSES = {403, 429, 503}


def _detect_block(response, host):
    """Raise ScrapeBlockedError if this response is a challenge/refusal rather
    than the page. Returns None otherwise."""
    if response.status_code in _BLOCK_STATUSES:
        raise ScrapeBlockedError(
            f'{host} refused the request (HTTP {response.status_code}) — it is rate-limiting '
            f'or blocking automated requests. This is usually temporary; try again later.')

    # A challenge page is served with a 2xx, so the status alone won't reveal it.
    body = response.text[:_CHALLENGE_MAX_BYTES].lower()
    hit = next((t for t in _BLOCK_TOKENS if t in body), None)
    if hit is None and len(response.text) < _CHALLENGE_MAX_BYTES:
        hit = next((p for p in _BLOCK_PHRASES if p in body), None)
    if hit:
        raise ScrapeBlockedError(
            f'{host} returned an anti-bot challenge instead of the page — it is temporarily '
            f'blocking automated requests. This is usually temporary; try again later.')


def fetch_page(url):
    """Fetch a page with appropriate headers.

    Raises ScrapeBlockedError when the site serves a bot challenge or refuses
    the request, so callers can say so rather than reporting a parse failure,
    and UnsafeURLError for a link that isn't to a public web address (checked
    again at every redirect), so no link can aim the server at your network."""
    # These describe a plain top-level navigation — someone opening the URL
    # directly, with no page linking to it. Note there is deliberately no
    # Referer: 'Sec-Fetch-Site: none' means exactly "no initiator", so sending
    # one alongside it is a combination no real browser produces, and
    # self-contradictory headers are themselves a bot signal.
    headers = {
        'User-Agent': BROWSER_USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
        'Connection': 'keep-alive',
        'Upgrade-Insecure-Requests': '1',
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'none',
        'Sec-Fetch-User': '?1',
        'Cache-Control': 'max-age=0',
    }
    started = time.monotonic()
    # Redirects are followed by hand so each new address is checked before
    # it's requested; the session carries any cookies a redirect sets, as
    # requests' own redirect handling would.
    with http_requests.Session() as session:
        for _ in range(MAX_REDIRECTS + 1):
            check_public_url(url)
            throttle(urlparse(url).netloc)
            try:
                response = session.get(url, headers=headers, timeout=15, allow_redirects=False)
            except http_requests.RequestException as e:
                logger.warning('Fetching %s failed: %s', url, e)
                raise
            location = response.headers.get('location')
            if not (response.is_redirect and location):
                break
            url = urljoin(url, location)
        else:
            raise http_requests.TooManyRedirects(f'Too many redirects fetching {url}')
    parsed = urlparse(url)
    logger.debug('Fetched %s: HTTP %d in %.1f s', url, response.status_code, time.monotonic() - started)
    try:
        _detect_block(response, parsed.netloc)
    except ScrapeBlockedError:
        logger.warning('%s turned the request away (HTTP %d, %s)', parsed.netloc, response.status_code, url)
        raise
    if not response.ok:
        logger.warning('Fetching %s returned HTTP %d', url, response.status_code)
    response.raise_for_status()
    return BeautifulSoup(response.text, 'html.parser')


def get_text_with_linebreaks(element):
    """Extract text from HTML element preserving paragraph breaks."""
    if element is None:
        return None

    # Replace block-level elements with newlines
    for br in element.find_all('br'):
        br.replace_with('\n')
    for p in element.find_all('p'):
        p.insert_before('\n\n')
        p.unwrap()

    # Get text and clean up
    text = element.get_text()
    # Normalize whitespace within lines but preserve line breaks
    lines = text.split('\n')
    lines = [' '.join(line.split()) for line in lines]
    text = '\n'.join(lines)
    # Remove excessive blank lines
    while '\n\n\n' in text:
        text = text.replace('\n\n\n', '\n\n')
    return text.strip()


def scrape_amazon(url):
    """Scrape book data from Amazon."""
    return parse_amazon(fetch_page(url), url)


# Amazon's formats, as its format picker names them, mapped to this app's.
_AMAZON_FORMATS = [('kindle', 'Kindle'), ('hardcover', 'Hardcover'), ('paperback', 'Paperback'),
                   ('audible', 'Audiobook'), ('audiobook', 'Audiobook')]


_MONTHS = {m: i for i, m in enumerate(
    ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], start=1)}
_DAY_MONTH_YEAR = re.compile(r'\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})\b')
_MONTH_DAY_YEAR = re.compile(r'\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b')


def parse_page_date(text):
    """A date as the stores write it, as YYYY-MM-DD, or None.

    Amazon writes "11 August 2026" (Australia, UK) or "August 11, 2026" (US),
    Goodreads "July 7, 2026" and Kobo "Aug 11, 2026"."""
    for pattern, order in ((_DAY_MONTH_YEAR, 'dmy'), (_MONTH_DAY_YEAR, 'mdy')):
        for m in pattern.finditer(text or ''):
            day, month, year = ((m.group(1), m.group(2), m.group(3)) if order == 'dmy'
                                else (m.group(2), m.group(1), m.group(3)))
            month_number = _MONTHS.get(month[:3].lower())
            if not month_number:
                continue
            try:
                return date(int(year), month_number, int(day)).isoformat()
            except ValueError:
                continue
    return None


_HOURS = re.compile(r'(\d+)\s*(?:hours?|hrs?|h)\b', re.IGNORECASE)
_MINUTES = re.compile(r'(\d+)\s*(?:minutes?|mins?|m)\b', re.IGNORECASE)


def parse_listening_length(text):
    """An audiobook's length in minutes from how the stores write it ("78
    hours and 39 minutes", "78 hrs and 39 mins", ISO "PT78H39M"), or None."""
    text = text or ''
    iso = re.fullmatch(r'\s*PT(?:(\d+)H)?(?:(\d+)M)?(?:\d+(?:\.\d+)?S)?\s*', text)
    if iso and (iso.group(1) or iso.group(2)):
        return int(iso.group(1) or 0) * 60 + int(iso.group(2) or 0)
    hours, minutes = _HOURS.search(text), _MINUTES.search(text)
    if not hours and not minutes:
        return None
    total = (int(hours.group(1)) * 60 if hours else 0) + (int(minutes.group(1)) if minutes else 0)
    return total or None


# Byline roles that aren't the book's authors: an audiobook's byline also
# credits its narrator and publisher ("Jack Voraces (Narrator)")
_NOT_AUTHOR_ROLES = {'narrator', 'publisher', 'reader', 'producer'}


def _amazon_byline_role_skipped(el):
    """Whether a byline name is credited only in roles that aren't writing it."""
    holder = el if 'author' in (el.get('class') or []) else el.find_parent(class_='author')
    contribution = holder.select_one('.contribution') if holder else None
    if not contribution:
        return False
    roles = {r.strip().lower() for r in contribution.get_text(' ', strip=True).strip('(), ').split(',')}
    roles.discard('')
    return bool(roles) and roles <= _NOT_AUTHOR_ROLES


def parse_amazon(soup, url):
    """Book data from an Amazon product page, whether fetched here or captured
    from the browser (where it's the page as rendered, so late-loading parts
    such as the description are present)."""
    data = {}

    # Title. The phone layout has only #title, which on desktop also wraps
    # the format ("Kindle Edition"), so it's the fallback.
    title_el = soup.select_one('#productTitle, #ebooksProductTitle') or soup.select_one('#title')
    if title_el:
        data['title'] = title_el.get_text(strip=True)

    # Authors (get all, deduplicate while preserving order). On the phone
    # layout a lone author is #bylineContributor; several are collapsed to
    # "Name and 1 more", with the full list in the byline's secondary view.
    author_els = soup.select(
        '#bylineInfo .author a, .author a, .contributorNameID, '
        '#bylineContributor, #bylineInfo_secondary_view_div .a-text-bold'
    )
    if author_els:
        seen = set()
        authors = []
        for el in author_els:
            if _amazon_byline_role_skipped(el):
                continue
            name = el.get_text(strip=True)
            if name and name not in seen:
                seen.add(name)
                authors.append(name)
        if authors:
            data['authors'] = authors

    # Description - try multiple selectors as Amazon's structure varies by book type
    desc_el = soup.select_one(
        '#bookDescription_feature_div .a-expander-content, '
        '#bookDescription_feature_div .a-expander-partial-collapse-content, '
        '#productDescription, '
        '#bookDescription_feature_div noscript, '
        '#bookDescription_feature_div, '
        '#drengr_MobileTabbedDescriptionOverviewContent_feature_div'
    )
    if desc_el:
        # Remove "Read more" / "Read less" UI controls before extracting text
        to_remove = [el for el in desc_el.find_all(True)
                     if el.get_text(strip=True).lower() in ('read more', 'read less')]
        for el in to_remove:
            el.decompose()
        data['description'] = get_text_with_linebreaks(desc_el)

    # Cover image
    img_el = soup.select_one('#imgBlkFront, #ebooksImgBlkFront, #landingImage, #main-image')
    if img_el:
        cover_url = img_el.get('src')
        if not cover_url:
            dynamic_image = img_el.get('data-a-dynamic-image', '')
            if '"' in dynamic_image:
                cover_url = dynamic_image.split('"')[1]
        data['cover_url'] = cover_url

    # Page count
    details = soup.select(
        '#detailBullets_feature_div li, #productDetailsTable .content li, '
        '[id^="rpi-attribute-book_details-"][id$="_pages"]'  # Print length, phone layout
    )
    for detail in details:
        text = detail.get_text()
        if 'pages' in text.lower():
            match = re.search(r'(\d+)\s*pages', text, re.IGNORECASE)
            if match:
                data['page_count'] = int(match.group(1))
                break

    # An audiobook's length: the details carousel, or the detail bullets
    # ("Listening Length : 78 hours and 39 minutes")
    length_el = soup.select_one('#rpi-attribute-audiobook_details-listening_length')
    length = parse_listening_length(length_el.get_text(' ', strip=True)) if length_el else None
    if not length:
        for detail in soup.select('#detailBullets_feature_div li, #productDetailsTable .content li'):
            text = detail.get_text(' ', strip=True)
            if 'listening length' in text.lower():
                length = parse_listening_length(text)
                if length:
                    break
    if length:
        data['audio_minutes'] = length

    # Publication date: the book details carousel, or the older detail
    # bullets ("Publication date : 11 Aug. 2026", or in the Publisher line)
    date_el = soup.select_one('#rpi-attribute-book_details-publication_date')
    release = parse_page_date(date_el.get_text(' ', strip=True)) if date_el else None
    if not release:
        for detail in soup.select('#detailBullets_feature_div li, #productDetailsTable .content li'):
            text = detail.get_text(' ', strip=True)
            if 'publication date' in text.lower() or 'publisher' in text.lower():
                release = parse_page_date(text)
                if release:
                    break
    if release:
        data['release_date'] = release

    # Series info from title or breadcrumb
    series_el = soup.select_one('#seriesBulletWidget_feature_div a')
    if series_el:
        # The href is the series' own page — the cheapest way to learn a
        # series' Amazon URL when it hasn't got one recorded yet.
        series_href = series_el.get('href')
        if series_href:
            data['series_url'] = urljoin(url, series_href).split('?')[0]
        series_text = series_el.get_text(strip=True)
        # Handle "Book 1 of 16: The Good Guys" → series_name="The Good Guys", series_number=1
        m = re.match(r'^Book\s+(\d+(?:\.\d+)?)\s+of\s+\d+\s*:\s*(.+)$', series_text, re.IGNORECASE)
        if m:
            data['series_number'] = float(m.group(1))
            data['series_name'] = m.group(2).strip()
        else:
            data['series_name'] = series_text

    data['amazon_url'] = url

    # Amazon appends the instalment to the title ("Suncatcher (1)", "Title
    # (Series Book 2)", "(Series: Book 1)", "(Book 1)"); it belongs in the
    # series fields, not the title. A bare number is only taken when it's
    # short, so a year or edition ("Fahrenheit 451 (2003)") stays put.
    title = data.get('title')
    if title:
        m = re.match(r'^(.+?)\s*\((?:(?:(.+?)[,:]?\s+)?(?:Book|#)\s*(\d+(?:\.\d+)?)|(\d{1,3}(?:\.\d+)?))\)$',
                     title, re.IGNORECASE)
        if m:
            data['title'] = m.group(1).strip()
            if m.group(2) and not data.get('series_name'):
                data['series_name'] = m.group(2).strip()
            if 'series_number' not in data:
                data['series_number'] = float(m.group(3) or m.group(4))

    # Format: the selected format swatch on older layouts or the format
    # picker's label ("Hardcover") on current ones, and only failing those the
    # byline's "Format: Hardcover" — the byline can mention other editions.
    if soup.select_one('#ebooksProductTitle'):
        data['detected_format'] = 'Kindle'
    else:
        for selector in ('#variation_format_name .selection, '
                         '#tmmSwatches .a-button-selected, '
                         '#inline-twister-expanded-dimension-text-media_format',
                         '#bylineInfo'):
            format_text = ' '.join(el.get_text(' ', strip=True).lower() for el in soup.select(selector))
            name = next((name for needle, name in _AMAZON_FORMATS if needle in format_text), None)
            if name:
                data['detected_format'] = name
                break

    # Price - on layouts whose format swatches carry prices, read it from the
    # Kindle swatch button itself ("Kindle AUD 0.00 or AUD 7.24 to buy"). That
    # is unambiguous about which price belongs to the plain Kindle edition -
    # the page often also shows an unrelated bundle/promo price elsewhere (e.g.
    # an Audible add-on deal). When there's a Kindle Unlimited "or X to buy"
    # pairing, the buy price is always the last price-like value in the swatch.
    #
    # Selectors are tried one at a time, most specific first: a single
    # comma-joined select returns matches in page order, which would let a
    # promo price that happens to come earlier on the page win.
    price_text = None
    for selector in ('#tmmSwatches .a-button-selected',
                     '#tmm-grid-swatch-KINDLE',
                     '#tp-inline-twister-dim-values-container .a-button-selected'):  # phone layout
        swatch = soup.select_one(selector)
        if swatch:
            matches = re.findall(r'([^\d\s]{0,4})\s*([\d,]+\.\d+)', swatch.get_text(' ', strip=True))
            if matches:
                currency, amount = matches[-1]
                price_text = currency + amount
                break

    if not price_text:
        # Otherwise the buy box. Only ever the buy box: a page-wide price
        # selector once caught the first book in the "customers also bought"
        # carousel when Amazon renamed the buy box's price label, and the
        # price watch announced a drop for every watched book at once. With no
        # price found the watch reports a failed check instead.
        #
        # An element can be an empty placeholder on current layouts (the
        # .a-offscreen beside the price-to-pay label, for one), so take the
        # first that actually holds a price.
        for selector in ('#Kibbo-KINDLE_ALC-Desktop .apex-pricetopay-accessibility-label',  # Kindle buy box
                         '#buybox .apex-pricetopay-accessibility-label',  # and a Kindle pre-order's
                         '#apex-pricetopay-accessibility-label',
                         '#corePriceDisplay_desktop_feature_div .apex-pricetopay-accessibility-label',
                         '#corePriceDisplay_desktop_feature_div .a-price .a-offscreen',
                         '#kindle-price',
                         '.kindle-price'):
            price_text = next((t for t in (el.get_text(strip=True) for el in soup.select(selector))
                               if re.search(r'\d', t)), None)
            if price_text:
                break

    if price_text:
        m = re.match(r'^([^\d]*)([\d,]+\.?\d*)', price_text)
        if m:
            try:
                data['price'] = float(m.group(2).replace(',', ''))
                data['currency'] = m.group(1).strip()
            except ValueError:
                pass

    return data if data.get('title') else None


def scrape_goodreads(url):
    """Scrape book data from Goodreads."""
    return parse_goodreads(fetch_page(url), url)


def parse_goodreads(soup, url):
    """Book data from a Goodreads book page, fetched or captured."""
    data = {}

    # Title
    title_el = soup.select_one('h1[data-testid="bookTitle"], h1.Text__title1')
    if title_el:
        data['title'] = title_el.get_text(strip=True)

    # Authors (get all, deduplicate while preserving order)
    author_els = soup.select('span[data-testid="name"], a.ContributorLink')
    if author_els:
        seen = set()
        authors = []
        for el in author_els:
            name = el.get_text(strip=True)
            if name and name not in seen:
                seen.add(name)
                authors.append(name)
        if authors:
            data['authors'] = authors

    # Description
    desc_el = soup.select_one(
        'div[data-testid="description"] .Formatted, '
        'div[data-testid="description"], '
        '.BookPageMetadataSection__description .Formatted, '
        '.BookPageMetadataSection__description, '
        'span.Formatted'
    )
    if desc_el:
        data['description'] = get_text_with_linebreaks(desc_el)

    # Cover image: the book's own, in the page's left column. A page-wide
    # match can land on another book's cover card instead (readers also
    # enjoyed, other editions), depending on how the page was put together.
    img_el = (soup.select_one('.BookPage__bookCover img.ResponsiveImage')
              or soup.select_one('img.ResponsiveImage, div.BookCover img'))
    # A cover that failed to load in the browser has been swapped for the
    # site's placeholder by the <img>'s onerror; that's no cover at all.
    if img_el and 'no-cover' not in (img_el.get('src') or ''):
        data['cover_url'] = img_el.get('src')

    # Page count
    pages_el = soup.select_one('p[data-testid="pagesFormat"]')
    if pages_el:
        text = pages_el.get_text()
        match = re.search(r'(\d+)\s*pages', text, re.IGNORECASE)
        if match:
            data['page_count'] = int(match.group(1))

    # "First published July 7, 2026", or "Expected publication ..." before then
    published_el = soup.select_one('p[data-testid="publicationInfo"]')
    release = parse_page_date(published_el.get_text(' ', strip=True)) if published_el else None
    if release:
        data['release_date'] = release

    # Series
    series_el = soup.select_one('h3.Text__italic a, div[data-testid="bookSeries"] a')
    if series_el:
        # The href is the series' own page — the cheapest way to learn a series'
        # Goodreads URL when it hasn't got one recorded yet.
        series_href = series_el.get('href')
        if series_href:
            if series_href.startswith('/'):
                series_href = f'https://www.goodreads.com{series_href}'
            data['series_url'] = series_href
        series_text = series_el.get_text(strip=True)
        # Parse "Series Name #1" format
        match = re.match(r'(.+?)\s*#(\d+(?:\.\d+)?)', series_text)
        if match:
            data['series_name'] = match.group(1).strip()
            data['series_number'] = float(match.group(2))
        else:
            data['series_name'] = series_text

    # Genres/tags. The book's own genre list only — a page-wide match on
    # genre links also picks up the site's "Browse" menu, which tagged every
    # book with Comics, Graphic Novels and the rest of the menu.
    genre_els = (soup.select('span.BookPageMetadataSection__genreButton a')
                 or soup.select('[data-testid="genresList"] a[href*="/genres/"]'))
    if genre_els:
        seen = set()
        genres = []
        for el in genre_els:
            name = el.get_text(strip=True)
            if name and name.lower() not in seen:
                seen.add(name.lower())
                genres.append(name)
        if genres:
            data['genres'] = genres

    # Goodreads URL for author
    data['goodreads_url'] = url

    return data if data.get('title') else None


def parse_kobo(soup, url):
    """Book data from a Kobo ebook or audiobook page. Only ever captured from
    the browser; there's no server-side fetch for Kobo."""
    data = {}

    title_el = soup.select_one('h1[data-testid="book-title"]')
    if title_el:
        data['title'] = title_el.get_text(strip=True)

    # Authors and series only from the book's own details: the rest of the
    # page has other books' (recommendations, "also by"). Without the block,
    # better none than wrong ones.
    details = soup.select_one('[data-testid="book-metadata-details"]')
    authors = []
    for el in details.select('a[href*="/author/"]') if details else []:
        name = el.get_text(strip=True)
        if name and name not in authors:
            authors.append(name)
    if authors:
        data['authors'] = authors

    # "Book 1 - Series Name": the number is in the group's label, the name in its link
    series_el = details.select_one('a[href*="/series/"]') if details else None
    if series_el:
        data['series_name'] = series_el.get_text(strip=True)
        data['series_url'] = urljoin(url, series_el.get('href', '')).split('?')[0]
        group = series_el.find_parent(attrs={'aria-label': True})
        m = re.search(r'Book\s+(\d+(?:\.\d+)?)', group.get('aria-label', '') if group else '')
        if m:
            data['series_number'] = float(m.group(1))

    desc_el = soup.select_one('[data-testid="rte-description-synopsis"]')
    if desc_el:
        data['description'] = get_text_with_linebreaks(desc_el)

    # The <img> carries the cover once rendered; a saved copy of the page
    # rewrites it to a local file, so fall back to the <source> beside it.
    img_el = soup.select_one('[data-testid="book-cover-container"] img')
    cover_url = img_el.get('src') if img_el else None
    if not cover_url or not re.match(r'^(https?:)?//', cover_url):
        source_el = soup.select_one('[data-testid="book-cover-container"] source')
        cover_url = source_el.get('srcset', '').split()[0] if source_el and source_el.get('srcset') else None
    if cover_url:
        data['cover_url'] = 'https:' + cover_url if cover_url.startswith('//') else cover_url

    pages_el = soup.select_one('[data-testid="book-details-stat-Book"]')
    if pages_el:
        m = re.search(r'(\d[\d,]*)\s*Pages', pages_el.get_text(' ', strip=True), re.IGNORECASE)
        if m:
            data['page_count'] = int(m.group(1).replace(',', ''))

    # The buy pad's price block: "$7.02 AUD", or during a sale
    # "Save 9 % List Price: $7.80 AUD . $7.02 AUD" — the price you'd pay last.
    # A pre-order's buy pad is laid out separately (buypad-state-preorder).
    price_el = soup.select_one('[data-testid="book-buy-pad"] [data-testid="price"], '
                               '[data-testid="buypad-state-preorder"] [data-testid="price"]')
    if price_el:
        text = price_el.get_text(' ', strip=True)
        prices = re.findall(r'([^\d\s]{0,4})\s*([\d,]+\.\d+)', text)
        if prices:
            data['currency'] = prices[-1][0]
            data['price'] = float(prices[-1][1].replace(',', ''))
            if len(prices) > 1 and 'list price' in text.lower():
                data['list_price'] = float(prices[0][1].replace(',', ''))

    # "Release date: Aug 11, 2026" in the details list
    for label in soup.find_all(string=re.compile(r'^\s*Release date:\s*$', re.IGNORECASE)):
        value = label.find_parent().find_next_sibling()
        release = parse_page_date(value.get_text(' ', strip=True)) if value else None
        if release:
            data['release_date'] = release
            break

    data['detected_format'] = 'Audiobook' if '/audiobook/' in url else 'Kobo'
    data['kobo_url'] = url

    return data if data.get('title') else None


def _json_scripts(soup, kind):
    """The parsed contents of a page's <script type="kind"> blocks, skipping
    any that don't parse."""
    found = []
    for script in soup.find_all('script', type=kind):
        try:
            found.append(json.loads(script.string or '', strict=False))
        except ValueError:
            continue
    return found


def parse_audible(soup, url):
    """Book data from an Audible audiobook page. Only ever captured from the
    browser, as Kobo pages are.

    The page carries its details as data: a schema.org Audiobook record
    (title, authors, narrators, length, date, cover, price) and the product
    metadata blocks (series). The narrators aren't authors, so they're left
    out."""
    data = {}

    record = None
    for block in _json_scripts(soup, 'application/ld+json'):
        for item in block if isinstance(block, list) else [block]:
            if isinstance(item, dict) and item.get('@type') == 'Audiobook':
                record = item
                break
        if record:
            break
    record = record or {}

    title_el = soup.select_one('adbl-title-lockup [slot="title"]')
    title = title_el.get_text(strip=True) if title_el else record.get('name')
    if title:
        data['title'] = title.strip()
    subtitle_el = soup.select_one('adbl-title-lockup [slot="subtitle"]')
    if subtitle_el and subtitle_el.get_text(strip=True):
        data['subtitle'] = subtitle_el.get_text(strip=True)

    authors = []
    for person in record.get('author') or []:
        name = (person.get('name') or '').strip() if isinstance(person, dict) else ''
        if name and name not in authors:
            authors.append(name)
    if authors:
        data['authors'] = authors

    if record.get('description'):
        data['description'] = get_text_with_linebreaks(BeautifulSoup(record['description'], 'html.parser'))

    # The cover's size is in its name ("._SL500_"); without it, it's full size
    cover = record.get('image')
    if cover:
        data['cover_url'] = re.sub(r'\._[A-Z]{2}[^/]*_(?=\.\w+$)', '', cover)

    length = parse_listening_length(record.get('duration'))
    release = record.get('datePublished')
    metadata = {}
    for block in _json_scripts(soup, 'application/json'):
        if isinstance(block, dict):
            metadata.update(block)
    if not length:
        length = parse_listening_length(metadata.get('duration'))
    if length:
        data['audio_minutes'] = length
    if release and re.fullmatch(r'\d{4}-\d{2}-\d{2}', release):
        data['release_date'] = release

    # "series": [{"part": "Book 2", "name": ..., "url": ...}]: the first is the book's own
    series = metadata.get('series') or []
    if series and isinstance(series[0], dict) and series[0].get('name'):
        data['series_name'] = series[0]['name'].strip()
        if series[0].get('url'):
            data['series_url'] = urljoin(url, series[0]['url']).split('?')[0]
        m = re.search(r'(\d+(?:\.\d+)?)', series[0].get('part') or '')
        if m:
            data['series_number'] = float(m.group(1))

    # Its genre and theme tags ("Fantasy", "LitRPG"); not moods ("Witty")
    genres = []
    for chip in soup.select('adbl-chip-group.product-topictag-impression adbl-chip'):
        name = chip.get_text(' ', strip=True)
        if re.search(r'/tag/(?:genre|theme)/', chip.get('href', '')) and name and name not in genres:
            genres.append(name)
    if genres:
        data['genres'] = genres

    offer = record.get('offers')
    offer = offer[0] if isinstance(offer, list) and offer else offer
    if isinstance(offer, dict):
        try:
            data['price'] = float(str(offer.get('price')).replace(',', ''))
            data['currency'] = offer.get('priceCurrency') or ''
        except (TypeError, ValueError):
            pass

    data['detected_format'] = 'Audiobook'
    data['audible_url'] = url

    return data if data.get('title') else None


# A book page on each site a page can be captured from, as (source, parser).
_BOOK_PAGES = [
    (re.compile(r'(^|\.)goodreads\.com$'), re.compile(r'^/(?:[a-z]{2}/)?book/show/\d+'), 'goodreads', parse_goodreads),
    (re.compile(r'(^|\.)amazon\.[a-z.]+$'), AMAZON_PRODUCT_PATH, 'amazon', parse_amazon),
    (re.compile(r'(^|\.)kobo\.com$'), re.compile(r'/(?:ebook|audiobook)/[^/]+'), 'kobo', parse_kobo),
    # audible.com, .co.uk, .com.au, .de, .co.jp…: a country code at most after the name
    (re.compile(r'(^|\.)audible\.(?:com|co|ca|de|fr|it|es|in)(?:\.[a-z]{2})?$'), re.compile(r'^/pd/(?:[^/]+/)?[A-Z0-9]{10}(?=[/?#]|$)'), 'audible', parse_audible),
]


def book_page_parser(url):
    """(source, parser) for a supported book page URL, or (None, None)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None, None
    if parsed.scheme not in ('http', 'https'):
        return None, None
    host = (parsed.hostname or '').lower()
    for host_re, path_re, source, parser in _BOOK_PAGES:
        if host_re.search(host) and path_re.search(parsed.path):
            return source, parser
    return None, None


def _parse_amazon_series_books(soup, base_url):
    """Every entry listed on an Amazon Kindle series page, in page order.

    Same shape as _parse_series_books so the monitor doesn't care which site a
    series came from."""
    books = []
    for item in soup.select('.series-childAsin-item'):
        link = item.select_one('a.itemBookTitle')
        heading = item.select_one('a.itemBookTitle h3')
        source = heading or link
        title = source.get_text(strip=True) if source else ''
        if not title:
            continue

        # The position sits in its own label, e.g. aria-label="Book 1".
        series_number = None
        position = item.select_one('.itemPositionLabel')
        if position:
            text = position.get('aria-label') or position.get_text(' ', strip=True)
            match = re.search(r'(\d+(?:\.\d+)?)', text)
            if match:
                series_number = float(match.group(1))

        href = link.get('href') if link else None
        if href:
            # Marketplace hosts differ (.com, .com.au), so resolve against the
            # page rather than assuming one. The ref_ tracking query is noise.
            href = urljoin(base_url, href).split('?')[0]

        books.append({'title': title, 'series_number': series_number, 'url': href})
    return books


def _parse_amazon_series_count(soup):
    """The headline "(N book series)" count, if the page states one."""
    for el in soup.select('.a-size-extra-large, #collection-masthead, .series-childAsin-count'):
        match = re.search(r'(\d+)\s*book series', el.get_text(' ', strip=True), re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def scrape_amazon_series_detail(url):
    """An Amazon series page in the same shape as its Goodreads counterpart, so
    either can drive series monitoring.

    Note this reads only what the page ships in its HTML. If Amazon ever holds
    part of a long series back for lazy loading, the tail — where new releases
    live — would be missing, so a stated count higher than the number of
    entries parsed is logged rather than passed over."""
    soup = fetch_page(url)
    books = _parse_amazon_series_books(soup, url)
    count = _parse_amazon_series_count(soup)
    if count is not None and books and count > len(books):
        logger.warning('Amazon series page %s says %d books but only %d are listed in the page',
                        url, count, len(books))
    return {'count': count, 'books': books}


def _parse_series_books(soup):
    """Every entry listed on a Goodreads series page, in page order.

    Returns [{'title', 'series_number', 'url'}]. series_number is None for
    entries Goodreads doesn't number; those are kept, since novellas and
    in-between instalments (#2.5) are still releases worth hearing about."""
    books = []
    for item in soup.select('.listWithDividers__item'):
        link = item.select_one('a[itemprop="url"]')
        name = item.select_one('[itemprop="name"]')
        title = (name or link).get_text(strip=True) if (name or link) else ''
        if not title:
            continue

        # The entry's position sits in its own heading, e.g. "Book 1", "Book 2.5".
        # Anything unparseable (omnibus ranges, "Books 1-3") leaves it unset.
        series_number = None
        heading = item.find('h3')
        if heading:
            match = re.search(r'Book\s+(\d+(?:\.\d+)?)\s*$', heading.get_text(' ', strip=True), re.IGNORECASE)
            if match:
                series_number = float(match.group(1))

        href = link.get('href') if link else None
        if href and href.startswith('/'):
            href = f'https://www.goodreads.com{href}'

        books.append({'title': title, 'series_number': series_number, 'url': href})
    return books


def scrape_goodreads_series_detail(url):
    """Both halves of a series page in one request: the headline work count and
    the list of entries. Used by the series monitor, which needs the titles to
    spot new releases and the count to keep the series record up to date."""
    soup = fetch_page(url)
    return {'count': _parse_series_count(soup), 'books': _parse_series_books(soup)}


def _parse_series_count(soup):
    count_el = soup.select_one('.responsiveSeriesHeader__subtitle, .seriesDesc')
    if count_el:
        match = re.search(r'(\d+)\s*(?:primary\s+)?works?', count_el.get_text(), re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def _series_page_count(read_detail, url):
    """The number of books a series page lists, from the same reading of the
    page the series monitor uses: its stated count, or failing that how many
    numbered entries it lists (all entries if none are numbered). None if the
    page couldn't be read; a site turning the request away still raises."""
    try:
        detail = read_detail(url)
    except ScrapeBlockedError:
        raise
    except Exception:
        logger.warning('Reading the series page %s failed', url, exc_info=True)
        return None
    if detail['count'] is not None:
        return detail['count']
    numbered = [b for b in detail['books'] if b['series_number'] is not None]
    return len(numbered) or len(detail['books']) or None


def scrape_amazon_series(url):
    """How many books an Amazon series page lists (see _series_page_count)."""
    return _series_page_count(scrape_amazon_series_detail, url)


def scrape_goodreads_series(url):
    """How many books a Goodreads series page lists (see _series_page_count)."""
    return _series_page_count(scrape_goodreads_series_detail, url)


def search_amazon_for_book(title, author):
    """Search Amazon for a book by title and author, return the first result URL."""
    from urllib.parse import quote_plus

    # Try Amazon AU first, then fall back to Amazon US
    search_query = f"{title} {author}".strip()
    domains = [
        ('amazon.com.au', 'https://www.amazon.com.au/s?k={}&i=digital-text'),
        ('amazon.com', 'https://www.amazon.com/s?k={}&i=digital-text'),
    ]

    for domain, url_template in domains:
        try:
            search_url = url_template.format(quote_plus(search_query))
            soup = fetch_page(search_url)

            # Find the first book result link
            result_link = soup.select_one('div[data-component-type="s-search-result"] h2 a')
            if result_link:
                href = result_link.get('href', '')
                if href:
                    if href.startswith('/'):
                        return f"https://www.{domain}{href}"
                    return href
        except ScrapeBlockedError:
            raise
        except Exception:
            logger.warning('Amazon search on %s failed', domain, exc_info=True)
            continue

    return None


def search_goodreads_for_book(title, author):
    """Search Goodreads for a book by title and author, return the first result URL."""
    from urllib.parse import quote_plus

    # Patterns that indicate junk listings rather than the actual book
    skip_patterns = ['book only', 'study guide', 'summary', 'workbook', 'analysis', 'notebook']

    def author_matches(known, result):
        """True if known and result authors share at least one significant word."""
        normalize = lambda s: re.sub(r'[^a-z0-9 ]', '', s.lower())
        known_tokens = {t for t in normalize(known).split() if len(t) > 2}
        result_tokens = {t for t in normalize(result).split() if len(t) > 2}
        return bool(known_tokens & result_tokens)

    # Use title only — Goodreads returns 0 results when author is included in the query
    search_url = f"https://www.goodreads.com/search?q={quote_plus(title)}"

    try:
        soup = fetch_page(search_url)

        # Check all result rows, skip junk listings
        rows = soup.select('table.tableList tr')
        for row in rows:
            title_el = row.select_one('a.bookTitle')
            if not title_el:
                continue

            result_title = title_el.get_text(strip=True).lower()

            # Skip junk listings by title
            if any(pattern in result_title for pattern in skip_patterns):
                continue

            # Skip results with 0 ratings (usually spam/junk entries)
            rating_el = row.select_one('span.minirating')
            if rating_el:
                if '0 ratings' in rating_el.get_text(strip=True):
                    continue

            href = title_el.get('href', '')
            if not href:
                continue

            # If we know the author, verify it matches before accepting
            if author:
                author_el = row.select_one('a.authorName')
                result_author = author_el.get_text(strip=True) if author_el else ''
                if not author_matches(author, result_author):
                    continue

            if href.startswith('/'):
                return f"https://www.goodreads.com{href}"
            return href
    except ScrapeBlockedError:
        raise
    except Exception:
        logger.warning('Goodreads search for %r failed', title, exc_info=True)

    return None
