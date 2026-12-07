"""ASGI entry point – used by uvicorn (works on Windows).

Run with:  uvicorn config.asgi:application --reload
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

application = get_asgi_application()
