"""Find test definitions which Python silently shadows at import time.

Run ``python -m core.audit_test_discovery`` from a checkout. Keep this as an
explicit audit gate until all earlier audit PRs have landed; a duplicate
class or method makes a passing test run misleading, not merely untidy.
"""
import argparse
import ast
from collections import defaultdict
from pathlib import Path


_TEST_LIFECYCLE = {"setUp", "tearDown", "setUpClass", "tearDownClass",
                   "setUpTestData", "asyncSetUp", "asyncTearDown"}


def shadowed_definitions(source):
    """Return (qualified name, line numbers) for hidden test definitions."""
    tree = ast.parse(source)
    findings = []

    def visit_scope(body, prefix=""):
        definitions = defaultdict(list)
        for node in body:
            if isinstance(node, ast.ClassDef):
                definitions[node.name].append(node.lineno)
                visit_scope(node.body, prefix + node.name + ".")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test_") or node.name in _TEST_LIFECYCLE:
                    definitions[node.name].append(node.lineno)
        for name, lines in definitions.items():
            if len(lines) > 1:
                findings.append((prefix + name, tuple(lines)))

    visit_scope(tree.body)
    return sorted(findings)


def scan(root):
    """Scan app-local test modules, excluding virtualenv and runtime data."""
    for app in sorted(root.iterdir()):
        if not app.is_dir() or not (app / "__init__.py").is_file():
            continue
        for path in sorted(app.rglob("*.py")):
            if not (path.name == "tests.py" or path.name.startswith("test_")):
                continue
            if any(part.startswith(".") or part == "__pycache__"
                   for part in path.relative_to(root).parts):
                continue
            for name, lines in shadowed_definitions(path.read_text(encoding="utf-8")):
                yield path.relative_to(root), name, lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    findings = list(scan(args.root))
    if findings:
        for path, name, lines in findings:
            print(f"{path}: {name} defined at lines {', '.join(map(str, lines))}")
        print(f"{len(findings)} shadowed test definition(s)")
        return 1
    print("No shadowed test definitions found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
