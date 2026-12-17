"""WSGI entrypoint for production servers (Gunicorn)."""

from backend.app import create_app

app = create_app(start_worker=True)
