"""
ASGI config for uasam project.
"""

import os

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'uasam.settings')

try:
    from telemetry import setup_telemetry
    setup_telemetry(os.getenv("OTEL_SERVICE_NAME", "otas-uasam"))
except Exception:
    pass

from django.core.asgi import get_asgi_application

application = get_asgi_application()
