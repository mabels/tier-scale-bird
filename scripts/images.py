#!/usr/bin/env python3
"""Resolve, stage, build, verify, and publish the tier-scale-bird images.

All HTTP traffic (upstream release discovery, downloads, checksums and GHCR
registry checks) goes through ``curl``. The rest of the workflow is Python so
that version selection, artifact validation and image verification stay
testable and consistent.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CLIENTS = ("tailscale", "netbird", "zerotier")

TARGETS = (
    {"platform": "linux/amd64", "target": "amd64", "arch": "x86"},
    {"platform": "linux/arm/v7", "target": "arm", "arch": "arm"},
    {"platform": "linux/arm64", "target": "arm64", "arch": "arm64"},
)

ELF_ARCH = {
    "amd64": (2, 62),
    "arm64": (2, 183),
    "arm": (1, 40),
}

TAILSCALE_ARCHES = {"amd64": "amd64", "arm64": "arm64", "arm": "arm"}
NETBIRD_ASSETS = {
    "amd64": "linux_amd64",
    "arm64": "linux_arm64",
    "arm": "linux_armv6",
}
NETBIRD_ARM_ASSETS = ("linux_armv7", "linux_armv6", "linux_arm")
ZEROTIER_DEB_ARCHES = {"amd64": "amd64", "arm64": "arm64", "arm": "armhf"}
ZEROTIER_SUITES = ("trixie", "bookworm", "bullseye")

CLIENT_COMMANDS = {
    "tailscale": ("tailscale", "tailscaled"),
    "netbird": ("netbird",),
    "zerotier": ("zerotier-one", "zerotier-cli"),
}
VERSION_COMMANDS = {
    "tailscale": (("tailscale", "version"), ("tailscaled", "--version")),
    "netbird": (("netbird", "version"),),
    "zerotier": (("zerotier-one", "-v"), ("zerotier-cli", "-v")),
}
REQUIRED_COMMANDS = ("sh", "seq", "sleep", "sysctl", "ip", "iptables", "ip6tables")

SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
TAG_DATE_RE = re.compile(r"^\d{8}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

CURL_FETCH = [
    "curl",
    "--fail",
    "--silent",
    "--show-error",
    "--location",
    "--retry",
    "4",
    "--retry-delay",
    "1",
    "--connect-timeout",
    "20",
    "--max-time",
    "120",
]
CURL_DOWNLOAD = [
    "curl",
    "--fail",
    "--silent",
    "--show-error",
    "--location",
    "--retry",
    "5",
    "--retry-delay",
    "2",
    "--retry-all-errors",
    "--connect-timeout",
    "20",
    "--max-time",
    "900",
]
MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


class PipelineError(RuntimeError):
    pass


def log(message: str) -> None:
    print(message, flush=True)


def env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def run_capture(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if proc.returncode != 0:
        raise PipelineError(
            f"command failed with exit code {proc.returncode}: {shlex.join(cmd)}\n"
            f"{proc.stdout.strip()}"
        )
    return proc.stdout


def run_streaming(cmd: list[str]) -> None:
    log(f"+ {shlex.join(cmd)}")
    proc = subprocess.run(cmd)
    if proc.returncode != 0:
        raise PipelineError(f"command failed with exit code {proc.returncode}: {shlex.join(cmd)}")


def curl_text(url: str, *, github_api: bool = False) -> str:
    cmd = [*CURL_FETCH]
    if github_api:
        token = env("GITHUB_TOKEN")
        if token:
            cmd += ["--header", f"Authorization: Bearer {token}"]
        cmd += [
            "--header",
            "Accept: application/vnd.github+json",
            "--header",
            "X-GitHub-Api-Version: 2022-11-28",
        ]
    cmd.append(url)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise PipelineError(
            f"curl failed for {url}: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return proc.stdout.decode("utf-8", "replace")


def curl_status(url: str) -> int:
    cmd = [
        "curl",
        "--silent",
        "--show-error",
        "--location",
        "--head",
        "--output",
        os.devnull,
        "--write-out",
        "%{http_code}",
        "--connect-timeout",
        "20",
        "--max-time",
        "60",
        url,
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise PipelineError(
            f"curl failed for {url}: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    text = proc.stdout.decode("utf-8", "replace").strip()
    return int(text) if text.isdigit() else 0


def curl_download(url: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    cmd = [*CURL_DOWNLOAD, "--output", str(destination), url]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise PipelineError(
            f"download failed for {url}: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_hex64(value: str, what: str) -> str:
    normalized = value.strip().lower()
    if not HEX64_RE.fullmatch(normalized):
        raise PipelineError(f"invalid SHA-256 for {what}: {value!r}")
    return normalized


def parse_checksums(text: str) -> dict[str, str]:
    checksums: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
        if match:
            checksums[Path(match.group(2)).name] = match.group(1).lower()
    return checksums


def download_verified(url: str, destination: Path, expected_sha256: str | None, label: str) -> None:
    log(f"downloading {label}")
    curl_download(url, destination)
    if expected_sha256 is not None:
        actual = sha256_file(destination)
        if actual != expected_sha256:
            destination.unlink(missing_ok=True)
            raise PipelineError(
                f"SHA-256 mismatch for {label}: expected {expected_sha256}, got {actual}"
            )
        log(f"  sha256 ok: {actual}")


def semver_key(version: str) -> tuple[int, int, int] | None:
    match = SEMVER_RE.fullmatch(version)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def strip_v(tag: str) -> str:
    return tag[1:] if tag[:1] in ("v", "V") else tag


# ---------------------------------------------------------------------------
# Upstream release discovery
# ---------------------------------------------------------------------------


def tailscale_url(version: str, arch: str) -> str:
    return f"https://pkgs.tailscale.com/stable/tailscale_{version}_{arch}.tgz"


def resolve_tailscale() -> str:
    html = curl_text("https://pkgs.tailscale.com/stable/")
    by_version: dict[str, set[str]] = {}
    for match in re.finditer(
        r"tailscale_(\d+\.\d+\.\d+)_([A-Za-z0-9]+)\.tgz", html
    ):
        version, arch = match.groups()
        if arch in ("amd64", "arm64", "arm"):
            by_version.setdefault(version, set()).add(arch)

    candidates = {
        version
        for version, arches in by_version.items()
        if {"amd64", "arm64", "arm"} <= arches
    }

    # A GitHub tag can appear before the static builds are published. Add it as
    # a candidate, but only accept it if every tarball actually exists.
    try:
        release = json.loads(
            curl_text(
                "https://api.github.com/repos/tailscale/tailscale/releases/latest",
                github_api=True,
            )
        )
        github_version = strip_v(str(release.get("tag_name", "")))
        if semver_key(github_version) is not None:
            candidates.add(github_version)
    except (PipelineError, ValueError) as exc:
        log(f"warning: could not read Tailscale GitHub latest release: {exc}")

    ordered = sorted(candidates, key=semver_key, reverse=True)
    for version in ordered:
        urls = [tailscale_url(version, TAILSCALE_ARCHES[t["target"]]) for t in TARGETS]
        if all(curl_status(url) == 200 for url in urls):
            if by_version and version not in by_version:
                log(f"tailscale: using {version} from GitHub tag (static tarballs exist)")
            return version
        log(f"tailscale: {version} is not fully downloadable yet, trying an older release")
    raise PipelineError("could not find a Tailscale release with all three static tarballs")


def netbird_names(version: str, names: set[str]) -> dict[str, str] | None:
    mapping: dict[str, str] = {}
    for target in ("amd64", "arm64"):
        asset = f"netbird_{version}_{NETBIRD_ASSETS[target]}.tar.gz"
        if asset not in names:
            return None
        mapping[target] = asset
    for suffix in NETBIRD_ARM_ASSETS:
        asset = f"netbird_{version}_{suffix}.tar.gz"
        if asset in names:
            mapping["arm"] = asset
            break
    else:
        return None
    checksums = f"netbird_{version}_checksums.txt"
    if checksums not in names:
        return None
    mapping["checksums"] = checksums
    return mapping


def resolve_netbird() -> str:
    releases = json.loads(
        curl_text(
            "https://api.github.com/repos/netbirdio/netbird/releases?per_page=30",
            github_api=True,
        )
    )
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        version = strip_v(str(release.get("tag_name", "")))
        if semver_key(version) is None:
            continue
        names = {asset["name"] for asset in release.get("assets", [])}
        if netbird_names(version, names):
            return version
    raise PipelineError("could not find a stable NetBird release with all Linux assets")


def netbird_base(version: str, tag: str) -> str:
    return f"https://github.com/netbirdio/netbird/releases/download/{tag}/"


def resolve_netbird_artifacts(version: str) -> tuple[dict[str, str], str]:
    for tag in (f"v{version}", version):
        base = netbird_base(version, tag)
        urls: dict[str, str] = {}
        for target in ("amd64", "arm64"):
            urls[target] = base + f"netbird_{version}_{NETBIRD_ASSETS[target]}.tar.gz"
        for suffix in NETBIRD_ARM_ASSETS:
            candidate = base + f"netbird_{version}_{suffix}.tar.gz"
            if curl_status(candidate) == 200:
                urls["arm"] = candidate
                break
        if len(urls) != 3 or not all(curl_status(url) == 200 for url in urls.values()):
            continue
        checksums = base + f"netbird_{version}_checksums.txt"
        if curl_status(checksums) == 200:
            return urls, checksums
    raise PipelineError(f"could not locate NetBird release assets for {version}")


def zerotier_deb_url(version: str, suite: str, target: str) -> str:
    arch = ZEROTIER_DEB_ARCHES[target]
    return (
        f"https://download.zerotier.com/RELEASES/{version}/dist/debian/"
        f"{suite}/zerotier-one_{version}_{arch}.deb"
    )


def resolve_zerotier_artifacts(version: str) -> tuple[str, dict[str, str]]:
    for suite in ZEROTIER_SUITES:
        urls = {
            target["target"]: zerotier_deb_url(version, suite, target["target"])
            for target in TARGETS
        }
        if all(curl_status(url) == 200 for url in urls.values()):
            return suite, urls
    raise PipelineError(
        f"could not find ZeroTier {version} Debian packages for all architectures"
    )


def resolve_zerotier() -> str:
    html = curl_text("https://download.zerotier.com/RELEASES/")
    versions = {
        match.group(1)
        for match in re.finditer(r'href="([0-9]+\.[0-9]+\.[0-9]+)/"', html)
    }
    if not versions:
        raise PipelineError("could not parse ZeroTier release index")
    for version in sorted(versions, key=semver_key, reverse=True):
        try:
            resolve_zerotier_artifacts(version)
            return version
        except PipelineError:
            log(f"zerotier: {version} has no complete Debian package set, trying older release")
    raise PipelineError("could not find a ZeroTier release with all Debian packages")


def resolve_latest(client: str) -> str:
    if client == "tailscale":
        return resolve_tailscale()
    if client == "netbird":
        return resolve_netbird()
    if client == "zerotier":
        return resolve_zerotier()
    raise PipelineError(f"unknown client: {client}")


# ---------------------------------------------------------------------------
# GHCR registry helpers
# ---------------------------------------------------------------------------


def ghcr_repo(image: str) -> str:
    prefix = "ghcr.io/"
    if not image.startswith(prefix):
        raise PipelineError(f"unsupported registry image: {image}")
    repo = image[len(prefix) :].strip("/")
    if repo.count("/") != 1:
        raise PipelineError(f"expected ghcr.io/<owner>/<image>, got {image}")
    return repo


def ghcr_token(
    repo: str,
    creds: tuple[str, str] | None,
    *,
    push_scope: bool,
) -> tuple[str | None, int, str]:
    actions = "pull,push" if push_scope else "pull"
    scope = urllib.parse.quote(f"repository:{repo}:{actions}", safe=":,")
    url = f"https://ghcr.io/token?service=ghcr.io&scope={scope}"
    cmd = [
        "curl",
        "--silent",
        "--show-error",
        "--location",
        "--connect-timeout",
        "20",
        "--max-time",
        "60",
        "--write-out",
        "\n%{http_code}",
    ]
    if creds is not None:
        username, password = creds
        cmd += ["--user", f"{username}:{password}"]
    cmd.append(url)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise PipelineError(
            f"GHCR token request failed for {repo}: "
            f"{proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    body, _, status_text = proc.stdout.rpartition(b"\n")
    status = int(status_text.strip()) if status_text.strip().isdigit() else 0
    text = body.decode("utf-8", "replace")
    if status != 200:
        return None, status, text
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise PipelineError(f"invalid GHCR token response for {repo}: {exc}") from exc
    token = payload.get("token") or payload.get("access_token")
    if not token:
        raise PipelineError(f"GHCR token response for {repo} did not contain a token")
    return str(token), status, text


def ghcr_manifest_status(
    image: str,
    tag: str,
    creds: tuple[str, str] | None,
) -> tuple[int, str]:
    repo = ghcr_repo(image)
    token, status, body = ghcr_token(repo, creds, push_scope=creds is not None)
    if token is None:
        return status, body

    url = f"https://ghcr.io/v2/{repo}/manifests/{urllib.parse.quote(tag, safe='')}"
    with tempfile.NamedTemporaryFile(prefix="ghcr-manifest-", delete=False) as handle:
        body_path = Path(handle.name)
    try:
        cmd = [
            "curl",
            "--silent",
            "--show-error",
            "--location",
            "--connect-timeout",
            "20",
            "--max-time",
            "60",
            "--header",
            f"Authorization: Bearer {token}",
            "--header",
            f"Accept: {MANIFEST_ACCEPT}",
            "--output",
            str(body_path),
            "--write-out",
            "%{http_code}",
            url,
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            raise PipelineError(
                f"GHCR manifest request failed for {image}:{tag}: "
                f"{proc.stderr.decode('utf-8', 'replace').strip()}"
            )
        status_text = proc.stdout.decode("utf-8", "replace").strip()
        status = int(status_text) if status_text.isdigit() else 0
        text = body_path.read_text("utf-8", "replace") if body_path.exists() else ""
        return status, text
    finally:
        body_path.unlink(missing_ok=True)


def require_ghcr_creds() -> tuple[str, str]:
    username = env("GHCR_USERNAME")
    password = env("GHCR_TOKEN")
    if not username or not password:
        raise PipelineError(
            "GHCR_USERNAME and GHCR_TOKEN are required to check immutable tags "
            "on ghcr.io"
        )
    return username, password


def ghcr_tag_exists(image: str, tag: str, creds: tuple[str, str]) -> bool:
    status, body = ghcr_manifest_status(image, tag, creds)
    if status == 200:
        return True
    if status == 404:
        return False
    raise PipelineError(
        f"could not determine whether {image}:{tag} exists "
        f"(GHCR HTTP {status}: {body[:300].strip()}); refusing to risk overwriting it"
    )


# ---------------------------------------------------------------------------
# Artifact preparation
# ---------------------------------------------------------------------------


def selected_targets(target_arg: str | None) -> list[dict[str, str]]:
    if not target_arg:
        return list(TARGETS)
    for config in TARGETS:
        if target_arg in (config["target"], config["arch"]):
            return [config]
    valid = ", ".join(config["target"] for config in TARGETS)
    raise PipelineError(f"unknown target {target_arg!r}; expected one of: {valid}")


def elf_arch(path: Path) -> tuple[int, int]:
    with path.open("rb") as handle:
        header = handle.read(20)
    if len(header) < 20 or header[:4] != b"\x7fELF":
        raise PipelineError(f"{path.name} is not an ELF binary")
    elf_class = header[4]
    machine = int.from_bytes(header[18:20], "little")
    return elf_class, machine


def check_elf(path: Path, target: str) -> None:
    expected = ELF_ARCH[target]
    actual = elf_arch(path)
    if actual != expected:
        raise PipelineError(
            f"{path} has ELF class/machine {actual}, expected {expected} for {target}"
        )


def write_executable(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o755)


def normalize_member(name: str) -> str:
    while name.startswith("./"):
        name = name[2:]
    return name


def extract_tailscale(archive: Path, root: Path, target: str) -> None:
    binaries: dict[str, bytes] = {}
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            name = Path(member.name).name
            if name not in ("tailscale", "tailscaled") or not member.isfile():
                continue
            if name in binaries:
                raise PipelineError(f"multiple {name} files in {archive.name}")
            extracted = tar.extractfile(member)
            if extracted is None:
                raise PipelineError(f"cannot read {member.name} from {archive.name}")
            binaries[name] = extracted.read()
    if set(binaries) != {"tailscale", "tailscaled"}:
        raise PipelineError(
            f"{archive.name} did not contain tailscale and tailscaled: {sorted(binaries)}"
        )
    destination = root / "usr" / "local" / "bin"
    for name, data in binaries.items():
        path = destination / name
        write_executable(path, data)
        check_elf(path, target)


def extract_netbird(archive: Path, root: Path, target: str) -> None:
    binaries: list[bytes] = []
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            if Path(member.name).name == "netbird" and member.isfile():
                extracted = tar.extractfile(member)
                if extracted is None:
                    raise PipelineError(f"cannot read {member.name} from {archive.name}")
                binaries.append(extracted.read())
    if len(binaries) != 1:
        raise PipelineError(f"{archive.name} should contain exactly one netbird binary")
    path = root / "usr" / "local" / "bin" / "netbird"
    write_executable(path, binaries[0])
    check_elf(path, target)


def read_ar_member(path: Path, prefix: str) -> bytes:
    data = path.read_bytes()
    magic = b"!<arch>\n"
    if not data.startswith(magic):
        raise PipelineError(f"{path.name} is not an ar archive")
    offset = len(magic)
    while offset + 60 <= len(data):
        header = data[offset : offset + 60]
        name = header[:16].decode("utf-8", "replace").strip().rstrip("/")
        size_text = header[48:58].decode("ascii", "replace").strip()
        try:
            size = int(size_text)
        except ValueError as exc:
            raise PipelineError(f"invalid ar member size in {path.name}: {size_text!r}") from exc
        body_start = offset + 60
        body = data[body_start : body_start + size]
        if name.startswith(prefix):
            return body
        offset = body_start + size + (size % 2)
    raise PipelineError(f"{path.name} has no ar member starting with {prefix!r}")


def extract_zerotier(
    package: Path,
    root: Path,
    target: str,
    version: str,
) -> None:
    control_tar = read_ar_member(package, "control.tar")
    control = ""
    with tarfile.open(fileobj=io.BytesIO(control_tar), mode="r:*") as tar:
        for member in tar.getmembers():
            if normalize_member(member.name) == "control" and member.isfile():
                handle = tar.extractfile(member)
                if handle is not None:
                    control = handle.read().decode("utf-8", "replace")
                break
    if not control:
        raise PipelineError(f"{package.name} has no control metadata")
    fields: dict[str, str] = {}
    for line in control.splitlines():
        if ":" in line and not line[:1].isspace():
            key, value = line.split(":", 1)
            fields[key.strip()] = value.strip()
    expected_deb_arch = ZEROTIER_DEB_ARCHES[target]
    if fields.get("Version") != version:
        raise PipelineError(
            f"{package.name} Version is {fields.get('Version')!r}, expected {version!r}"
        )
    if fields.get("Architecture") != expected_deb_arch:
        raise PipelineError(
            f"{package.name} Architecture is {fields.get('Architecture')!r}, "
            f"expected {expected_deb_arch!r}"
        )

    data_tar = read_ar_member(package, "data.tar")
    binary: bytes | None = None
    with tarfile.open(fileobj=io.BytesIO(data_tar), mode="r:*") as tar:
        for member in tar.getmembers():
            if normalize_member(member.name) == "usr/sbin/zerotier-one" and member.isfile():
                handle = tar.extractfile(member)
                if handle is None:
                    raise PipelineError(f"cannot read zerotier-one from {package.name}")
                binary = handle.read()
                break
    if binary is None:
        raise PipelineError(f"{package.name} does not contain usr/sbin/zerotier-one")

    destination = root / "usr" / "local" / "bin"
    executable = destination / "zerotier-one"
    write_executable(executable, binary)
    check_elf(executable, target)
    os.symlink("zerotier-one", destination / "zerotier-cli")


def prepare_tailscale(
    version: str, rootfs: Path, scratch: Path, targets: list[dict[str, str]]
) -> None:
    for config in targets:
        target = config["target"]
        url = tailscale_url(version, TAILSCALE_ARCHES[target])
        checksum_url = url + ".sha256"
        checksum_text = curl_text(checksum_url).strip().split()
        if not checksum_text:
            raise PipelineError(f"empty checksum file: {checksum_url}")
        expected = validate_hex64(checksum_text[0], url)
        archive = scratch / f"tailscale-{target}.tgz"
        download_verified(url, archive, expected, f"tailscale {version} ({target})")
        extract_tailscale(archive, rootfs / target, target)


def prepare_netbird(
    version: str, rootfs: Path, scratch: Path, targets: list[dict[str, str]]
) -> None:
    urls, checksums_url = resolve_netbird_artifacts(version)
    checksums = parse_checksums(curl_text(checksums_url))
    for config in targets:
        target = config["target"]
        url = urls[target]
        asset_name = url.rsplit("/", 1)[-1]
        expected = checksums.get(asset_name)
        if expected is None:
            raise PipelineError(f"{asset_name} is missing from {checksums_url}")
        archive = scratch / asset_name
        download_verified(
            url,
            archive,
            validate_hex64(expected, asset_name),
            f"netbird {version} ({target})",
        )
        extract_netbird(archive, rootfs / target, target)


def prepare_zerotier(
    version: str, rootfs: Path, scratch: Path, targets: list[dict[str, str]]
) -> None:
    suite, urls = resolve_zerotier_artifacts(version)
    log(f"zerotier: using Debian {suite} packages for {version}")
    for config in targets:
        target = config["target"]
        url = urls[target]
        package_name = url.rsplit("/", 1)[-1]
        package = scratch / package_name
        download_verified(
            url,
            package,
            None,
            f"zerotier {version} ({target})",
        )
        extract_zerotier(package, rootfs / target, target, version)


# ---------------------------------------------------------------------------
# Metadata, build, verification and publishing
# ---------------------------------------------------------------------------


def validate_version(version: str) -> str:
    value = strip_v(version.strip())
    if semver_key(value) is None:
        raise PipelineError(f"unsupported upstream version: {version!r}")
    return value


def validate_tag_date(value: str) -> str:
    if not TAG_DATE_RE.fullmatch(value):
        raise PipelineError(f"tag date must be YYYYMMDD, got {value!r}")
    datetime.strptime(value, "%Y%m%d")
    return value


def validate_build_date(value: str) -> str:
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PipelineError(f"build date must be ISO-8601, got {value!r}") from exc
    return value


def resolve_owner(owner: str | None) -> str:
    value = owner or env("OWNER") or env("GITHUB_REPOSITORY_OWNER")
    if not value:
        raise PipelineError("owner is required (--owner or OWNER/GITHUB_REPOSITORY_OWNER)")
    lowered = value.lower()
    if "/" in lowered or any(ch.isspace() for ch in lowered):
        raise PipelineError(f"invalid repository owner: {value!r}")
    return lowered


def default_source_url(owner: str) -> str:
    explicit = env("SOURCE_URL")
    if explicit:
        return explicit
    server = env("GITHUB_SERVER_URL")
    repository = env("GITHUB_REPOSITORY")
    if server and repository:
        return f"{server.rstrip('/')}/{repository}"
    return f"https://github.com/{owner}/{Path.cwd().name}"


def write_github_output(path: str | None, values: dict[str, str]) -> None:
    target = Path(path) if path else (Path(os.environ["GITHUB_OUTPUT"]) if env("GITHUB_OUTPUT") else None)
    if target is None:
        return
    with target.open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def resolve_client_arg(client: str | None) -> str:
    value = client or env("CLIENT")
    if value not in CLIENTS:
        raise PipelineError(f"client must be one of {', '.join(CLIENTS)}; got {value!r}")
    return value


def resolve_versions_for_plan(owner: str, tag_date: str, build_date: str, source_url: str, skip_registry_check: bool) -> list[dict[str, str]]:
    creds = None if skip_registry_check else require_ghcr_creds()
    entries: list[dict[str, str]] = []
    for client in CLIENTS:
        version = resolve_latest(client)
        tag = f"{version}-{tag_date}"
        image = f"ghcr.io/{owner}/{client}"
        log(f"{client}: latest upstream release is {version} -> {image}:{tag}")
        if creds is not None and ghcr_tag_exists(image, tag, creds):
            log(f"{client}: {image}:{tag} already exists; skipping (version tags are immutable)")
            continue
        entries.append(
            {
                "client": client,
                "version": version,
                "tag": tag,
                "tag_date": tag_date,
                "build_date": build_date,
                "source_url": source_url,
                "image": image,
            }
        )
    return entries


def cmd_plan(args: argparse.Namespace) -> int:
    owner = resolve_owner(args.owner)
    source_url = args.source_url or default_source_url(owner)
    now = now_utc()
    tag_date = validate_tag_date(args.tag_date or env("TAG_DATE") or now.strftime("%Y%m%d"))
    build_date = validate_build_date(args.build_date or env("BUILD_DATE") or iso_utc(now))
    client_entries = resolve_versions_for_plan(
        owner,
        tag_date,
        build_date,
        source_url,
        bool(args.skip_registry_check),
    )
    build_entries: list[dict[str, str]] = []
    publish_entries: list[dict[str, str]] = []
    for entry in client_entries:
        publish_entries.append(
            {key: entry[key] for key in ("client", "version", "tag", "image")}
        )
        for config in TARGETS:
            build_entries.append(
                {
                    **entry,
                    "id": f"{entry['client']}-{config['arch']}",
                    "arch": config["arch"],
                    "target": config["target"],
                    "platform": config["platform"],
                }
            )
    matrix = {"include": build_entries}
    publish_matrix = {"include": publish_entries}
    write_github_output(
        args.github_output,
        {
            "matrix": json.dumps(matrix, separators=(",", ":")),
            "publish_matrix": json.dumps(publish_matrix, separators=(",", ":")),
            "has_builds": "true" if build_entries else "false",
        },
    )
    if build_entries:
        log(f"build matrix ({len(build_entries)} jobs):")
        for entry in build_entries:
            log(f"  {entry['id']}: {entry['platform']} {entry['image']}:{entry['tag']}")
    else:
        log("nothing to build: every dated tag for today already exists")
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    client = resolve_client_arg(args.client)
    targets = selected_targets(args.target or env("TARGET"))
    version = validate_version(args.version or env("VERSION") or "")
    now = now_utc()
    tag_date = validate_tag_date(args.tag_date or env("TAG_DATE") or now.strftime("%Y%m%d"))
    build_date = validate_build_date(args.build_date or env("BUILD_DATE") or iso_utc(now))
    tag = f"{version}-{tag_date}"
    source_url = args.source_url or env("SOURCE_URL")
    image = args.image or env("IMAGE")
    if not source_url or not image:
        owner = resolve_owner(args.owner)
        source_url = source_url or default_source_url(owner)
        image = image or f"ghcr.io/{owner}/{client}"
    source_url = str(source_url)
    image = str(image).lower()
    context_root = Path(args.context_root).resolve()
    context = context_root / client
    if context.exists():
        shutil.rmtree(context)
    rootfs = context / "rootfs"
    rootfs.mkdir(parents=True)

    with tempfile.TemporaryDirectory(prefix=f"tier-scale-bird-{client}-") as temp_dir:
        scratch = Path(temp_dir)
        if client == "tailscale":
            prepare_tailscale(version, rootfs, scratch, targets)
        elif client == "netbird":
            prepare_netbird(version, rootfs, scratch, targets)
        elif client == "zerotier":
            prepare_zerotier(version, rootfs, scratch, targets)

    metadata = {
        "client": client,
        "version": version,
        "tag": tag,
        "tag_date": tag_date,
        "build_date": build_date,
        "source_url": source_url,
        "image": image,
        "platforms": [config["platform"] for config in targets],
        "targets": {config["target"]: config["platform"] for config in targets},
    }
    (context / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    log(f"{client}: staged {version} for {', '.join(metadata['platforms'])} in {context}")
    return 0


def load_metadata(client: str | None, context_root_arg: str) -> tuple[dict, Path]:
    resolved_client = resolve_client_arg(client)
    context = Path(context_root_arg).resolve() / resolved_client
    path = context / "metadata.json"
    if not path.is_file():
        raise PipelineError(f"missing {path}; run the prepare step first")
    metadata = json.loads(path.read_text(encoding="utf-8"))
    if metadata.get("client") != resolved_client:
        raise PipelineError(f"{path} belongs to {metadata.get('client')!r}, not {resolved_client!r}")
    return metadata, context


def dockerfile_for(client: str) -> Path:
    path = REPO_ROOT / "docker" / client / "Dockerfile"
    if not path.is_file():
        raise PipelineError(f"missing Dockerfile: {path}")
    return path


def build_args(metadata: dict) -> list[str]:
    return [
        "--build-arg",
        f"VERSION={metadata['version']}",
        "--build-arg",
        f"BUILD_DATE={metadata['build_date']}",
        "--build-arg",
        f"SOURCE_URL={metadata['source_url']}",
    ]


def run_in_image(image: str, platform: str, command: list[str]) -> str:
    return run_capture(["docker", "run", "--rm", "--platform", platform, image, *command])


def parse_version_output(output: str) -> str:
    match = re.search(r"(?m)^\s*v?(\d+\.\d+\.\d+)(?=\s|$)", output)
    if not match:
        raise PipelineError(f"could not parse a version from output: {output!r}")
    return match.group(1)


def verify_image(image: str, platform: str, metadata: dict) -> None:
    client = metadata["client"]
    expected = metadata["version"]

    entrypoint = run_capture(
        ["docker", "image", "inspect", "--format", "{{json .Config.Entrypoint}}", image]
    ).strip()
    if entrypoint not in ("null", "", "[]"):
        raise PipelineError(f"{image}: ENTRYPOINT must be unset, got {entrypoint!r}")

    commands = [*REQUIRED_COMMANDS, *CLIENT_COMMANDS[client]]
    checks = [
        "set -eu",
        "test -x /bin/sh",
        *(f"command -v {shlex.quote(name)} >/dev/null 2>&1" for name in commands),
        "test -s /etc/ssl/certs/ca-certificates.crt",
        "seq 1 3 >/dev/null",
        "sleep 0",
        "sysctl -n kernel.ostype >/dev/null",
        "ip -V >/dev/null",
        "echo TOOLS_OK",
    ]
    shell_script = "; ".join(checks)
    output = run_in_image(image, platform, ["/bin/sh", "-c", shell_script])
    if "TOOLS_OK" not in output:
        raise PipelineError(f"{image} ({platform}): tool check did not complete: {output!r}")

    for command in VERSION_COMMANDS[client]:
        output = run_in_image(image, platform, list(command))
        actual = parse_version_output(output)
        if actual != expected:
            raise PipelineError(
                f"{image} ({platform}): {' '.join(command)} reported {actual!r}, "
                f"expected {expected!r}\n{output.strip()}"
            )
        log(f"  {platform}: {' '.join(command)} -> {actual}")


def cmd_build_local(args: argparse.Namespace) -> int:
    metadata, context = load_metadata(args.client, args.context_root)
    client = metadata["client"]
    dockerfile = dockerfile_for(client)
    for target, platform in metadata["targets"].items():
        tag = f"local/{client}:verify-{target}"
        log(f"{client}: building {platform} locally for verification")
        run_streaming(
            [
                "docker",
                "buildx",
                "build",
                "--platform",
                platform,
                "--load",
                "--file",
                str(dockerfile),
                "--tag",
                tag,
                *build_args(metadata),
                str(context),
            ]
        )
        log(f"{client}: verifying {tag} on {platform}")
        verify_image(tag, platform, metadata)
        log(f"{client}: verified {platform}")
    return 0


def cmd_push_digest(args: argparse.Namespace) -> int:
    metadata, context = load_metadata(args.client, args.context_root)
    client = metadata["client"]
    staged = list(metadata["targets"].items())
    if len(staged) != 1:
        raise PipelineError(
            "push-digest expects exactly one prepared platform; "
            "prepare the context with TARGET/--target first"
        )
    target, platform = staged[0]
    arch = next(
        (config["arch"] for config in TARGETS if config["target"] == target),
        target,
    )
    image = metadata["image"]
    dockerfile = dockerfile_for(client)
    digest_output = Path(
        args.digest_output
        or env("DIGEST_OUTPUT")
        or f"digests/{client}-{arch}.digest"
    )
    digest_output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=f"tier-scale-bird-buildx-{client}-") as temp_dir:
        metadata_file = Path(temp_dir) / "buildx.json"
        log(f"{client}: pushing verified {platform} image by digest (no tag yet)")
        run_streaming(
            [
                "docker",
                "buildx",
                "build",
                "--platform",
                platform,
                "--output",
                f"type=image,name={image},push-by-digest=true,name-canonical=true,push=true",
                "--metadata-file",
                str(metadata_file),
                "--provenance=false",
                "--sbom=false",
                "--file",
                str(dockerfile),
                *build_args(metadata),
                str(context),
            ]
        )
        payload = json.loads(metadata_file.read_text(encoding="utf-8"))

    digest = str(payload.get("containerimage.digest", "")).strip()
    if not DIGEST_RE.fullmatch(digest):
        raise PipelineError(
            f"buildx did not report a valid containerimage.digest: {payload!r}"
        )
    digest_output.write_text(digest + "\n", encoding="utf-8")
    log(f"{client}: {platform} pushed by digest {digest} -> {digest_output}")
    return 0


def platform_tuple(platform: str) -> tuple[str, str, str]:
    parts = platform.split("/")
    return (
        parts[0] if len(parts) > 0 else "",
        parts[1] if len(parts) > 1 else "",
        parts[2] if len(parts) > 2 else "",
    )


def collect_digests(digest_dir: Path, client: str) -> dict[str, str]:
    expected = [config["arch"] for config in TARGETS]
    prefix = f"{client}-"
    found: dict[str, str] = {}
    if not digest_dir.is_dir():
        raise PipelineError(f"digest directory does not exist: {digest_dir}")
    for path in sorted(digest_dir.rglob("*.digest")):
        stem = path.stem
        if not stem.startswith(prefix):
            continue
        arch = stem[len(prefix) :]
        if arch not in expected:
            raise PipelineError(f"unexpected platform digest artifact: {path.name}")
        if arch in found:
            raise PipelineError(f"duplicate digest artifact for {client}-{arch}")
        digest = path.read_text(encoding="utf-8").strip()
        if not DIGEST_RE.fullmatch(digest):
            raise PipelineError(f"{path} does not contain a valid sha256 digest: {digest!r}")
        found[arch] = digest
    missing = [arch for arch in expected if arch not in found]
    if missing:
        raise PipelineError(
            f"missing platform digests for {client}: {', '.join(missing)} "
            f"(found: {', '.join(sorted(found)) or 'none'})"
        )
    return found


def cmd_publish(args: argparse.Namespace) -> int:
    client = resolve_client_arg(args.client)
    image = (args.image or env("IMAGE") or "").lower()
    tag = args.tag or env("TAG")
    if not image or not tag:
        raise PipelineError("IMAGE and TAG (or --image/--tag) are required to publish")
    creds = require_ghcr_creds()
    digest_dir = Path(args.digest_dir or env("DIGEST_DIR") or "digests")
    digests = collect_digests(digest_dir, client)

    if ghcr_tag_exists(image, tag, creds):
        log(f"{image}:{tag} already exists; skipping publish to keep the version tag immutable")
        return 0

    sources = [f"{image}@{digests[config['arch']]}" for config in TARGETS]
    log(f"{client}: assembling {image}:{tag} and {image}:latest from verified platform digests")
    run_streaming(
        [
            "docker",
            "buildx",
            "imagetools",
            "create",
            "--tag",
            f"{image}:{tag}",
            "--tag",
            f"{image}:latest",
            *sources,
        ]
    )

    expected_platforms = {platform_tuple(config["platform"]) for config in TARGETS}
    for attempt in range(1, 6):
        status, body = ghcr_manifest_status(image, tag, creds)
        if status == 200:
            try:
                index = json.loads(body)
            except ValueError as exc:
                raise PipelineError(f"{image}:{tag} returned an invalid manifest index: {exc}") from exc
            actual_platforms = {
                platform_tuple(
                    "/".join(
                        part
                        for part in (
                            str((manifest.get("platform") or {}).get("os", "")),
                            str((manifest.get("platform") or {}).get("architecture", "")),
                            str((manifest.get("platform") or {}).get("variant", "")),
                        )
                        if part
                    )
                )
                for manifest in index.get("manifests", [])
            }
            if actual_platforms != expected_platforms:
                raise PipelineError(
                    f"{image}:{tag} index has platforms {sorted(actual_platforms)}, "
                    f"expected {sorted(expected_platforms)}"
                )
            latest_status, _ = ghcr_manifest_status(image, "latest", creds)
            if latest_status == 200:
                log(
                    f"published {image}:{tag} and {image}:latest with platforms: "
                    f"{', '.join(config['platform'] for config in TARGETS)}"
                )
                return 0
            log(f"{client}: latest tag not visible yet (attempt {attempt}/5), retrying")
        elif status == 404:
            log(f"{client}: tag not visible yet (attempt {attempt}/5), retrying")
        else:
            raise PipelineError(
                f"unexpected GHCR response for {image}:{tag}: HTTP {status}: {body[:300]}"
            )
        time.sleep(2)
    raise PipelineError(f"publish finished but {image}:{tag} is not visible in GHCR")


def cmd_check_public(args: argparse.Namespace) -> int:
    owner = resolve_owner(args.owner)
    clients = args.client or list(CLIENTS)
    for client in clients:
        if client not in CLIENTS:
            raise PipelineError(f"unknown client: {client}")
    tags = args.tag or ["latest"]
    failures: list[str] = []
    for client in clients:
        image = f"ghcr.io/{owner}/{client}"
        for tag in tags:
            status, body = ghcr_manifest_status(image, tag, creds=None)
            if status == 200:
                log(f"public pull OK: {image}:{tag}")
                continue
            detail = body.strip().replace("\n", " ")[:200]
            failures.append(f"{image}:{tag} (HTTP {status}: {detail})")

    if failures:
        lines = [
            "these images are not publicly pullable without authentication:",
            *(f"  - {item}" for item in failures),
            "",
            "GHCR does not expose a workflow API for flipping package visibility.",
            "Open each package once in GitHub and set visibility to Public:",
            f"  personal account: https://github.com/users/{owner}/packages/container/<image>/settings",
            f"  organization:     https://github.com/orgs/{owner}/packages/container/<image>/settings",
            "Then re-run this workflow so the anonymous pull check passes.",
        ]
        raise PipelineError("\n".join(lines))

    log(f"all {len(clients)} packages are publicly pullable for tags: {', '.join(tags)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan = subparsers.add_parser("plan", help="resolve upstream versions and build the build matrix")
    plan.add_argument("--owner", help="GHCR/repository owner (default: OWNER or GITHUB_REPOSITORY_OWNER)")
    plan.add_argument("--source-url", help="value for org.opencontainers.image.source")
    plan.add_argument("--tag-date", help="UTC date for version tags, YYYYMMDD (default: today)")
    plan.add_argument("--build-date", help="RFC3339 timestamp for image labels (default: now)")
    plan.add_argument(
        "--github-output",
        help="append matrix, publish_matrix and has_builds outputs to this file",
    )
    plan.add_argument(
        "--skip-registry-check",
        action="store_true",
        help="do not query GHCR for existing immutable tags (local development only)",
    )
    plan.set_defaults(func=cmd_plan)

    prepare = subparsers.add_parser("prepare", help="download and stage client artifacts for the selected platform(s)")
    prepare.add_argument("--client", help="tailscale, netbird or zerotier (default: CLIENT)")
    prepare.add_argument("--target", help="amd64, arm or arm64 (default: TARGET; all if unset)")
    prepare.add_argument("--version", help="upstream version (default: VERSION)")
    prepare.add_argument("--tag-date", help="UTC date for version tags, YYYYMMDD (default: TAG_DATE or today)")
    prepare.add_argument("--build-date", help="RFC3339 timestamp for image labels (default: BUILD_DATE or now)")
    prepare.add_argument("--source-url", help="value for org.opencontainers.image.source")
    prepare.add_argument("--owner", help="owner used when IMAGE is not provided")
    prepare.add_argument("--image", help="target image name without tag (default: IMAGE)")
    prepare.add_argument("--context-root", default="build", help="directory for generated build contexts")
    prepare.set_defaults(func=cmd_prepare)

    build_local = subparsers.add_parser("build-local", help="build and verify every platform locally")
    build_local.add_argument("--client", help="tailscale, netbird or zerotier (default: CLIENT)")
    build_local.add_argument("--context-root", default="build", help="directory with prepared contexts")
    build_local.set_defaults(func=cmd_build_local)

    push_digest = subparsers.add_parser(
        "push-digest", help="push a single verified platform image to GHCR by digest"
    )
    push_digest.add_argument("--client", help="tailscale, netbird or zerotier (default: CLIENT)")
    push_digest.add_argument("--context-root", default="build", help="directory with prepared contexts")
    push_digest.add_argument(
        "--digest-output",
        help="file that receives the pushed sha256 digest (default: DIGEST_OUTPUT or digests/<client>-<arch>.digest)",
    )
    push_digest.set_defaults(func=cmd_push_digest)

    publish = subparsers.add_parser(
        "publish", help="assemble verified platform digests into the immutable version tag and latest"
    )
    publish.add_argument("--client", help="tailscale, netbird or zerotier (default: CLIENT)")
    publish.add_argument("--image", help="target image name without tag (default: IMAGE)")
    publish.add_argument("--tag", help="immutable version-date tag to publish (default: TAG)")
    publish.add_argument(
        "--digest-dir",
        help="directory containing <client>-<arch>.digest files (default: DIGEST_DIR or digests)",
    )
    publish.set_defaults(func=cmd_publish)

    check_public = subparsers.add_parser("check-public", help="verify anonymous pulls of published images")
    check_public.add_argument("--owner", help="GHCR/repository owner")
    check_public.add_argument(
        "--client",
        action="append",
        choices=CLIENTS,
        help="client to check (repeatable; default: all three)",
    )
    check_public.add_argument("--tag", action="append", help="tag to check (repeatable; default: latest)")
    check_public.set_defaults(func=cmd_check_public)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PipelineError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
