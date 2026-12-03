"""Entry point for gunicorn on Cloud Run: `gunicorn wsgi:app`."""
from app import create_app

app = create_app()
