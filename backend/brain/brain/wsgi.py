"""
WSGI config for brain project.
"""

import os

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'brain.settings')

try:
    from telemetry import setup_telemetry
    setup_telemetry(os.getenv("OTEL_SERVICE_NAME", "otas-brain"))
except Exception:
    pass

from django.core.wsgi import get_wsgi_application

application = get_wsgi_application()
