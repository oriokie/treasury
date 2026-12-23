"""Show, or write, which module every named URL belongs to (core/modules.py).

    python manage.py module_map            # print it
    python manage.py module_map --write    # update core/module_urls.txt

core.test_modules compares the live map with core/module_urls.txt, so a new
page, or one that moves module, needs this file regenerated in the same
change, and the diff shows the reviewer which module it landed in.
"""
from pathlib import Path

from django.core.management.base import BaseCommand

SNAPSHOT = Path(__file__).resolve().parents[2] / "module_urls.txt"
HEADER = ("# Module of every named URL (core/modules.py). Regenerate with\n"
          "#   python manage.py module_map --write\n")


def render():
    from core.modules import url_module_map
    return HEADER + "".join(f"{name} {mod}\n"
                            for name, mod in url_module_map().items())


class Command(BaseCommand):
    help = "Print or write the URL -> module map (core/module_urls.txt)."

    def add_arguments(self, parser):
        parser.add_argument("--write", action="store_true")

    def handle(self, *args, **opts):
        text = render()
        if opts["write"]:
            SNAPSHOT.write_text(text)
            self.stdout.write(f"wrote {SNAPSHOT}")
        else:
            self.stdout.write(text)
