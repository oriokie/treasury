"""Table headers marked for screen readers (G3).

A screen reader reads a cell's column name out with it only when the header
cell says which way it points. Every <th> inside a <thead> carries scope="col";
new tables are held to the same rule here.
"""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

TEMPLATES = Path(settings.BASE_DIR) / "templates"


class HeaderScopeTests(SimpleTestCase):
    def test_every_column_header_has_a_scope(self):
        missing = []
        for path in TEMPLATES.rglob("*.html"):
            text = path.read_text()
            for head in re.findall(r"<thead\b.*?</thead>", text, flags=re.S):
                for th in re.findall(r"<th(?=[\s>])[^>]*>", head):
                    if "scope=" not in th:
                        missing.append(f"{path.relative_to(TEMPLATES)}: {th}")
        self.assertEqual(missing, [], "add scope=\"col\" to:\n" + "\n".join(missing[:20]))
