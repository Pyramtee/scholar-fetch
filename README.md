# scholar-fetch

[简体中文](README.zh-CN.md)

`scholar-fetch` is a sandboxed downloader for public research data. It activates **ScholarTool** inside a temporary, default-deny network namespace, then downloads and verifies public Hugging Face and Google Cloud Storage data.

**ScholarTool is required.** Campus authentication is decoupled from individual schools: the default `manual` provider works with any campus portal, while a small number of schools can opt into an automatic login provider.

See [Supported sources](docs/SUPPORTED_SOURCES.md) for the current ScholarTool v2.0.0 domain boundary.

## Features

- ScholarTool networking with Bubblewrap, seccomp, and network-namespace isolation.
- No changes to host proxy settings, `hosts`, certificate stores, or global SSH configuration.
- Hugging Face models, datasets, and Spaces; multiple files, directories, filters, commit pinning, and Git/LFS integrity checks.
- Google Cloud Storage objects and recursive prefixes; generation pinning, Range resume, and CRC32C verification.
- Aria2-style multi-connection Range downloads for HF LFS objects and GCS objects.
- `--dry-run`, `--json`, and `--debug` diagnostics.
- Local SHA-256 manifests and offline `verify`.
- Reproducible, lockfile-pinned Hugging Face runtime managed by `scholar-fetch runtime`.
- Manual campus authentication by default, with optional automatic providers.
- Atomic publication with a recovery journal through `--atomic`.
- Guided `quickstart`, dependency `setup`, `doctor --all`, and shell completion.
- Live transfer progress and speed on terminals, with `--quiet`/`--verbose`.
- Metadata queries through `hf info`, `gcs ls`, and `gcs stat`.
- Reproducible `plan`/`apply` workflows and dependency-aware serial batches.
- Cache accounting, safe pruning, job listing, and completed-job cleanup.
- Credential-free campus portal detection and explicit credential-backend checks.
- Campus-provider and download-adapter plugins through Python entry points.

## Installation

This project is installed from GitHub source and is **not published on PyPI**. Do not use `pip install scholar-fetch` or expect a PyPI release.

The sandbox requires Linux, Bubblewrap, user namespaces, nftables, slirp4netns, seccomp, and Python 3.10 or newer. Ubuntu 22.04/24.04 and Debian 12/13 are the priority platforms.

### Install with pip from a Git checkout

```bash
sudo apt install bubblewrap nftables slirp4netns libseccomp2 \
  ca-certificates curl openssl dpkg git python3-venv python3-pip

git clone https://github.com/Pyramtee/scholar-fetch.git
cd scholar-fetch
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[hf,auth]'
scholar-fetch --version
```

The core CLI has no third-party runtime dependencies. The `hf` extra installs `huggingface_hub` into the active environment for development or explicit use; normal HF downloads still use the managed runtime described below. The `auth` extra adds Python keyring support for automatic campus providers.

### Install with pipx from the same source

```bash
git clone https://github.com/Pyramtee/scholar-fetch.git
cd scholar-fetch
pipx install --editable './.[hf,auth]'
scholar-fetch --version
```

If `scholar-fetch` is not on `PATH`, run `pipx ensurepath` and open a new shell.

Full platform, dependency, and configuration details are in [Installation](docs/INSTALL_EN.md).

### Initialize configuration

```bash
scholar-fetch config init
scholar-fetch config show
scholar-fetch doctor
scholar-fetch doctor --service hf
scholar-fetch doctor --service gcs
scholar-fetch runtime doctor
```

The default configuration contains no school identity, account, password, or cluster-specific relay. User configuration is stored at `$XDG_CONFIG_HOME/scholar-fetch/site.json`, normally `~/.config/scholar-fetch/site.json`.

For a guided, read-only check and shell completion:

```bash
scholar-fetch quickstart
scholar-fetch setup --dry-run --json
scholar-fetch doctor --all --json
mkdir -p ~/.local/share/bash-completion/completions
scholar-fetch completion bash > ~/.local/share/bash-completion/completions/scholar-fetch
```

`quickstart` never installs packages, logs in, or downloads data. It reports the
next command for each incomplete step. `setup --dry-run` prints dependency
commands for you to review. `setup --apply` refuses to run `sudo`; after required
system packages are present, it can create a missing user configuration and
ensure the managed HF runtime.

## Reproducible HF runtime

HF downloads use an isolated Python runtime pinned by a SHA-256 lockfile instead of relying on the host conda or virtual environment:

```bash
scholar-fetch runtime doctor
scholar-fetch runtime ensure
scholar-fetch runtime repair
```

The managed runtime is cached under `<cache_dir>/runtimes/hf/<lock-sha256>/venv`. If `hf_prefix` is set explicitly, the same lockfile is used to validate that environment. See [HF runtime](docs/RUNTIME.md) for the selection and repair rules.

## Campus authentication

### Manual authentication: available for every campus by default

```bash
scholar-fetch campus list
scholar-fetch campus use manual
scholar-fetch auth login --portal-url https://your-campus.example.edu.cn
```

The tool opens or prints the campus portal. Complete authentication in a normal browser; `scholar-fetch` then polls the download channel and continues when it becomes available. CAPTCHA, MFA, QR-code, and other interactive steps remain in the browser, and campus passwords never enter `scholar-fetch`.

If the channel is already ready, no login is needed:

```bash
scholar-fetch status --json
```

### Automatic authentication: optional providers

```bash
python -m pip install -e '.[auth]'
scholar-fetch campus use fudan
scholar-fetch auth setup
scholar-fetch auth login --provider fudan
scholar-fetch auth logout
```

Automatic providers must be explicitly selected. The `auto` credential backend prefers Python keyring and then `secret-tool`; it never silently falls back to a plaintext file. Do not pass credentials on the command line or through environment variables.

Downloads do not invoke a login provider unless `--allow-login` is supplied; `--no-login` is the default. See [Campus authentication](docs/CAMPUS_EN.md) and [Credential management](docs/CREDENTIALS.md).

## Hugging Face quickstart

```bash
# Preview files and required space
scholar-fetch hf download ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --dry-run

# Pin a commit and verify an external SHA-256
scholar-fetch hf download ylecun/mnist mnist/test-00000-of-00001.parquet \
  --repo-type dataset \
  --revision 77f3279092a1c1579b2250db8eafed0ad422088c \
  --sha256 d49fcf556ce25b002b302e318ce4a11098bbfe5d4499c3f35d7c72297c52374b \
  --local-dir ./data

# Download multiple files
scholar-fetch hf download Qwen/Qwen2.5-0.5B-Instruct \
  config.json tokenizer_config.json --local-dir ./qwen --json
```

Omitting files and filters downloads the whole repository. Repository files are never executed. By default, output goes to a directory named after the repository under the current directory, preserving paths inside the repository.

## Google Cloud Storage quickstart

```bash
# Single object
scholar-fetch gcs download \
  gs://gcp-public-data--gnomad/intervals/exomes_high_coverage.auto.interval_list \
  --local-dir ./data

# Preview matching objects under a prefix
scholar-fetch gcs download gs://gcp-public-data--gnomad/intervals/ \
  --recursive --include 'exomes_high_coverage.*' --dry-run --json
```

Both `gs://bucket/object` and unsigned `https://storage.googleapis.com/bucket/object` URLs are accepted. GCS requests use the Google JSON API at `www.googleapis.com`, support `--generation` for a single object, and automatically verify CRC32C. Directory downloads require explicit `--recursive`. See [GCS downloads](docs/GCS.md).

## Multi-connection downloads

HF LFS objects and GCS objects support aria2-style per-file Range downloads:

```bash
scholar-fetch hf download org/repo weights.safetensors \
  --connections 16 --min-split-size 8388608 --range-retries 3 \
  --local-dir ./data
```

`--connections auto|1..16` defaults to `auto`; `--min-split-size` defaults to
8 MiB, and `--range-retries` defaults to 3 (`0..10`). Ordinary HF Git blobs,
small files, and `--connections 1` use a single stream. If a server ignores
Range requests, the downloader falls back to one connection. Interrupted
transfers retain Range control files and parts under the task staging directory's
`.cache/ranges/` for resume; `--dry-run --json` previews Range plans without
creating them.
Assembly still requires the final HF LFS SHA-256, GCS CRC32C/generation, or
external `--sha256` check before publication.

The same options work with `hf plan`/`gcs plan`, `apply`, and batch job `args`.
The measured benchmark peaked at **16 connections (~29.1–30.4 MB/s)**; 32 was
slower and is outside the supported CLI range. See
[Multi-connection downloads](docs/MULTI_CONNECTION.md) for options, resume rules,
plan/batch examples, and the full benchmark.

## Verification, retries, and atomic publication

```bash
scholar-fetch verify ./data/.scholar-fetch/*/manifest.json
```

- Identical files are reused; a same-name file with different content is preserved and reported as a conflict.
- Re-running the same command after interruption resumes staged data where possible.
- Pinned commits or generations with a complete manifest are re-verified locally before reuse.
- `--dry-run` does not write the destination, but still reads repository metadata.
- `--atomic` enables a publication journal and rolls back only files created by the current job if publication fails. Do not delete a journal to bypass recovery.
- Downloaded content is not executed.

## Metadata, plans, batches, and local state

```bash
# Inspect metadata without writing output
scholar-fetch hf info ylecun/mnist --repo-type dataset --json
scholar-fetch gcs ls gs://cloud-samples-data/storage/static-hosting/ --recursive --json
scholar-fetch gcs stat gs://cloud-samples-data/storage/static-hosting/index.html --json

# Save an approved preview, then execute the pinned plan
scholar-fetch hf plan ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --local-dir ./data/mnist \
  --output ./mnist-plan.json
scholar-fetch apply ./mnist-plan.json

# Validate offline, preview, or run a dependency-aware batch file
scholar-fetch batch ./jobs.json --validate --json
scholar-fetch batch ./jobs.json --dry-run --json
scholar-fetch batch ./jobs.json --apply --json

# Inspect and conservively clean reconstructible local state
scholar-fetch cache info --json
scholar-fetch cache prune --older-than-days 30 --json
scholar-fetch jobs list --root ./data --json
scholar-fetch jobs clean --root ./data --json
```

Cleanup commands are dry-runs unless `--apply` is supplied. They never select
manifests or published data files. See [Download plans and batches](docs/PLANS.md)
and [Cache and job state](docs/STATE.md) for the file formats and safety rules.

## Security boundaries

- Only anonymous public HF and GCS data are supported; private repositories and authenticated Google access are out of scope.
- Private HF tokens, Google accounts, proxies, and SSH agents are not inherited by the download sandbox.
- Manual authentication does not handle campus passwords.
- Automatic providers use an isolated browser sandbox with a separate user/network namespace and allow only the school's authentication IP. They must not log credentials, page content, or signed URLs.
- ScholarTool profiles, source code, plugins, and local configuration share a trust boundary. Treat downloaded files and same-channel metadata according to their intended use.
- The sandbox does not protect against a compromised host kernel, administrator, or same-user attacker.

The full model is documented in [Threat model](docs/THREAT_MODEL.md) and [Security policy](SECURITY.md).

## Development and testing

```bash
python -m pip install -e '.[dev,hf,auth]'
python -m pytest
ruff check src tests
mypy src/scholar_fetch
```

Offline unit tests must not access the network. Sandbox integration tests require explicit opt-in and must never use real campus credentials in CI. See [Testing strategy](docs/TESTING.md), [Contributing](CONTRIBUTING.md), and [Sandbox integration CI](docs/SANDBOX_CI.md) for fault-injection coverage, runner requirements, and the manual real-transfer checklist.

## Provider and adapter plugins

Built-in providers and adapters can be extended through Python entry points:

```toml
[project.entry-points.'scholar_fetch.providers']
my_school = 'my_package.provider:MyProvider'

[project.entry-points.'scholar_fetch.adapters']
my_source = 'my_package.adapter:MyAdapterSpec'
```

Plugins run with the privileges of the `scholar-fetch` process, so install only trusted plugins. An adapter plugin cannot bypass the ScholarTool domain boundary. See [Provider plugins](docs/PROVIDER_PLUGINS.md), [Adapter plugins](docs/ADAPTER_PLUGINS.md), and [Supported sources](docs/SUPPORTED_SOURCES.md).

## Documentation

- [Installation](docs/INSTALL_EN.md)
- [Quickstart](docs/QUICKSTART_EN.md)
- [Campus authentication](docs/CAMPUS_EN.md)
- [Supported sources](docs/SUPPORTED_SOURCES.md)
- [Multi-connection downloads](docs/MULTI_CONNECTION.md)
- [Download plans and batches](docs/PLANS.md)
- [Cache and job state](docs/STATE.md)
- [Releasing and artifact verification](docs/RELEASING.md)
- [Sandbox integration CI](docs/SANDBOX_CI.md)
- [Testing strategy](docs/TESTING.md)
- [HF runtime](docs/RUNTIME.md)
- [Credential management](docs/CREDENTIALS.md)
- [Adding a campus provider](docs/PROVIDERS.md)
- [Provider plugins](docs/PROVIDER_PLUGINS.md)
- [Adapter plugins](docs/ADAPTER_PLUGINS.md)
- [Program design](DESIGN.md)
- [Threat model](docs/THREAT_MODEL.md)
- [JSON output contract](docs/JSON.md)
- [Debugging](docs/DEBUG.md)
- [Upgrade and rollback](docs/UPGRADE.md)
- [Security policy](SECURITY.md)
- [Contributing](CONTRIBUTING.md)

## License

MIT; see [LICENSE](LICENSE).

This project is independent of ScholarTool and the universities it supports and does not represent their official position. Follow your campus network and authentication policies before enabling an automatic provider.
