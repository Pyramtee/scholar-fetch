# Supported sources and domain policy

`scholar-fetch` supports only sources whose required network endpoints are covered by the **ScholarTool v2.0.0** profile used by the project. ScholarTool is mandatory, and its domain boundary is enforced inside the sandbox. A URL being publicly reachable does not make that source supported.

The source of truth for the current profile is [`src/scholar_fetch/profiles/v2.json`](../src/scholar_fetch/profiles/v2.json). Use `scholar-fetch tool inspect --json` to inspect the selected ScholarTool mapping at runtime.

## Current support

| Source | Status | Notes |
| --- | --- | --- |
| Hugging Face public repositories | Supported | Models, datasets, and Spaces through `scholar-fetch hf download` |
| Google Cloud Storage public objects | Supported | Single objects and explicitly recursive prefixes through `scholar-fetch gcs download` |
| ModelScope domestic site | Not needed for the current release; not supported by the built-in CLI | Its domains are not in the current ScholarTool v2.0.0 profile |
| Amazon S3 or S3-compatible storage | Not supported | Service endpoints are not in the current ScholarTool domain list |
| Microsoft Azure Blob Storage | Not supported | Service endpoints are not in the current ScholarTool domain list |
| Arbitrary HTTPS URLs | Not supported | There is no generic URL downloader and no domain allowlist bypass |
| Private or authenticated repositories | Not supported | Only anonymous public HF/GCS data is in scope |

## ScholarTool v2.0.0 endpoint inventory

The v2.0.0 profile's `domains` array contains these Hugging Face hosts:

```text
huggingface.co
cas-bridge.xethub.hf.co
us.aws.cdn.hf.co
us.gcp.cdn.hf.co
cdn-lfs.huggingface.co
cdn-lfs.hf.co
cdn-lfs-us-1.hf.co
cdn-lfs-eu-1.hf.co
```

The same profile declares `www.googleapis.com` as `gcs_endpoint`. GCS downloads use that JSON API endpoint. The CLI also accepts unsigned `https://storage.googleapis.com/bucket/object` URLs as input syntax and normalizes requests to the configured GCS API endpoint.

These entries define the current supported network boundary. They do not imply support for every service hosted on a similarly named domain.

## Hugging Face

Supported inputs are public repository identifiers such as `org/repo`, with `--repo-type model`, `dataset`, or `space`. The adapter supports:

- whole repositories, selected files, and directories;
- `--include` and `--exclude` filters;
- branch, tag, or commit selection through `--revision`;
- fixed-commit downloads with Git/LFS integrity checks;
- external SHA-256 verification for a single file.

Private repositories, HF tokens, gated content requiring credentials, and repository file execution are not supported. Repository files are treated as data, not executable code.

## Google Cloud Storage

Supported inputs are:

- `gs://bucket/object`;
- unsigned `https://storage.googleapis.com/bucket/object`;
- a prefix ending in `/` with explicit `--recursive`.

GCS access is anonymous. The tool does not use `gcloud`, Google accounts, service accounts, billing projects, signed URLs, Requester Pays, restricted data, or Google Drive share links. HTTP 401/403 responses usually mean the object or prefix is not anonymously readable. See [GCS downloads](GCS.md).

## ModelScope

The ModelScope domestic site is not required for the current release and has no built-in adapter. Its domains are not present in the ScholarTool v2.0.0 profile, so ModelScope URLs must not be treated as supported merely because they serve public models or datasets.

If ModelScope support is proposed later, first confirm the exact API, download, and CDN domains against the ScholarTool-supported domain list. Until that check and a dedicated adapter are complete, it remains unsupported.

## S3, Azure, and arbitrary HTTPS

S3, S3-compatible services, Azure Blob Storage, and arbitrary HTTPS endpoints are **not supported** because their required domains are absent from the current ScholarTool v2.0.0 profile. This includes common bucket-style and service-style URLs; there is no fallback to direct host networking.

The GCS exception is limited to the documented `gs://` form and the unsigned `storage.googleapis.com` input form, with requests routed through the configured `www.googleapis.com` endpoint.

## Adding a future source

Before implementing a new source:

1. Identify every required hostname, including API, metadata, redirect, and CDN endpoints.
2. Confirm that those exact domains are supported by the relevant ScholarTool profile/version.
3. If they are absent, update the upstream ScholarTool domain policy first; do not bypass it in `scholar-fetch`.
4. Implement an `AdapterSpec` and sandbox runtime module, then register it through the `scholar_fetch.adapters` entry point.
5. Add dry-run, version pinning, checksum, retry, and offline tests.

An adapter plugin is trusted Python code, but it cannot expand ScholarTool's network allowlist by itself. See [Adapter plugins](ADAPTER_PLUGINS.md) for the extension interface.

## Related documentation

- [README](../README.md)
- [Installation](INSTALL_EN.md)
- [Quickstart](QUICKSTART_EN.md)
- [GCS downloads](GCS.md)
- [Threat model](THREAT_MODEL.md)
