# Download plans and batches

A plan records an approved dry-run preview. `apply` executes that plan without a
second approval preview: HF branches are replaced by the approved commit, and a
recursive GCS listing must match the approved object versions. A batch runs
several jobs serially in dependency order. Both commands use the normal
ScholarTool sandbox and do not run ScholarTool directly on the host.

## Create and apply a plan

```bash
scholar-fetch hf plan ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --local-dir ./data/mnist \
  --output ./mnist-plan.json

 scholar-fetch apply ./mnist-plan.json
```

The equivalent GCS commands are:

```bash
scholar-fetch gcs plan gs://bucket/prefix/ --recursive \
  --local-dir ./data/bucket --output ./gcs-plan.json
scholar-fetch apply ./gcs-plan.json
```

Plan files use schema version 1:

```json
{
  "schema_version": 1,
  "app_version": "0.2.0",
  "adapter": "hf",
  "job": {
    "source": "hf",
    "repo": "org/repo",
    "revision": "main",
    "dry_run": true
  },
  "preview": {
    "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "files": [
      {"path": "data.bin", "size": 3, "git_blob": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
    ]
  },
  "dest": "/absolute/path/to/output"
}
```

The destination is selected from `job.dest`, `job.local_dir`, `job.output`,
`preview.dest`, `preview.local_dir`, `preview.output`, or the adapter default, in
that order. The CLI writes the final `--local-dir` choice into the plan. Relative
destinations are stored as absolute paths.

`load_plan()` is offline and validates the schema, application version, adapter,
job constraints, preview files, version pins, and destination. It rejects
duplicate JSON fields, non-standard numeric values, symlinks, duplicate or
conflicting paths, path traversal, the filesystem root, and reserved metadata
paths.

### Version pinning

Applying a plan:

- sets `dry_run` to `false`;
- replaces an HF branch or tag with the approved 40-character commit;
- pins a single GCS object to the approved generation;
- for a recursive GCS plan, compares the current prefix listing with every
  approved path, size, generation, and CRC32C before transferring any bytes.

A changed or incomplete recursive listing fails instead of silently downloading
a different set of objects. Normal adapter integrity checks still run during the
transfer.

The Python API accepts an injected channel factory:

```python
from scholar_fetch.plan import apply_plan, load_plan

plan = load_plan("download-plan.json")
result = apply_plan(plan, channel_factory, config)
```

The canonical factory signature is `channel_factory(adapter_name, config)`. It
must return an activated and authorized `Channel`. One-argument closures are
also accepted. Plan application does not perform another preview request.

Downloads and plan application do not invoke a campus login provider by
default. Authenticate first, or explicitly add `--allow-login` to `apply` (or to
an individual batch job's `args`).

## Batch files

`batch` accepts a JSON object with a `jobs` array:

```json
{
  "jobs": [
    {
      "name": "base",
      "adapter": "hf",
      "args": {"repo": "org/repo", "revision": "main"},
      "dest": "./data/base"
    },
    {
      "name": "derived",
      "adapter": "hf",
      "args": {"repo": "org/other", "revision": "main"},
      "dest": "./data/derived",
      "depends_on": ["base"]
    }
  ]
}
```

Each `args` object contains the same fields as the corresponding argparse
namespace, such as `repo`, `files`, `revision`, `recursive`, `include`,
`allow_login`, or `atomic`. `dest` is the output directory for that job.

```bash
scholar-fetch batch ./jobs.json --dry-run --json
scholar-fetch batch ./jobs.json --apply --json
```

Batch execution rules:

- jobs run serially in stable topological order;
- duplicate names, missing dependencies, self-dependencies, and cycles are
  rejected before execution;
- the default is dry-run; `--apply` performs the transfers;
- dry-run never invokes a campus login provider, even if a job's `args` contains
  `allow_login: true`;
- the first exception or failed result stops the batch;
- all remaining jobs are reported as `skipped`;
- the command exits nonzero if any job fails;
- each job uses the normal destination checks, manifests, retry behavior, and
  optional `--atomic` publication semantics.

The Python API is `load_jobs(path)` plus
`run_batch(jobs, runner, dry_run=True)`. The runner receives a job and the
`dry_run` keyword and is responsible for adapter, channel, and authentication
integration.
