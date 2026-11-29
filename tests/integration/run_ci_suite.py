"""Run one partition of the default integration unittest discovery."""

import argparse
from pathlib import Path
import sys
import unittest


SUITES = ("opcua", "mqtt", "other")


def cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        else:
            yield test


def suite_name(test):
    module = type(test).__module__.rsplit(".", 1)[-1]
    for name in ("opcua", "mqtt"):
        if module.startswith(f"test_{name}"):
            return name
    return "other"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=SUITES)
    args = parser.parse_args()

    loader = unittest.TestLoader()
    discovered = loader.discover(str(Path(__file__).parent))
    if loader.errors:
        print(*loader.errors, sep="\n", file=sys.stderr)
        return 1

    selected = unittest.TestSuite(test for test in cases(discovered) if suite_name(test) == args.suite)
    if selected.countTestCases() == 0:
        parser.error(f"no integration tests found for {args.suite}")
    return 0 if unittest.TextTestRunner(verbosity=2).run(selected).wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
