"""The in-app Telegram poller runs only in processes that serve pages, and
only one of them polls per server."""
import os
import tempfile
from unittest import mock

from django.apps import apps
from django.test import SimpleTestCase

from core.services import telegram_poller


class PollerStartTests(SimpleTestCase):
    def test_a_management_command_never_starts_the_poller(self):
        with mock.patch.object(telegram_poller, "start_in_app_poller") as start, \
                mock.patch("sys.argv", ["manage.py", "backup_db"]):
            apps.get_app_config("core").ready()
        start.assert_not_called()

    def test_only_one_process_on_the_server_holds_the_polling_lock(self):
        path = os.path.join(tempfile.mkdtemp(), "t.lock")
        first = telegram_poller.take_server_lock(path)
        self.assertTrue(first)
        self.assertIsNone(telegram_poller.take_server_lock(path))   # another worker waits
        first.close()                                               # the holder stops
        second = telegram_poller.take_server_lock(path)
        self.assertTrue(second)
        second.close()
