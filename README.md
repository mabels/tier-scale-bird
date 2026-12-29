# tier-scale-bird

Weekly, multi-architecture container images for the latest Tailscale, NetBird and
ZeroTier clients, published to GitHub Container Registry as three separate
images.

| Image | Client binaries on `PATH` | Upstream artifact |
| --- | --- | --- |
| `ghcr.io/<owner>/tailscale` | `tailscale`, `tailscaled` | Static tarball from `pkgs.tailscale.com` |
| `ghcr.io/<owner>/netbird` | `netbird` | Linux tarball from the NetBird GitHub release |
| `ghcr.io/<owner>/zerotier` | `zerotier-one`, `zerotier-cli` | Debian `.deb` from `download.zerotier.com` |

`<owner>` is the repository owner, lowercased.

## Image contents

- Platforms: `linux/amd64`, `linux/arm64`, `linux/arm/v7`.
- Base: `debian:trixie-slim`.
- Every image contains `/bin/sh`, `seq`, `sleep`, `sysctl`, `ip` (iproute2),
  `iptables`, `ip6tables`, and the `ca-certificates` bundle.
- No `ENTRYPOINT`: the caller supplies the command. The ZeroTier image also
  sets a default `CMD ["zerotier-one", "/var/lib/zerotier-one"]` so it can run
  on its own, while any command passed to `docker run` (for example
  `sleep infinity`) overrides that CMD.

```sh
docker run --rm --cap-add NET_ADMIN --device /dev/net/tun \
  ghcr.io/<owner>/tailscale:latest sleep infinity

docker run --rm ghcr.io/<owner>/netbird:latest netbird version
docker run --rm ghcr.io/<owner>/zerotier:latest zerotier-cli -v
docker run --rm ghcr.io/<owner>/zerotier:latest sleep infinity
```

## Tags and schedule

- Tag format: `<client-version>` and `latest`, for example `1.106.6`,
  `0.86.1` and `1.16.2`.
- Runs every Monday at 04:23 UTC (`.github/workflows/publish.yml`) and can be
  started manually with **Actions → Publish client images → Run workflow**.
- The `plan` pre-job resolves all three versions, checks tag availability and
  emits a 9-job build matrix. Each combination has its own job:
  `tailscale-x86`, `tailscale-arm`, `tailscale-arm64`, `netbird-x86`,
  `netbird-arm`, `netbird-arm64`, `zerotier-x86`, `zerotier-arm`,
  `zerotier-arm64` (with `x86` = `linux/amd64`, `arm` = `linux/arm/v7`). The
  version/tag values are handed down from `plan` to every matrix job.
- Each matrix job stages only its own platform, builds and verifies it, and
  pushes the platform image by digest (no tag). Once all nine jobs succeed, a
  per-client `publish` job assembles the three verified digests into the
  multi-platform `<version>` index and `latest`.
- Version tags are immutable. Before building, the workflow checks GHCR and
  skips any client whose `<version>` tag already exists. A weekly or manual run
  with no new upstream version publishes nothing and leaves existing tags
  untouched; `latest` only moves after a new version tag has been built,
  verified and pushed.

## How a release is resolved and verified

`scripts/images.py` uses `curl` for every network operation and drives the
whole pipeline:

1. **`plan`** resolves the newest stable, actually downloadable release:
   - Tailscale: versions listed by `pkgs.tailscale.com/stable/` plus the latest
     GitHub release tag, accepting only a version whose `amd64`, `arm64` and
     `arm` static tarballs all exist. (A GitHub tag published before its static
     tarballs is skipped.)
   - NetBird: newest non-prerelease GitHub release containing all Linux assets.
     The `armv6` asset is used for `linux/arm/v7` because that is what upstream
     publishes for 32-bit ARM.
   - ZeroTier: newest version directory in `download.zerotier.com/RELEASES/`
     that has `amd64`, `arm64` and `armhf` Debian packages.
2. **`prepare`** downloads the selected platform's artifact with `curl`,
   verifies the Tailscale SHA-256 file and NetBird checksums, checks ZeroTier
   package metadata (`Version`/`Architecture`), checks ELF architecture, and
   stages the binaries. In CI each of the nine matrix jobs stages one target;
   locally it defaults to all three.
3. **`build-local`** builds each staged platform with Buildx (QEMU for the
   emulated architectures) and loads it locally. Before anything is pushed, it
   runs in every built image:
   - the version command of every client binary (`tailscale version`,
     `tailscaled --version`, `netbird version`, `zerotier-one -v`,
     `zerotier-cli -v`) and compares it with the expected release;
   - checks for all required commands (`/bin/sh`, `seq`, `sleep`, `sysctl`,
     `ip`, `iptables`, `ip6tables`) and the CA bundle, and smoke-checks `seq`,
     `sleep`, `sysctl` and `ip` (iptables is only checked for presence because
     netfilter kernel support is not available in every build sandbox);
   - an image-inspection check that `ENTRYPOINT` is unset (and, for ZeroTier,
     that the default CMD is `zerotier-one /var/lib/zerotier-one`).
   Any mismatch fails the job before the push step runs.
4. **`push-digest`** builds the already-verified platform image from cache and
   pushes it to GHCR by digest only (`push-by-digest=true`), then writes the
   digest file that is uploaded as a workflow artifact.
5. **`publish`** runs once per client after all nine platform jobs succeed. It
   rechecks that the version tag does not exist, then `docker buildx imagetools
   create` assembles the three platform digests under both `<version>` and
   `latest`, and verifies the resulting index has exactly `linux/amd64`,
   `linux/arm64` and `linux/arm/v7`.
6. **`check-public`** fetches each `latest` manifest anonymously from `ghcr.io`
   to prove the images can be pulled without credentials.

## Make the packages public (one-time)

New GHCR packages may be private by default for personal accounts, and GitHub
does not expose a workflow/API endpoint to change package visibility. If the
final `Verify images are publicly pullable` job fails, open each package's
settings and set visibility to **Public**:

- Personal account: `https://github.com/users/<owner>/packages/container/<image>/settings`
- Organization: `https://github.com/orgs/<owner>/packages/container/<image>/settings`

where `<image>` is `tailscale`, `netbird` or `zerotier`. Then run the workflow
again manually. The `Verify images are publicly pullable` job fails with those
instructions until anonymous pulls work for all three `latest` images.

## Local usage

```sh
python3 scripts/images.py --help
python3 scripts/images.py plan --owner <owner> \
  --source-url https://github.com/<owner>/<repo> --skip-registry-check
python3 scripts/images.py prepare --client tailscale --target amd64 \
  --version 1.106.6 \
  --source-url https://github.com/<owner>/<repo> --image ghcr.io/<owner>/tailscale
python3 scripts/images.py build-local --client tailscale
GHCR_USERNAME=<user> GHCR_TOKEN=<token> CLIENT=tailscale \
  DIGEST_OUTPUT=digests/tailscale-x86.digest \
  python3 scripts/images.py push-digest
python3 scripts/images.py check-public --owner <owner>
```

`prepare` and `build-local` require Docker with Buildx (and QEMU/binfmt for
cross-platform builds); `push-digest`, `publish`, and registry tag checks also
require `GHCR_USERNAME` and `GHCR_TOKEN`.

## Repository layout

```text
.github/workflows/publish.yml   weekly + manual workflow
docker/<client>/Dockerfile      one image definition per client
scripts/images.py               resolve, prepare, build, verify, push-digest, publish, check-public
```
