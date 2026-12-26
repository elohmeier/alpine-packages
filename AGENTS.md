# alpine-packages repository

## Layout

```
<package>.yaml      # melange build definition
<package>/          # supporting files (init scripts, config, udev rules)
pipelines/          # reusable melange pipelines
  test/             # test pipelines (e.g., podman-container.yaml)
.mise/tasks/        # mise task scripts
```

## mise Configuration

melange comes from Homebrew (`brew install melange`); no source checkout is needed.

melange does **not** read its flags from `MELANGE_*` environment variables, so the local defaults (signing key, local repo, pipeline dir, QEMU runner) live in the `build` and `test` mise tasks:

```bash
mise run build <package>.yaml   # melange build with the local key, repo and pipelines
mise run test <package>.yaml    # melange test in the QEMU runner
```

Extra melange arguments are passed through, e.g. `mise run build <package>.yaml --out-dir /tmp`.

`.mise/env.sh` exports the only architecture knob plus the paths melange's QEMU runner does read from the environment:

- `MELANGE_ARCH` - target architecture, `aarch64` unless pre-exported (`MELANGE_ARCH=x86_64 mise run test …`)
- `QEMU_KERNEL_IMAGE` / `QEMU_KERNEL_MODULES` - kernel for QEMU tests, from `mise run fetch-kernel`
- `QEMU_BASE_INITRAMFS` - guest initramfs, from `mise run build-initramfs`

### mise Tasks

```bash
mise run build <package>.yaml    # Build a package
mise run test <package>.yaml     # Test a package in QEMU
mise run fetch-kernel [arch]     # Download Alpine linux-virt kernel for QEMU testing
mise run build-initramfs [arch]  # Build the QEMU base initramfs from this repo's microvm-init
mise run resign-packages [arch]  # Resign all packages and regenerate APKINDEX
```

`build-initramfs` exists because melange otherwise pulls its `microvm-init` from `https://apk.cgr.dev/chainguard`, which we cannot authenticate against; the VM then panics with `No working init found`.

## Building

```bash
mise run build <package>.yaml
```

## Local Development

Generate a local signing key (one-time):

```bash
melange keygen local-melange.rsa
```

Build a package with local dependencies (e.g., matter-server depends on zap-cli):

```bash
# Build the dependency first; it lands in ./packages and is picked up from there
mise run build zap-cli.yaml
mise run build matter-server.yaml
```

Prepare the QEMU test environment (one-time per architecture):

```bash
mise run fetch-kernel
mise run build-initramfs
```

Build and test workflow:

```bash
mise run build <package>.yaml
mise run test <package>.yaml
```

Inspect package contents:

```bash
# List files in package
tar -tzf packages/aarch64/<package>-<version>.apk

# Extract and check specific file
tar -xzf packages/aarch64/<package>-<version>.apk -O <path/to/file>
```

## Caching

Melange uses `./melange-cache/` as the default cache directory. Configure package-level caching via environment variables in the yaml:

```yaml
environment:
  environment:
    npm_config_cache: /var/cache/melange/npm
    PIP_CACHE_DIR: /var/cache/melange/pip
    CCACHE_DIR: /var/cache/melange/ccache
```

The `/var/cache/melange/` path inside the container maps to `./melange-cache/` on the host.

## CI/CD

GitHub Actions builds packages on push to main using `chainguard-dev/actions/melange-build-pkg`. Packages are published to GitHub Pages at `https://elohmeier.github.io/alpine-packages/<arch>/`.

Required secret: `ABUILD_PRIVKEY` (RSA signing key)

### Published drift

A package is built only when its files changed in the push **and** its `version-rEPOCH` differs from the published APKINDEX. A single failing build job fails `build-gate`, which skips `publish` — so the packages that _did_ build in that run are discarded, and since their files do not change again, CI never retries them. The repository then looks green while the published index silently lags the yaml files, and `apk upgrade` on homehub installs stale packages. That is how `chip-sdk`, `matter-server`, `openccu-container` and `presence-simulation` stayed unpublished from 2026-08-19 to 2026-09-06.

Whenever a build job fails, check the published versions afterwards:

```bash
curl -sL https://elohmeier.github.io/alpine-packages/aarch64/APKINDEX.tar.gz |
  tar -xzO APKINDEX | awk '/^P:/{p=substr($0,3)} /^V:/{print p"-"substr($0,3)}'
```

To rebuild everything that drifted, dispatch the workflow manually:

```bash
gh workflow run build.yaml --ref main
```

A `workflow_dispatch` has no `BASE_REF`, so the matrix generator skips change detection and selects every package whose version differs from the published one. Use the `rebuild_all` input only when a full rebuild is really wanted — it also risks one unrelated failure blocking `publish` again.

## Adding a New Package

1. **Create package files**:
   ```
   <package>.yaml           # melange build definition (must include target-architecture)
   <package>/               # supporting files (optional)
     <package>.initd        # OpenRC init script
     <package>.confd        # OpenRC config
     99-<package>.rules     # udev rules
   ```

2. **Required fields in `<package>.yaml`**:
   ```yaml
   package:
     name: <package>
     version: "1.0.0"
     epoch: 0
     target-architecture: # Required - specify all target architectures
       - x86_64
       - aarch64
   ```

3. **Update `README.md`** - add package to the appropriate category table.

4. **Add `post-upgrade` scriptlet** for packages with OpenRC services — ensures the service restarts automatically on `apk upgrade`:
   ```yaml
   scriptlets:
     post-upgrade: |
       #!/bin/sh
       if rc-service <package> status >/dev/null 2>&1; then
         rc-service <package> restart
       fi
   ```

That's it. The workflow automatically:

- Discovers new packages by scanning `*.yaml` files
- Detects dependencies from `package.dependencies.runtime` and `environment.contents.packages`
- Computes build order using topological sort
- Builds only when files change AND version differs from published (see [Published drift](#published-drift) for what happens when a build fails)

### Testing locally

```bash
# Preview the build matrix
REBUILD_ALL=true uv run generate-matrix

# Test change detection
BASE_REF=HEAD~1 uv run generate-matrix
```

## Package Templates

Detailed templates and checklists for **Home Assistant custom component packages** and **Podman container (squashfs) packages** live in [`docs/package-templates.md`](docs/package-templates.md).

## Relevant sources

- $HOME/repos/github.com/chainguard-dev/actions
- $HOME/repos/github.com/wolfi-dev/os
