"""WSGI entry point – used by gunicorn (Linux / Docker).

Run with:  gunicorn config.wsgi:application --workers 3 --bind 0.0.0.0:8000
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

application = get_wsgi_application()
