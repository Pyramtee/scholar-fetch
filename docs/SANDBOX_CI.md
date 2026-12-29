# Sandbox integration CI

`.github/workflows/sandbox-integration.yml` runs the real Linux sandbox on a
self-hosted runner. It is intentionally manual or scheduled only: pull requests
from forks must never execute on a machine with campus credentials or privileged
network configuration.

## Runner requirements

Use a dedicated, ephemeral Linux x64 VM with:

- GitHub Runner labels `self-hosted`, `linux`, and `x64`;
- unprivileged user namespaces enabled;
- Bubblewrap, nftables, slirp4netns, libseccomp, Python 3.12, Git, curl,
  OpenSSL, and dpkg;
- a normal ScholarTool-enabled campus network that can access anonymous public
  Hugging Face and Google Cloud Storage resources;
- no stored campus passwords, HF tokens, Google credentials, or proxy secrets.

The workflow creates an isolated site configuration and uses the `manual`
campus provider with `--no-login`. A runner that is already authenticated at the
network layer is sufficient; do not copy credentials into the runner.

## Trigger the workflow

After registering a runner:

```bash
gh workflow run sandbox-integration.yml
gh run watch
```

The workflow checks:

1. `doctor --service core|hf|gcs`;
2. a pinned Hugging Face public dry-run;
3. a generation-pinned Google Cloud Storage public dry-run;
4. browser-sandbox echo, UID, and network-namespace isolation.

It runs weekly through the configured schedule as well.

## Manual real-transfer smoke

CI dry-runs do not replace a real transfer. On a trusted workstation or runner,
complete this checklist without putting credentials in logs:

- HF Git file: download, verify the Git blob SHA-1, rerun, and confirm reuse;
- HF LFS file: download a large object, verify SHA-256, interrupt once, resume,
  and confirm only remaining bytes transfer;
- multi-connection Range download: interrupt a large HF LFS or GCS object,
  confirm the control file persists, and verify resumed ranges plus final
  integrity;
- GCS single object: pin a generation, download, verify CRC32C, rerun, and
  confirm reuse;
- GCS recursive prefix: compare the preview and downloaded generations, then
  resume an interrupted object;
- `plan`/`apply`: confirm the saved HF commit or GCS generations are used;
- `batch --validate`: confirm offline validation performs no network requests;
- `batch --apply`: confirm serial dependency order and stop-on-first-failure;
- terminal progress: confirm percent, bytes, speed, ETA, final flush, `--quiet`,
  and `--verbose`;
- campus detection: confirm same-host redirects, sanitized cross-host targets,
  and `auth_required` behavior without disabling TLS verification.

Never paste portal pages, cookies, signed URLs, tokens, or passwords into CI
logs or issue reports.
