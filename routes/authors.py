import logging
from itertools import groupby

from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from sqlalchemy.orm import subqueryload
from models import db, Book, Author, AuthorGender, AuthorInfoSuggestion, Tag
from utils import form_link, http_url, parse_id_list
from author_info import lookup_author_info

authors_bp = Blueprint('authors', __name__)

logger = logging.getLogger(__name__)


@authors_bp.route('/authors', endpoint='author_list')
def author_list():
    search = request.args.get('search', '').strip()
    filter_type = request.args.get('filter', 'all')
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 25, type=int)
    if per_page not in [10, 25, 50, 100]:
        per_page = 25
    if filter_type not in ('all', 'unknown_gender'):
        filter_type = 'all'
    query = Author.query.options(subqueryload(Author.books)).filter_by(alias_of_id=None)
    if search:
        query = query.filter(Author.name.ilike(f'%{search}%'))
    if filter_type == 'unknown_gender':
        # No gender set, or explicitly set to the 'Unknown' gender
        conditions = [Author.gender_id.is_(None)]
        unknown = AuthorGender.query.filter(db.func.lower(AuthorGender.name) == 'unknown').first()
        if unknown:
            conditions.append(Author.gender_id == unknown.id)
        query = query.filter(db.or_(*conditions))
    authors = query.order_by(Author.name).paginate(page=page, per_page=per_page, error_out=False)
    return render_template('authors/list.html', authors=authors, search=search, per_page=per_page, filter_type=filter_type)


@authors_bp.route('/authors/<int:id>', endpoint='author_detail')
def author_detail(id):
    author = Author.query.options(
        subqueryload(Author.books).subqueryload(Book.reads),
        subqueryload(Author.books).joinedload(Book.series),
        subqueryload(Author.books).subqueryload(Book.bundle_children)
    ).get_or_404(id)
    sorted_books = sorted(author.books, key=lambda b: (
        b.series.name.lower() if b.series else '\xff',
        b.series_number or 0,
        b.title.lower()
    ))
    book_groups = []
    for _, group_iter in groupby(sorted_books, key=lambda b: b.series_id):
        group_books = list(group_iter)
        book_groups.append((group_books[0].series, group_books))
    return render_template('authors/detail.html', author=author, book_groups=book_groups)


@authors_bp.route('/authors/new', methods=['GET', 'POST'], endpoint='author_new')
def author_new():
    if request.method == 'POST':
        return save_author(None)

    genders = AuthorGender.query.all()
    authors = Author.query.filter_by(alias_of_id=None).order_by(Author.name).all()
    return render_template('authors/form.html', author=None, genders=genders, authors=authors)


@authors_bp.route('/authors/<int:id>/edit', methods=['GET', 'POST'], endpoint='author_edit')
def author_edit(id):
    author = db.get_or_404(Author, id)
    if request.method == 'POST':
        return save_author(author)

    genders = AuthorGender.query.all()
    # Exclude self from alias options
    authors = Author.query.filter(Author.id != id, Author.alias_of_id.is_(None)).order_by(Author.name).all()
    return render_template('authors/form.html', author=author, genders=genders, authors=authors)


def _main_author_id(author, alias_of_id, warnings):
    """The main author this one is a pen name of, checked. The form only
    offers main authors other than this one, but nothing else stops a posted
    id: an author made a pen name of itself drops out of the Authors list
    (which lists main authors) with no way back from the form. Pen names are
    one level deep (statistics fold a pen name into its main author, once),
    so naming a pen name means its main author."""
    if not alias_of_id:
        return None
    target = db.session.get(Author, alias_of_id)
    if target and target.alias_of_id:
        target = target.alias_of
    if not target or target.id == author.id:
        warnings.append('The pen name link wasn\'t saved: an author can\'t be a pen name of itself')
        return None
    return target.id


def save_author(author):
    """Save a new or existing author."""
    is_new = author is None
    if is_new:
        author = Author()

    author.name = request.form.get('name', '').strip()
    if not author.name:
        flash('Name is required', 'error')
        return redirect(request.url)

    author.pronouns = request.form.get('pronouns', '').strip() or None
    author.gender_id = request.form.get('gender_id', type=int) or None
    warnings = []
    author.goodreads_url = form_link(request.form, 'goodreads_url', 'Goodreads link', warnings)
    author.amazon_url = form_link(request.form, 'amazon_url', 'Amazon link', warnings)
    author.storygraph_url = form_link(request.form, 'storygraph_url', 'StoryGraph link', warnings)
    # The website keeps its query string (it's whatever the author's site
    # needs), so only the http/https check applies
    website = request.form.get('website', '').strip()
    author.website = http_url(website)
    if website and not author.website:
        warnings.append('The website wasn\'t saved: a link has to start with http:// or https://')
    author.notes = request.form.get('notes', '').strip() or None
    author.alias_of_id = _main_author_id(author, request.form.get('alias_of_id', type=int), warnings)

    # Handle tags
    tag_ids = request.form.getlist('tags')
    author.tags = Tag.query.filter(Tag.id.in_(tag_ids)).all() if tag_ids else []

    if is_new:
        db.session.add(author)
    elif author.alias_of_id:
        # Now a pen name itself, so its own pen names move to its main author
        Author.query.filter_by(alias_of_id=author.id).update({'alias_of_id': author.alias_of_id})
    db.session.commit()
    logger.info('%s author %d %r', 'Added' if is_new else 'Updated', author.id, author.name)
    flash('Author saved successfully', 'success')
    for message in warnings:
        flash(message, 'warning')
    return redirect(url_for('authors.author_detail', id=author.id))


@authors_bp.route('/authors/search', endpoint='author_search')
def author_search():
    """Search authors for the book form's author picker."""
    query = request.args.get('q', '').strip()
    exclude_ids = parse_id_list(request.args.get('exclude'))

    if len(query) < 1:
        return ''

    authors = Author.query.filter(
        Author.alias_of_id.is_(None),
        Author.name.ilike(f'%{query}%')
    )
    if exclude_ids:
        authors = authors.filter(~Author.id.in_(exclude_ids))

    authors = authors.order_by(Author.name).limit(10).all()
    return render_template('books/_author_search_results.html', authors=authors, query=query)


@authors_bp.route('/authors/quick-add', methods=['POST'], endpoint='author_quick_add')
def author_quick_add():
    """Quick add an author via htmx from the book form."""
    name = request.form.get('name', '').strip()
    if not name:
        return '<p class="error">Name is required</p>', 400

    author = Author.query.filter(db.func.lower(Author.name) == name.lower()).first()
    if not author:
        author = Author(name=name)
        db.session.add(author)
        db.session.commit()

    # Return the new author as a selected chip
    return render_template('books/_author_chip.html', author=author)


@authors_bp.route('/authors/lookup-info', methods=['POST'], endpoint='author_lookup_info')
def author_lookup_info():
    """Live gender/pronoun lookup for the author form. A POST, so only this
    app's pages can make it fetch the website it's given."""
    name = request.form.get('name', '').strip()
    if not name:
        return jsonify({'error': 'Enter the author name first'}), 400

    goodreads_url = request.form.get('goodreads_url', '').strip() or None
    website = request.form.get('website', '').strip() or None

    try:
        info = lookup_author_info(name, goodreads_url, website)
    except Exception as e:
        logger.warning('Author info lookup for %r failed', name, exc_info=True)
        return jsonify({'error': f'Lookup failed: {e}'}), 500

    if not info:
        return jsonify({'error': 'No clear evidence found — best left blank'}), 404

    gender = None
    if info['gender']:
        gender = AuthorGender.query.filter(
            db.func.lower(AuthorGender.name) == info['gender'].lower()).first()

    return jsonify({
        'gender_id': gender.id if gender else None,
        'gender': gender.name if gender else None,
        'pronouns': info['pronouns'],
        'evidence': info['evidence'],
        'source_url': info['source_url'],
    })


@authors_bp.route('/authors/<int:id>/delete', methods=['DELETE', 'POST'], endpoint='author_delete')
def author_delete(id):
    author = db.get_or_404(Author, id)
    # Remove author from books (but don't delete books)
    author.books = []
    # Update any aliases pointing to this author
    Author.query.filter_by(alias_of_id=id).update({'alias_of_id': None})
    # Remove any pending info suggestion
    AuthorInfoSuggestion.query.filter_by(author_id=id).delete()
    name = author.name
    db.session.delete(author)
    db.session.commit()
    logger.info('Deleted author %d %r', id, name)
    flash('Author deleted successfully', 'success')

    if request.headers.get('HX-Request'):
        return '', 200, {'HX-Redirect': url_for('authors.author_list')}
    return redirect(url_for('authors.author_list'))
