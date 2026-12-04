"""Check the package-version and linked-library gates without installing packages."""

import importlib.util
from pathlib import Path
from subprocess import CalledProcessError
from unittest import TestCase
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "infra/containers/check_maintenance_runtime_security.py"
spec = importlib.util.spec_from_file_location("check_runtime_security", SCRIPT)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
ROWS = (
    "libssl3t64:amd64\topenssl\t3.5.10-1~deb13u1\tinstalled\n"
    "openssl-provider-legacy\topenssl\t3.5.10-1~deb13u1\tinstalled\n"
    "passwd\tshadow\t1:4.17.4-2+deb13u1\tinstalled\n"
    "libzstd1:amd64\tlibzstd\t1.5.7+dfsg-1+deb13u1\tinstalled\n"
    "openssl\topenssl\t3.5.9-1~deb13u1\tconfig-files\n"
)


class RuntimeSecurityTests(TestCase):
    def check(self, records, loaded="OpenSSL 3.5.10 4 Dec 2026"):
        with patch.object(probe.subprocess, "check_output", return_value=records), \
                patch.object(probe.ssl, "OPENSSL_VERSION", loaded), \
                patch.object(probe.ssl, "OPENSSL_VERSION_INFO", (3, 5, 0, 10, 0)):
            probe.main()

    def test_checked_floor_uses_debian_version_comparison(self):
        self.check(ROWS)
        self.check(ROWS.replace("3.5.10-1~deb13u1", "3.5.11-1~deb13u1"))

    def test_rejects_old_legacy_provider_or_shadow(self):
        with self.assertRaises(CalledProcessError):
            self.check(ROWS.replace("openssl-provider-legacy\topenssl\t3.5.10", "openssl-provider-legacy\topenssl\t3.5.9"))
        with self.assertRaises(CalledProcessError):
            self.check(ROWS.replace("1:4.17.4-2+deb13u1", "1:4.17.4-2"))

    def test_rejects_missing_library_or_old_loaded_openssl(self):
        with self.assertRaisesRegex(SystemExit, "runtime packages"):
            self.check(ROWS[ROWS.index("\n") + 1:])
        for version in ("OpenSSL 3.5.9 30 Nov 2026", "LibreSSL 4.0.0", "OpenSSL 3.5.10-dev"):
            with self.subTest(version=version), self.assertRaisesRegex(SystemExit, "not loading"):
                self.check(ROWS, loaded=version)
