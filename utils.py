import io
import os
import math
import re
import csv
import socket
import logging
import ipaddress
import threading
from datetime import datetime, time
from urllib.parse import urlparse, urljoin

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

THUMB_SUBFOLDER = 'thumbs'
# 2x the ~200px-wide grid cards, so thumbs stay sharp on hidpi screens
THUMB_MAX_SIZE = (400, 640)

# Which formats Pillow is allowed to decode. Pillow identifies a file by its
# magic bytes, not its name, and will open 43 formats out of the box — AVIF,
# PSD, TIFF, EPS, DDS and so on. ALLOWED_EXTENSIONS only constrains a file's
# *name*; whatever is really inside it is what chooses the decoder. New covers
# are checked with cover_image_extension before they're saved, but anything
# opened later (thumbnails) is still held to these formats.
#
# Naming the formats is Pillow's own documented way to shut that down, and it
# is the advised workaround for CVE-2026-25990, an out-of-bounds write reached
# by opening a crafted PSD. Matches ALLOWED_EXTENSIONS; every cover currently
# stored is JPEG or PNG, so nothing existing loses its thumbnail.
COVER_IMAGE_FORMATS = ['JPEG', 'PNG', 'GIF', 'WEBP']
COVER_EXTENSIONS = {'JPEG': '.jpg', 'PNG': '.png', 'GIF': '.gif', 'WEBP': '.webp'}


class NotACoverImageError(ValueError):
    """A would-be cover that isn't a JPEG, PNG, GIF or WebP image."""


def cover_image_extension(content, content_type='', from_link=False):
    """The extension to save a cover's bytes under ('.jpg', '.png', ...),
    from what they actually are rather than their name, link or claimed
    content type. Raises NotACoverImageError for anything else.

    The usual culprit is a book's page saved in place of its cover, when the
    book's link went in the Cover Image URL field: it was once saved as a .jpg
    that no browser could show."""
    from PIL import Image
    try:
        with Image.open(io.BytesIO(content), formats=COVER_IMAGE_FORMATS) as img:
            image_format = img.format
            img.verify()
        return COVER_EXTENSIONS[image_format]
    except Exception:
        pass
    looks_like_html = ('html' in (content_type or '').lower()
                       or content[:1024].lstrip().lower().startswith((b'<!doctype html', b'<html')))
    if looks_like_html and from_link:
        raise NotACoverImageError('That link is to a web page, not an image. Use the address of the cover '
                                  'picture itself: right-click the cover and choose Copy Image Address.')
    raise NotACoverImageError("That isn't a JPEG, PNG, GIF or WebP image.")


def thumb_path(upload_folder, filename):
    return os.path.join(upload_folder, THUMB_SUBFOLDER, filename)


def generate_thumbnail(upload_folder, filename):
    """Create a small copy of a cover for list/grid pages, keeping the same
    filename under uploads/thumbs/. Originals that already fit THUMB_MAX_SIZE
    get no thumb — cover_thumb_url falls back to the original. Returns True
    if a thumb was written. Thumbnailing is best-effort: any unreadable or
    hostile image (including Pillow's DecompressionBombError, which is not an
    OSError) is skipped rather than failing the book save or killing the
    backfill thread — the page falls back to the original.

    Only COVER_IMAGE_FORMATS are decoded, so a file that is really something
    else wearing a .jpg name is refused here rather than handed to whichever
    of Pillow's decoders its magic bytes point at."""
    from PIL import Image
    dst = thumb_path(upload_folder, filename)
    try:
        with Image.open(os.path.join(upload_folder, filename),
                        formats=COVER_IMAGE_FORMATS) as img:
            if img.width <= THUMB_MAX_SIZE[0] and img.height <= THUMB_MAX_SIZE[1]:
                return False
            img.thumbnail(THUMB_MAX_SIZE)
            if dst.lower().endswith(('.jpg', '.jpeg')) and img.mode not in ('RGB', 'L'):
                img = img.convert('RGB')
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            img.save(dst, quality=80)
            return True
    except Exception:
        logger.debug('No thumbnail made for %s', filename, exc_info=True)
        return False


def delete_thumbnail(upload_folder, filename):
    if not is_plain_file_name(filename):
        return
    path = thumb_path(upload_folder, filename)
    if os.path.exists(path):
        os.remove(path)


_backfill_lock = threading.Lock()


def backfill_thumbnails(upload_folder):
    """Generate any missing thumbnails and prune thumbs whose original is
    gone. Cheap when everything is up to date (header reads only), so it's
    safe to run at every startup and after an import. Serialized under a
    lock so an import-triggered run can't race a still-running startup run,
    and the prune tolerates files vanishing between listdir and remove."""
    with _backfill_lock:
        made = 0
        thumbs_dir = os.path.join(upload_folder, THUMB_SUBFOLDER)
        try:
            os.makedirs(thumbs_dir, exist_ok=True)
            for entry in os.listdir(thumbs_dir):
                if not os.path.isfile(os.path.join(upload_folder, entry)):
                    try:
                        os.remove(os.path.join(thumbs_dir, entry))
                    except OSError:
                        pass
            for entry in os.listdir(upload_folder):
                if entry.startswith('.') or not allowed_file(entry):
                    continue
                if os.path.isfile(os.path.join(upload_folder, entry)) and \
                        not os.path.exists(thumb_path(upload_folder, entry)):
                    if generate_thumbnail(upload_folder, entry):
                        made += 1
            if made:
                logger.info('Thumbnails: made %d missing thumbnail(s)', made)
        except FileNotFoundError:
            # An import wiped the folder out from under us mid-run; the
            # post-import backfill will regenerate everything.
            return


def start_thumbnail_backfill(upload_folder):
    threading.Thread(target=backfill_thumbnails, args=(upload_folder,), daemon=True, name='thumbnails').start()


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def parse_date(date_str):
    """Parse date string to datetime object."""
    if not date_str:
        return None
    try:
        dt = datetime.strptime(date_str, '%Y-%m-%d')
        if dt.year < 1900 or dt.year > datetime.now().year + 2:
            return None
        return dt
    except ValueError:
        return None


def format_duration(minutes):
    """Minutes as hours and minutes, to the nearest minute: "3h 12m", "45m",
    "11h"."""
    hours, mins = divmod(round(minutes), 60)
    if hours and mins:
        return f'{hours}h {mins}m'
    return f'{hours}h' if hours else f'{mins}m'


def parse_duration(hours_text, minutes_text):
    """Minutes from separate hours and minutes boxes. Either may be blank (as
    0), but not both: None then, and for anything that isn't a whole number
    of zero or more."""
    hours_text, minutes_text = (hours_text or '').strip(), (minutes_text or '').strip()
    if not hours_text and not minutes_text:
        return None
    total = 0
    for text, size in ((hours_text, 60), (minutes_text, 1)):
        if not text:
            continue
        if not text.isdecimal():
            return None
        total += int(text) * size
    return total


def parse_date_time(date_str, time_str, keep=None):
    """A date with an optional time of day (HH:MM, from a time input), or
    None without a valid date. With no time it's midnight, which stands for
    "no time of day". If it's `keep` to the minute, `keep` is returned, so
    saving a form doesn't drop the seconds of a time it only showed."""
    moment = parse_date(date_str)
    if moment is None:
        return None
    time_str = (time_str or '').strip()
    if time_str:
        try:
            clock = datetime.strptime(time_str[:5], '%H:%M').time()
        except ValueError:
            clock = None
        if clock is not None:
            moment = datetime.combine(moment.date(), clock)
    if keep is not None and keep.replace(second=0, microsecond=0) == moment:
        return keep
    return moment


def days_between(start, finish):
    """Calendar days from one date to another, ignoring times of day: a read
    from 20:30 one evening to the next morning took a day, not none."""
    as_day = lambda value: value.date() if hasattr(value, 'date') else value
    return (as_day(finish) - as_day(start)).days


def finishes_before(start, finish):
    """Whether a read's finish comes before its start. Midnight means no
    time of day, so when either has none only the days are compared: a read
    started at 20:30 can finish that same day without a time."""
    if start is None or finish is None:
        return False
    if start.time() == time() or finish.time() == time():
        return finish.date() < start.date()
    return finish < start


def parse_id_list(text):
    """The ids in a comma-separated list ("3,17, 42"), skipping anything that
    isn't one."""
    return [int(x) for x in (text or '').split(',') if x.strip().isdecimal()]


def parse_float(value):
    """Parse string to float, return None if invalid. 'nan' and 'inf' parse
    as floats but aren't numbers anything here can use (round() raises on
    them), so they count as invalid too."""
    if not value:
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def form_link(form, field, label, warnings):
    """A link field from a submitted form, tidied by clean_external_url.
    Anything that isn't an http or https address (a javascript: link, say)
    is left out, with a warning added, since links are shown as clickable."""
    text = (form.get(field) or '').strip()
    if not text:
        return None
    link = http_url(clean_external_url(text))
    if not link:
        warnings.append(f'The {label} wasn\'t saved: a link has to start with http:// or https://')
    return link


def http_url(value):
    """The link if it's an http or https address, else None. Links are shown
    as clickable, so anything else (a javascript: link, say) is never kept or
    shown as one."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = urlparse(value.strip())
    except ValueError:
        return None
    return value.strip() if parsed.scheme in ('http', 'https') and parsed.netloc else None


def parse_tag_list(text):
    """Split pasted text into tag names: one per line, comma-separated, or
    tab-separated (a row copied from a spreadsheet), in any mix. Commas always
    separate, since no tag uses one, but a quoted "A, B" stays whole for CSV
    that needs it. Names are trimmed, and repeats dropped case-insensitively,
    keeping the first spelling and the pasted order."""
    names, seen = [], set()
    for row in csv.reader(text.splitlines(), skipinitialspace=True):
        for field in row:
            for name in field.split('\t'):
                name = name.strip()
                if name and name.lower() not in seen:
                    seen.add(name.lower())
                    names.append(name)
    return names


def validate_rating(rating):
    """Validate rating is an integer between 1-5."""
    if rating is None:
        return None
    rating = round(rating)
    if rating < 1 or rating > 5:
        return None
    return float(rating)


# Where an Amazon product link keeps the ASIN: /dp/B0..., /dp/product/B0...,
# /gp/product/B0..., and /gp/aw/d/B0... (the mobile site's links).
AMAZON_PRODUCT_PATH = re.compile(r'/(?:dp(?:/product)?|gp/product|gp/aw/d)/([A-Za-z0-9]{10})(?=[/?#]|$)')


def amazon_asin(url):
    """The ASIN in an Amazon product link (upper-cased), or None. The same
    book has the same ASIN on every Amazon site, so it's what links are
    matched on; Book.amazon_asin and PriceWatch.asin store it."""
    m = AMAZON_PRODUCT_PATH.search(url or '')
    return m.group(1).upper() if m else None


def clean_external_url(url):
    """Strip tracking/search cruft from Goodreads, Amazon, StoryGraph, Kobo and
    Audible URLs.

    Amazon links are canonicalized to a bare https://domain/dp/ASIN form.
    Goodreads/StoryGraph/Kobo/Audible links keep their path (it's a
    meaningful id, not tracking) but lose the query string and fragment.
    Unrecognized domains are returned unchanged.
    """
    if not url:
        return url
    url = url.strip()
    if not url:
        return url
    try:
        parsed = urlparse(url)
    except ValueError:
        return url

    host = (parsed.hostname or '').lower()

    if 'amazon.' in host:
        asin = amazon_asin(parsed.path)
        if asin:
            return f'{parsed.scheme}://{parsed.netloc}/dp/{asin}'
        return parsed._replace(query='', fragment='').geturl()

    if any(site in host for site in ('goodreads.com', 'thestorygraph.com', 'kobo.com', 'audible.')):
        return parsed._replace(query='', fragment='').geturl()

    return url


class UnsafeURLError(ValueError):
    """A URL the app won't fetch: not http/https, or not a public internet address."""


def is_public_url(url):
    """True only for an http/https URL whose host resolves to public internet
    addresses, and nothing else.

    Every page or image the app fetches from a link goes through this (each
    redirect too), so a link can't point the server at something on your own
    network: a router's admin page, another container, the app itself. Every
    address the name resolves to has to be public, so a name with one public
    and one private address is refused rather than left to chance."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return False
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80),
                                   proto=socket.IPPROTO_TCP)
        for info in infos:
            addr = ipaddress.ip_address(info[4][0].split('%')[0])
            if addr.version == 6 and addr.ipv4_mapped:
                addr = addr.ipv4_mapped
            if not addr.is_global or addr.is_multicast:
                logger.warning('Refused URL %s: %s is not a public address', url, addr)
                return False
        return bool(infos)
    except Exception:
        logger.warning('Refused URL %s: could not resolve it', url, exc_info=True)
        return False


def check_public_url(url):
    """Raise UnsafeURLError unless is_public_url(url)."""
    if not is_public_url(url):
        raise UnsafeURLError(f'Not fetched: {url} isn\'t a public web address')


# How many redirects a fetch follows, each one checked like the first
MAX_REDIRECTS = 5


MAX_COVER_DOWNLOAD_BYTES = 10 * 1024 * 1024  # 10MB


def fetch_cover_image(url, max_redirects=MAX_REDIRECTS):
    """Download a cover image, re-validating every redirect hop against
    is_public_url and capping the download size.

    Returns (content_bytes, content_type). Raises ValueError (UnsafeURLError
    for an address that isn't public) on an unsafe URL / too many redirects /
    oversized file, and requests exceptions on network errors."""
    import requests

    for _ in range(max_redirects + 1):
        check_public_url(url)
        response = requests.get(url, timeout=10, stream=True, allow_redirects=False)
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get('location')
            if not location:
                raise ValueError('Redirect without a location header')
            url = urljoin(url, location)
            continue
        response.raise_for_status()

        chunks = []
        size = 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            size += len(chunk)
            if size > MAX_COVER_DOWNLOAD_BYTES:
                raise ValueError('Image is too large (over 10MB)')
            chunks.append(chunk)
        return b''.join(chunks), response.headers.get('content-type', '')

    raise ValueError('Too many redirects')


def is_plain_file_name(name):
    """Whether a stored cover name is just a file name in the uploads folder,
    with no directory part that could lead out of it. Covers the app saves
    always are; an imported backup's might not be."""
    return (isinstance(name, str) and name != '' and not name.startswith('.')
            and '/' not in name and '\\' not in name and '\0' not in name
            and os.path.basename(name) == name)


def cover_file_path(upload_folder, name):
    """Path of a cover in the uploads folder, or None if the name isn't a
    plain file name (see is_plain_file_name)."""
    return os.path.join(upload_folder, name) if is_plain_file_name(name) else None


# Host names the app answers to without being told (see host_allowed)
LOCAL_HOST_SUFFIXES = ('.localhost', '.local', '.lan', '.home', '.home.arpa', '.internal', '.localdomain')


def request_host_name(host):
    """The name part of a Host header: 'nas:5001' -> 'nas', '[::1]:5001' -> '::1'."""
    host = (host or '').strip().lower()
    if host.startswith('['):
        return host[1:host.find(']')] if ']' in host else host[1:]
    if host.count(':') == 1:
        host = host.split(':', 1)[0]
    return host.rstrip('.')


def host_allowed(name, extra_hosts=()):
    """Whether the app should answer a request addressed to this host name.

    The defence against DNS rebinding: a hostile web page can point its own
    domain name at this app's address, and then the browser treats the app
    as part of that page's site, passing the cross-site check. Such a request
    still names the hostile domain in its Host header, so it's refused here.

    Answered without any setting: an IP address, localhost, a bare machine
    name ("nas"), and names under the local-only suffixes (.local, .lan,
    .home.arpa and so on), none of which an outside site can control. Any
    other name has to be listed in extra_hosts (ALLOWED_HOSTS): exactly, or
    as ".example.com" for that domain and everything under it."""
    name = (name or '').lower()
    if not name:
        return False
    for entry in extra_hosts:
        entry = entry.strip().lower()
        if entry and (name == entry or (entry.startswith('.') and (name.endswith(entry) or name == entry[1:]))):
            return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return name == 'localhost' or '.' not in name or name.endswith(LOCAL_HOST_SUFFIXES)
