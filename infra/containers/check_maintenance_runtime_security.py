"""Fail a worker image check when an installed Debian security update is missing."""

import re
import ssl
import subprocess


FLOORS = {
    "libzstd": "1.5.7+dfsg-1+deb13u1",
    "openssl": "3.5.10-1~deb13u1",
    "shadow": "1:4.17.4-2+deb13u1",
}


def main():
    records = subprocess.check_output(
        ["dpkg-query", "-W", "-f=${binary:Package}\t${source:Package}\t${Version}\t${db:Status-Status}\n"],
        text=True,
    )
    checked = set()
    for row in records.splitlines():
        name, source, version, status = row.split("\t")
        binary = name.partition(":")[0]
        floor = FLOORS.get("libzstd" if binary == "libzstd1" else source)
        if status == "installed" and floor is not None:
            subprocess.run(["dpkg", "--compare-versions", version, "ge", floor], check=True)
            checked.add(binary)
    if not {"libzstd1", "libssl3t64"} <= checked:
        raise SystemExit("Expected Debian 13 crypto and compression runtime packages are missing")
    # CPython 3.12's tuple follows the old packed layout. With OpenSSL 3,
    # a 3.5.10 library may report (3, 5, 0, 10, 0), not (3, 5, 10, ...).
    loaded = re.match(r"OpenSSL ([0-9]+)\.([0-9]+)\.([0-9]+)(?: |$)", ssl.OPENSSL_VERSION)
    if loaded is None or tuple(map(int, loaded.groups())) < (3, 5, 10):
        raise SystemExit(f"Python is not loading the patched OpenSSL runtime: {ssl.OPENSSL_VERSION}")
    print("Debian maintenance runtime security floors verified")


if __name__ == "__main__":
    main()
