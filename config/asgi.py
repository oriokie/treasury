"""
ASGI config for config project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/asgi/
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

application = get_asgi_application()

# As in config/wsgi.py: only processes that serve pages run the in-app
# Telegram poller (when switched on); management commands never import this.
try:
    from core.services.telegram_poller import start_in_app_poller
    start_in_app_poller()
except Exception:  # noqa: BLE001 - the site must start whatever happens here
    pass
