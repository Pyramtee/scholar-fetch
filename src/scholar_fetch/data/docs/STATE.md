# Cache and job state

`scholar_fetch.state` provides read-only accounting and conservative cleanup.
Statistics read directory metadata and file sizes only: they do not read package
contents or credentials and do not invoke a downloader or runtime.

## Output directories

Pass an output directory explicitly to `jobs_list(root)` and `jobs_clean(root)`.
For `cache_info(config)` and `cache_prune(config, ...)`, configure `output_dirs`
or `output_dir`; the default is the current working directory.

```json
{
  "output_dirs": ["/data/hf-repo", "/data/gcs-bucket"]
}
```

Interrupted multi-connection downloads may also keep Range control files and
parts under the task's `partial/.cache/ranges/` directory. Cleanup preserves
nonempty partials and never treats these files as published data.

Each output directory stores task metadata under:

```text
<output>/.scholar-fetch/<task-id>/
├── manifest.json
├── publish-journal.json   # optional recovery journal
└── partial/               # optional staging directory
```

## Inspect caches

```bash
scholar-fetch cache info --json
scholar-fetch cache prune --json
scholar-fetch cache prune --older-than-days 30 --apply --json
```

`cache_info()` reports:

- `package_cache`: size and regular-file count outside the HF runtime, with a
  separate count for reconstructible temporary files;
- `hf_runtime`: all managed runtime versions, the current lock version, sizes,
  and file counts;
- `outputs`: metadata size and file count for each configured output directory;
- `total_bytes`, `total_files`, and `total_symlinks` across those scopes.

Symlinks are counted but never followed. Published data files are not included in
the `.scholar-fetch` metadata totals.

## Prune caches safely

```python
from scholar_fetch.state import cache_prune

plan = cache_prune(config)                         # dry-run by default
plan = cache_prune(config, older_than_days=30)     # include old partials
result = cache_prune(config, dry_run=False)        # actually delete
```

The CLI maps `--apply` to `dry_run=False`. The Python API never deletes by
default.

Only these paths are eligible:

1. regular package-cache temporary files matching the `tempfile` naming scheme;
2. managed HF runtime directories whose lock hash is not the current lock;
3. task `partial` directories without a journal, and only when
   `--older-than-days` is explicitly supplied.

`older_than_days` must be a nonnegative finite number. Partial age is based on
the directory mtime. Manifests, journals, and published output files are never
selected. A partial belonging to a task with a journal is always preserved.

Results contain `dry_run`, `older_than_days`, `candidates`, `would_remove`,
`removed`, `bytes`, and `files`. During a dry-run, `removed` is empty and
candidates appear in `would_remove`.

## List and clean jobs

```bash
scholar-fetch jobs list --root ./data --json
scholar-fetch jobs clean --root ./data --json
scholar-fetch jobs clean --root ./data --apply --json
```

`jobs_list(root)` scans `<root>/.scholar-fetch/*/manifest.json` and returns tasks
sorted by task ID. Each item includes:

- `task`, `root`, and `source`;
- HF `revision`/`commit` or GCS `generation`;
- `files`/`file_count` and `bytes`/`total_bytes`;
- `manifest`/`manifest_path`, `mtime`, and `mtime_ns`;
- `has_journal` and `has_partial`.

Counts and sizes come from the manifest; published files are not read. Invalid
JSON and symlinked manifest paths are rejected.

`jobs_clean(root)` handles only tasks with a manifest. Before deleting anything,
it performs full manifest validation, including every published file's size and
SHA-256. It may remove only:

- an empty `partial` directory belonging to a completed task;
- a journal in state `complete`, `manifest`, or `committed` whose `manifest_data`
  exactly matches the validated manifest.

A journal is considered obsolete only when the current manifest proves that the
transaction crossed the commit point. Wall-clock age is not used. Nonempty
partials, active journals, invalid manifests, and mismatched journals are
preserved; unsafe or inconsistent journals cause an error.

## Deletion safety

Every deletion path is checked for symlink components and validated with
`private` (a current-user-owned `0700` directory) or `regular` (a regular file).
Candidate directory trees are scanned first and rejected if they contain
symlinks or special files. Dry-run performs the same safety checks without
modifying the filesystem. Immediately before an applied cleanup, journals are
revalidated so a task that becomes active during planning is preserved.
