# Installation and supported platforms

`scholar-fetch` runs its download sandbox on Linux and **requires ScholarTool**. It does not replace ScholarTool or provide a direct, unsandboxed network path.

This project is distributed from GitHub source and is **not published on PyPI**. Install it from a Git checkout with pip or pipx.

## Supported platforms

Priority targets are:

- Ubuntu 22.04 / 24.04;
- Debian 12 / 13;
- x86_64 and arm64;
- Python 3.10–3.12.

ScholarTool itself supports more systems, but the Bubblewrap/seccomp sandbox used by `scholar-fetch` must be validated on each platform. `scholar-fetch doctor` reports whether the current host meets the requirements.

## System dependencies

Debian/Ubuntu example:

```bash
sudo apt install bubblewrap nftables slirp4netns libseccomp2 \
  ca-certificates curl openssl dpkg git util-linux \
  python3-venv python3-pip
```

The host must allow unprivileged user namespaces. If `doctor` reports `no netns`, check the kernel and distribution user-namespace settings before attempting a download.

## Install from source with pip

```bash
git clone https://github.com/Pyramtee/scholar-fetch.git
cd scholar-fetch
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[hf,auth]'
scholar-fetch --version
```

Using a virtual environment avoids modifying the system Python installation. Do not run `scholar-fetch` with elevated privileges.

### Optional extras

| Extra | Purpose |
| --- | --- |
| none | Core CLI, configuration, manifests, and GCS support |
| `hf` | Install `huggingface_hub` in the active environment for development or explicit use |
| `auth` | Install Python keyring support for automatic campus providers |
| `dev` | pytest, Ruff, mypy, coverage, and build tools |

Normal Hugging Face downloads use the managed, lockfile-pinned runtime even when the `hf` extra is installed in the host environment. See [HF runtime](RUNTIME.md).

## Install from source with pipx

If you prefer an isolated application environment:

```bash
git clone https://github.com/Pyramtee/scholar-fetch.git
cd scholar-fetch
pipx install --editable './.[hf,auth]'
scholar-fetch --version
```

If the command is not found, run `pipx ensurepath` and open a new shell. The editable install points at this checkout. After updating the checkout, reinstall the application if pipx reports that it needs to refresh package metadata.

Do not substitute a PyPI package name: this project currently has no PyPI release.

## Initialize and inspect configuration

```bash
scholar-fetch config init
scholar-fetch config show
scholar-fetch config validate
scholar-fetch doctor
```

Configuration is searched in this order:

1. `--site /path/to/site.json`;
2. `SCHOLAR_FETCH_SITE`;
3. `$XDG_CONFIG_HOME/scholar-fetch/site.json`;
4. `~/.config/scholar-fetch/site.json`;
5. built-in defaults.

The default configuration:

- uses no cluster relay host;
- selects the `manual` campus provider;
- contains no school IP address, account, or password;
- stores caches under `$XDG_CACHE_HOME/scholar-fetch`, normally `~/.cache/scholar-fetch`.

Keep `site.json` private and do not commit it to Git.

## Verify the installation

```bash
scholar-fetch --version
scholar-fetch doctor
scholar-fetch doctor --service hf
scholar-fetch doctor --service gcs
scholar-fetch runtime doctor
scholar-fetch status --json
```

The HF checks create or validate the managed runtime on demand. The GCS adapter prefers the system `/usr/bin/python3` to avoid conda Python and system OpenSSL ABI mismatches.

A `status` result of `login_required` is not an installation failure. It means the current campus exit requires authentication; follow [Campus authentication](CAMPUS_EN.md).

## Updating a source installation

For a pip editable install:

```bash
cd scholar-fetch
git pull
. .venv/bin/activate
python -m pip install -e '.[hf,auth]'
```

For pipx, update the checkout and reinstall the local application with the same pipx command. Review [Upgrade and rollback](UPGRADE.md) before changing ScholarTool profiles.

## Next steps

- Follow the [Quickstart](QUICKSTART_EN.md).
- Read [Supported sources](SUPPORTED_SOURCES.md) before adding another data source.
- Use [Debugging](DEBUG.md) if a dependency, sandbox, or channel check fails.
