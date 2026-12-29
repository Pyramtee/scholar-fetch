"""Runs inside the download sandbox. Only this file depends on huggingface_hub."""

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from huggingface_hub import HfApi, __version__, hf_hub_download, hf_hub_url
from huggingface_hub.utils import filter_repo_objects, get_session


def git_file(common, commit, item, dst):
    # Some gateways reply Content-Length: 0 to HEAD even on a nonempty Git blob.
    url = hf_hub_url(**common, filename=item.rfilename, revision=commit)
    target = dst / item.rfilename
    target.parent.mkdir(parents=True, exist_ok=True)
    blob = hashlib.sha1(f"blob {item.size}\0".encode(), usedforsecurity=False)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
        try:
            with get_session().stream(
                "GET",
                url,
                follow_redirects=True,
                timeout=int(os.environ["HF_HUB_DOWNLOAD_TIMEOUT"]),
            ) as response:
                response.raise_for_status()
                for block in response.iter_bytes():
                    if f.tell() + len(block) > item.size:
                        raise ValueError(f"响应超过清单大小 {item.rfilename}")
                    blob.update(block)
                    f.write(block)
            if f.tell() != item.size or blob.hexdigest() != item.blob_id:
                raise ValueError(
                    f"Git 文件与仓库清单不符 {item.rfilename} ({f.tell()}/{item.size})"
                )
            f.flush()
            os.replace(f.name, target)
        finally:
            Path(f.name).unlink(missing_ok=True)


def plan_repo(info, job):
    files = job["files"]
    if files:
        plan = [
            f
            for f in info.siblings
            if any(
                f.rfilename.startswith(n) if n.endswith("/") else f.rfilename == n
                for n in files
            )
        ]
        for n in files:
            if not any(
                f.rfilename.startswith(n) if n.endswith("/") else f.rfilename == n
                for f in plan
            ):
                sys.exit(f"指定的文件或目录不存在 {n}")
    else:
        plan = list(
            filter_repo_objects(
                info.siblings,
                allow_patterns=job["include"],
                ignore_patterns=job["exclude"],
                key=lambda f: f.rfilename,
            )
        )
    if not plan:
        sys.exit("没有匹配文件，检查仓库类型、revision 和 include/exclude")
    names = {p.rfilename for p in plan}
    if len(names) != len(plan) or any(p.size is None or p.size < 0 for p in plan):
        sys.exit("仓库清单存在重复文件或缺失大小")
    for name in names:
        if (
            not name
            or name.startswith("/")
            or any(x in ("", ".", "..") for x in name.split("/"))
            or name.split("/")[0] in (".cache", ".scholar-fetch")
            or not name.isprintable()
        ):
            sys.exit("仓库含不支持的文件路径")
    return plan


def validate_limits(job, plan):
    max_files = job.get("max_files")
    if max_files is not None and len(plan) > max_files:
        raise ValueError(f"文件数 {len(plan)} 超过 max_files={max_files}")
    max_bytes = job.get("max_bytes")
    if max_bytes is not None:
        total = sum(item.size for item in plan)
        if total > max_bytes:
            raise ValueError(f"总大小 {total} 字节超过 max_bytes={max_bytes}")


def fetch(job, dst=None):
    dst = Path("/out") if dst is None else Path(dst)
    common = {"repo_id": job["repo"], "repo_type": job["repo_type"]}
    info = HfApi(token=False).repo_info(
        **common, revision=job["revision"], files_metadata=True, timeout=30
    )
    commit = info.sha
    if not commit or not re.fullmatch("[a-f0-9]{40}", commit):
        sys.exit("HF 没有返回提交号")
    if (
        job["revision"]
        and re.fullmatch("[a-f0-9]{40}", job["revision"])
        and commit != job["revision"]
    ):
        sys.exit("HF 返回的提交号与请求不一致")
    plan = plan_repo(info, job)
    validate_limits(job, plan)
    if job["sha256"] and len(plan) != 1:
        sys.exit("--sha256 仅用于单个文件")
    if not job["dry_run"]:
        remaining = sum(
            item.size for item in plan if not (dst / item.rfilename).is_file()
        )
        if remaining > shutil.disk_usage(dst).free:
            sys.exit(f"暂存空间不足，预计需 {remaining} 字节")

        def download(item):
            if item.lfs:
                hf_hub_download(
                    **common,
                    local_dir=dst,
                    token=False,
                    filename=item.rfilename,
                    revision=commit,
                )
            else:
                git_file(common, commit, item, dst)

        with ThreadPoolExecutor(max_workers=job["workers"]) as pool:
            list(pool.map(download, plan))
    return {
        "commit": commit,
        "hub_version": __version__,
        "files": [
            {
                "path": item.rfilename,
                "size": item.size,
                **(
                    {"lfs_sha256": item.lfs.sha256}
                    if item.lfs
                    else {"git_blob": item.blob_id}
                ),
            }
            for item in sorted(plan, key=lambda x: x.rfilename)
        ],
    }


def main():
    if not Path("/request.json").is_file() or not Path("/tmp/limited.crt").exists():
        sys.exit("Run via scholar-fetch hf download")
    try:
        result = fetch(json.loads(Path("/request.json").read_text())["job"])
        print("RESULT", json.dumps(result), flush=True)
    except Exception as exc:  # noqa: BLE001 - isolate SDK diagnostics at the process boundary
        # Preserve the exception chain for debugging without echoing signed URLs.
        current: BaseException | None = exc
        while current:
            response = getattr(current, "response", None)
            code = response.status_code if response is not None else ""
            msg = re.sub(
                r"https?://([\w.-]+)\S*", r"https://\1/…", str(current).split("\n")[0]
            )
            print(type(current).__name__, code, msg[:400], file=sys.stderr)
            current = current.__cause__
        sys.exit(1)


if __name__ == "__main__":
    main()
