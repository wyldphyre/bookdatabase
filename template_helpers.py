"""Template filters and globals, registered on the app by create_app (and on
the small test apps, so their pages render the same)."""
import os
from datetime import date, timedelta

from flask import url_for

from utils import THUMB_SUBFOLDER, format_duration, http_url, is_plain_file_name


def register_template_helpers(app, app_version):
    @app.context_processor
    def inject_version():
        return {'app_version': app_version}

    @app.template_global('tomorrow')
    def tomorrow():
        """Tomorrow as YYYY-MM-DD: the earliest release date a book can be
        given, being one that isn't out yet."""
        return (date.today() + timedelta(days=1)).isoformat()

    @app.template_global('cover_thumb_url')
    def cover_thumb_url(filename):
        """URL of a cover's thumbnail for list/grid pages, falling back to the
        original when no thumb exists (small originals never get one)."""
        if is_plain_file_name(filename) and \
                os.path.exists(os.path.join(app.config['UPLOAD_FOLDER'], THUMB_SUBFOLDER, filename)):
            return url_for('static', filename=f'uploads/{THUMB_SUBFOLDER}/{filename}')
        return url_for('static', filename=f'uploads/{filename}')

    # Template filters
    @app.template_filter('sort_by')
    def sort_by_filter(items, attribute, default=float('inf')):
        """Sort items by attribute, treating None as the default value."""
        return sorted(items, key=lambda x: getattr(x, attribute) if getattr(x, attribute) is not None else default)

    @app.template_filter('unique_series_count')
    def unique_series_count_filter(books):
        """Count unique series from a list of books."""
        series_ids = {book.series_id for book in books if book.series_id is not None}
        return len(series_ids)

    @app.template_filter('days_since')
    def days_since_filter(date):
        """Calculate days since a given date."""
        if not date:
            return None
        from datetime import date as date_type
        today = date_type.today()
        if hasattr(date, 'date'):
            date = date.date()
        return (today - date).days

    @app.template_filter('days_between')
    def days_between_filter(start_date, end_date):
        """Calculate days between two dates."""
        if not start_date or not end_date:
            return None
        if hasattr(start_date, 'date'):
            start_date = start_date.date()
        if hasattr(end_date, 'date'):
            end_date = end_date.date()
        return (end_date - start_date).days

    @app.template_filter('safe_href')
    def safe_href_filter(url):
        """A stored link, for an href, only if it's http or https; '#'
        otherwise. Links are checked when saved, but some come from store
        pages (series monitoring) or from before that check."""
        return http_url(url) or '#'

    @app.template_filter('duration')
    def duration_filter(minutes):
        """Minutes as hours and minutes: "3h 12m", "45m", "11h"."""
        if minutes is None:
            return ''
        return format_duration(minutes)

    @app.template_filter('num')
    def num_filter(value):
        """Display a number without trailing .0"""
        if value is None:
            return ''
        if value == int(value):
            return str(int(value))
        return str(value)

