# Multi-connection downloads

[简体中文](MULTI_CONNECTION_ZH.md)

`scholar-fetch` supports aria2-style byte-range downloads for **Hugging Face LFS
objects** and **Google Cloud Storage objects**. A large file can be transferred
through several connections, while ordinary HF Git blobs keep the existing
single-connection path.

## Options

These options are available on `hf download`, `hf plan`, `gcs download`, and
`gcs plan`, and as batch job arguments:

| Option | Default | Meaning |
| --- | --- | --- |
| `--connections auto\|1..16` | `auto` | Per-file Range connections. `auto` chooses up to 16 from the file size; an integer requests up to that many. |
| `--min-split-size BYTES` | `8388608` (8 MiB) | Minimum file size/planning size for splitting. Files below it use one connection. |
| `--range-retries N` | `3` | Retries for each Range after its initial attempt; accepts `0..10`. |

`--connections` is per file. `--max-workers` controls how many files are
transferred concurrently, so the total number of requests can be the product of
both settings. Lower them on constrained or rate-limited links. Ranges are
aligned to 1 MiB, so the actual `range_count` can be lower than the requested
connection count for uneven file sizes.

## Scope and fallback

- HF multi-connection downloads apply to LFS objects, not regular Git blobs.
- GCS multi-connection downloads apply to individual objects, including objects
  selected by a recursive prefix download.
- `--connections 1`, files below `--min-split-size`, and unsupported file types
  use a single stream.
- If a server ignores `Range` and returns the full object with status `200`, the
  downloader falls back to one connection and discards incompatible partial
  data. Invalid partial-response metadata fails safely rather than being
  assembled.
- Pinned HF commits and GCS generations remain in force across every Range.

## Examples

```bash
# Hugging Face LFS object
scholar-fetch hf download org/repo weights.safetensors \
  --repo-type model --revision main --connections 16 \
  --min-split-size 8388608 --range-retries 3 --local-dir ./data

# GCS object; keep the generation fixed for reproducible transfers
scholar-fetch gcs download gs://bucket/large-object.bin \
  --generation 123456789 --connections auto --local-dir ./data
```

Use `--revision <40-character-commit>` when an HF download must be reproducible.

## Dry-run Range plans

Review the intended split before transferring:

```bash
scholar-fetch hf download org/repo weights.safetensors \
  --connections 8 --dry-run --json
scholar-fetch gcs download gs://bucket/large-object.bin \
  --connections 8 --dry-run --json
```

The JSON preview includes per-file Range planning metadata, including planned
connection counts and byte ranges for eligible files. Dry-run reads source
metadata but does not create the destination, part files, or Range control
files.

## Resume, control files, and integrity

Interrupted multi-connection downloads keep persistent Range control files and
part data under the task staging directory's `.cache/ranges/` tree. The control
data records the planned ranges and completed bytes, keyed to the source object
and its pinned commit or generation. Re-run the same command against the same
destination to resume; a changed object version cannot reuse old bytes. If Range
tuning such as `--connections` changes, the persisted range layout is retained
until the current transfer finishes.

Control files are implementation state, not published data. Do not edit or
delete them to force reuse. They are removed after successful verification;
corrupt or oversized parts are discarded safely. Multi-range transfers can need
up to roughly twice the object size in temporary free disk space while parts
and the assembled file coexist.

After assembly, the downloader checks the exact expected size and integrity
before publication:

- HF LFS: repository SHA-256;
- GCS: CRC32C and generation;
- any supplied external `--sha256`;
- ordinary HF Git blobs retain their Git blob SHA-1 check.

A mismatch fails the download instead of publishing unverified content. The
normal manifest and `scholar-fetch verify` workflow still apply.

## Plans and batches

`hf plan` and `gcs plan` accept the same Range options. The approved plan saves
the settings and dry-run preview; `apply` executes it with the saved version
pins.

```bash
scholar-fetch hf plan org/repo weights.safetensors \
  --connections 8 --min-split-size 8388608 --range-retries 3 \
  --local-dir ./data --output ./hf-plan.json
scholar-fetch apply ./hf-plan.json

scholar-fetch gcs plan gs://bucket/large-object.bin \
  --connections auto --local-dir ./data --output ./gcs-plan.json
scholar-fetch apply ./gcs-plan.json
```

Batch jobs use the corresponding argparse field names:

```json
{
  "jobs": [
    {
      "name": "weights",
      "adapter": "hf",
      "args": {
        "repo": "org/repo",
        "files": ["weights.safetensors"],
        "revision": "main",
        "connections": 8,
        "min_split_size": 8388608,
        "range_retries": 3
      },
      "dest": "./data"
    }
  ]
}
```

`connections` accepts `"auto"`, integer `0` (the JSON representation of auto),
or an integer from `1` to `16`. Use `batch --validate` for offline argument
validation, `batch --dry-run` to fetch metadata and inspect plans, and
`batch --apply` to transfer. See [Download plans and batches](PLANS.md) for the
full formats and safety rules.

## Measured benchmark

Representative throughput for one large file was:

| Connections | Throughput (MB/s) |
| ---: | ---: |
| 1 | ~10.5–11.5 |
| 2 | ~18.1 |
| 4 | ~21.1 |
| 8 | ~26.7 |
| 16 | ~29.1–30.4 |
| 32 | ~22.4 |

**16 connections was best in this measurement.** The 32-connection row was an
out-of-range experiment; the CLI supports at most 16. End-to-end throughput can
be lower because of 1 MiB range alignment, local assembly, and final integrity
verification. These figures are not a throughput guarantee: source, network,
storage, file size, and competing traffic all affect the result.
