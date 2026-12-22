"""Runs the tests in parallel, one process per test class: .venv\\Scripts\\python run_tests.py"""
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor

suites = unittest.defaultTestLoader.loadTestsFromName("tests.test_app")
names = sorted({f"{type(t).__module__}.{type(t).__name__}" for s in suites for t in s})


def run(name):
    r = subprocess.run([sys.executable, "-m", "unittest", name], capture_output=True, text=True)
    return name, r.returncode, r.stderr


with ThreadPoolExecutor(4) as pool:
    results = list(pool.map(run, names))
for name, code, text in results:
    print(("ok    " if not code else "FAILED") + f" {name}  {[l for l in text.splitlines() if l.startswith('Ran')]}")
    if code:
        print(text)
sys.exit(any(code for _, code, _ in results))
