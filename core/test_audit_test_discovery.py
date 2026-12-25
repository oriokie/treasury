"""The shadowing checker must detect lost tests without importing test modules."""
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase

from core.audit_test_discovery import scan, shadowed_definitions


class AuditTestDiscoveryTests(SimpleTestCase):
    def test_duplicate_classes_and_methods_are_reported(self):
        source = '''class WorkflowTests:
    def test_post(self): pass
    def test_post(self): pass
class WorkflowTests:
    pass
async def test_async(): pass
async def test_async(): pass
'''
        self.assertEqual(shadowed_definitions(source), [
            ('WorkflowTests', (1, 4)),
            ('WorkflowTests.test_post', (2, 3)),
            ('test_async', (6, 7)),
        ])

    def test_identical_method_names_in_different_classes_are_fine(self):
        source = '''class CashTests:
    def test_post(self): pass
class CreditTests:
    def test_post(self): pass
'''
        self.assertEqual(shadowed_definitions(source), [])

    def test_scan_ignores_non_app_runtime_folders(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('accounts', '.venv', 'data'):
                path = root / name
                path.mkdir()
                if name == 'accounts':
                    (path / '__init__.py').touch()
                (path / 'test_demo.py').write_text(
                    'class T: pass\nclass T: pass\n', encoding='utf-8')
            self.assertEqual(list(scan(root)), [(Path('accounts/test_demo.py'), 'T', (1, 2))])
