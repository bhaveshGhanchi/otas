"""
WSGI config for uasam project.
"""

import os

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'uasam.settings')

try:
    from telemetry import setup_telemetry
    setup_telemetry(os.getenv("OTEL_SERVICE_NAME", "otas-uasam"))
except Exception:
    pass

from django.core.wsgi import get_wsgi_application

application = get_wsgi_application()
