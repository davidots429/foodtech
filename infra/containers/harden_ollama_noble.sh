#!/bin/sh
# Update the installed binaries from the flagged Ubuntu sources before copying the model.
set -eu

. /etc/os-release
test "$ID" = ubuntu
test "$VERSION_CODENAME" = noble
test "$(dpkg --print-architecture)" = amd64

temp="$(mktemp -d)"
trap 'rm -rf "$temp"' EXIT
source_list="$temp/ubuntu.sources"
cat >"$source_list" <<'SOURCES'
Types: deb
URIs: https://snapshot.ubuntu.com/ubuntu/20261129T120000Z/
Suites: noble noble-security noble-updates
Components: main
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
SOURCES

snapshot_apt() {
    apt-get -o "Dir::Etc::sourcelist=$source_list" -o "Dir::Etc::sourceparts=-" \
        -o Acquire::Retries=0 -o Acquire::https::Verify-Peer=true -o Acquire::https::Verify-Host=true "$@"
}

# Pin only installed binary packages, including source aliases such as perl-base.
dpkg-query -W -f='${binary:Package}\t${source:Package}\t${db:Status-Status}\n' >"$temp/installed"
set --
while read -r package_source fixed_version; do
    binaries="$(awk -F '\t' -v source="$package_source" '$2 == source && $3 == "installed" {print $1}' "$temp/installed")"
    test -n "$binaries"
    for binary in $binaries; do
        set -- "$@" "$binary=$fixed_version"
    done
done <<'VERSIONS'
apt 2.8.4ubuntu0.1
elfutils 0.190-1.1ubuntu0.2
expat 2.6.1-2ubuntu0.7
glibc 2.39-0ubuntu8.12
pcre2 10.42-4ubuntu2.2
perl 5.38.2-3.2ubuntu0.7
VERSIONS

export DEBIAN_FRONTEND=noninteractive
snapshot_apt -o APT::Update::Error-Mode=any update
snapshot_apt install -y --only-upgrade --no-install-recommends --no-remove "$@"
for package_spec in "$@"; do
    binary="${package_spec%%=*}"
    expected="${package_spec#*=}"
    actual="$(dpkg-query -W -f='${Version}' "$binary")"
    test "$actual" = "$expected"
    printf '%s %s\n' "$binary" "$actual"
done
rm -rf /var/lib/apt/lists/*
