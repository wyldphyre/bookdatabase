"""A Flask app for the tests: every blueprint and the template helpers on a
throwaway in-memory database, without app.py's startup work (the real
database, migrations, background schedulers).

Shared by the test modules; not one itself."""
import os
import tempfile

from flask import Flask

from models import db
from template_helpers import register_template_helpers

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_test_app(upload_folder=None, database_uri='sqlite://'):
    app = Flask('app', root_path=REPO)
    app.config.update(SQLALCHEMY_DATABASE_URI=database_uri, SECRET_KEY='test', TESTING=True,
                      UPLOAD_FOLDER=upload_folder or tempfile.mkdtemp(), APP_VERSION='test')
    db.init_app(app)
    from routes.books import books_bp
    from routes.authors import authors_bp
    from routes.series import series_bp
    from routes.queue import queue_bp
    from routes.search import search_bp
    from routes.system import system_bp
    from routes.price_watch import price_watch_bp
    from routes.api import api_bp
    from routes.journal import journal_bp
    for blueprint in (books_bp, authors_bp, series_bp, queue_bp, search_bp, system_bp, price_watch_bp, api_bp,
                      journal_bp):
        app.register_blueprint(blueprint)
    register_template_helpers(app, 'test')
    return app
