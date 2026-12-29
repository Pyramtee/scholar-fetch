# Quickstart

This guide downloads anonymous public data from Hugging Face or Google Cloud Storage through the ScholarTool sandbox. For the full source and domain policy, see [Supported sources](SUPPORTED_SOURCES.md).

## 1. Install from source

`scholar-fetch` is not published on PyPI. Install it from a Git checkout:

```bash
git clone https://github.com/Pyramtee/scholar-fetch.git
cd scholar-fetch
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[hf,auth]'
scholar-fetch --version
```

System packages and the pipx alternative are documented in [Installation](INSTALL_EN.md).

## 2. Initialize and check

```bash
scholar-fetch config init
scholar-fetch config show
scholar-fetch doctor
scholar-fetch doctor --service hf
scholar-fetch doctor --service gcs
scholar-fetch runtime doctor
```

The default campus provider is `manual`. The configuration contains no school account, password, or cluster relay.

## 3. Authenticate only if required

Check the channel:

```bash
scholar-fetch status --json
```

If the result is `login_required`, authenticate in your normal browser:

```bash
scholar-fetch campus use manual
scholar-fetch auth login --portal-url https://your-campus.example.edu.cn
```

Replace the example URL with your campus portal. Passwords, CAPTCHA, MFA, and QR-code steps stay in the browser. See [Campus authentication](CAMPUS_EN.md) for automatic providers and credential storage.

## 4. Download from Hugging Face

Preview a dataset selection without writing the destination:

```bash
scholar-fetch hf download ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --dry-run --json
```

Download one file at a fixed commit and verify an external SHA-256:

```bash
scholar-fetch hf download ylecun/mnist mnist/test-00000-of-00001.parquet \
  --repo-type dataset \
  --revision 77f3279092a1c1579b2250db8eafed0ad422088c \
  --sha256 d49fcf556ce25b002b302e318ce4a11098bbfe5d4499c3f35d7c72297c52374b \
  --local-dir ./data
```

Download multiple model files:

```bash
scholar-fetch hf download Qwen/Qwen2.5-0.5B-Instruct \
  config.json tokenizer_config.json --local-dir ./qwen --json
```

Use `--repo-type model|dataset|space` as appropriate. Omitting files and filters selects the whole repository. The managed HF runtime is created and validated automatically; see [HF runtime](RUNTIME.md).

## 5. Download from Google Cloud Storage

Download a single public object:

```bash
scholar-fetch gcs download \
  gs://gcp-public-data--gnomad/intervals/exomes_high_coverage.auto.interval_list \
  --local-dir ./data
```

Preview a prefix before downloading it:

```bash
scholar-fetch gcs download gs://gcp-public-data--gnomad/intervals/ \
  --recursive --include 'exomes_high_coverage.*' --dry-run --json
```

Remove `--dry-run` after reviewing the file list. Directory downloads require `--recursive`. Use `--generation` to pin a single object's version; CRC32C is checked automatically. Unsigned `https://storage.googleapis.com/bucket/object` URLs are also accepted. See [GCS downloads](GCS.md).

## 6. Verify and retry

Each successful download writes a local manifest. Verify it offline:

```bash
scholar-fetch verify ./data/.scholar-fetch/*/manifest.json
```

If a download is interrupted, rerun the same command with the same source, filters, and destination. Staged data is reused where possible. Add `--atomic` when a failed publication should roll back files created by that job:

```bash
scholar-fetch hf download ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --local-dir ./data --atomic
```

Do not delete a publication journal to bypass recovery.

## 7. Use the workflow helpers

Run a guided installation/configuration check without installing packages,
logging in, or downloading data:

```bash
scholar-fetch quickstart
scholar-fetch setup --dry-run --json
scholar-fetch doctor --all --json
```

`setup --dry-run` only prints system-package commands. After installing any
missing system packages, `setup --apply` can create a missing user configuration
and ensure the managed HF runtime. It never runs `sudo` or logs in.
`doctor --all` also runs the sandbox and channel checks for every adapter; a
`login_required` result exits with status 3 and is not an installation failure.

Generate completion for your shell:

```bash
scholar-fetch completion bash
scholar-fetch completion zsh
scholar-fetch completion fish
```

Inspect metadata without writing an output directory:

```bash
scholar-fetch hf info ylecun/mnist --repo-type dataset --json
scholar-fetch gcs ls gs://cloud-samples-data/storage/static-hosting/ --recursive --json
scholar-fetch gcs stat gs://cloud-samples-data/storage/static-hosting/index.html --json
```

Save an approved preview and execute its pinned versions later:

```bash
scholar-fetch hf plan ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --local-dir ./data/mnist \
  --output ./mnist-plan.json
scholar-fetch apply ./mnist-plan.json
```

Validate offline, preview, or execute a serial batch file:

```bash
scholar-fetch batch ./jobs.json --validate --json
scholar-fetch batch ./jobs.json --dry-run --json
scholar-fetch batch ./jobs.json --apply --json
```

`--validate` checks dependencies, adapter arguments, and destination paths
without creating a channel, accessing the network, reading credentials, or
creating output directories.

Inspect and clean local state; cleanup is a dry-run unless `--apply` is present:

```bash
scholar-fetch cache info --json
scholar-fetch cache prune --older-than-days 30 --json
scholar-fetch jobs list --root ./data --json
scholar-fetch jobs clean --root ./data --json
```

See [Download plans and batches](PLANS.md) and [Cache and job state](STATE.md).
Terminal downloads show progress, transfer speed, and ETA. Use `--quiet` to
suppress progress or `--verbose` for additional diagnostics; `--json` always
keeps stdout machine-readable.

## Troubleshooting

- `login_required`: complete campus authentication, then retry.
- Missing Bubblewrap, nftables, slirp4netns, seccomp, or user namespaces: review [Installation](INSTALL_EN.md) and run `scholar-fetch doctor`.
- HF runtime errors: run `scholar-fetch runtime doctor`; use `runtime repair` only for a damaged managed runtime.
- Unsupported URL or source: check [Supported sources](SUPPORTED_SOURCES.md). Arbitrary HTTPS, S3, Azure, and ModelScope URLs are not currently supported.
- Channel or TLS errors: run `scholar-fetch --debug doctor --service hf|gcs --json` and read [Debugging](DEBUG.md).

Downloaded repository files are not executed. Only anonymous public HF/GCS resources are in scope; private repositories, signed URLs, Google accounts, and Requester Pays buckets are not supported.
