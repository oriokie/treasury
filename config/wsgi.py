"""
WSGI config for config project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

application = get_wsgi_application()

# Only processes that serve pages run the in-app Telegram poller (when it is
# switched on in Settings); management commands never import this module.
try:
    from core.services.telegram_poller import start_in_app_poller
    start_in_app_poller()
except Exception:  # noqa: BLE001 - the site must start whatever happens here
    pass
