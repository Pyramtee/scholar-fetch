"""Bootstrap an adapter with an explicitly mounted site-packages directory."""

import os
import runpy
import sys

site_packages = os.environ.get("SCHOLAR_FETCH_SITE_PACKAGES")
if site_packages:
    sys.path.insert(0, site_packages)

adapter_root = os.environ.get("SCHOLAR_FETCH_ADAPTER_ROOT")
adapter_module = os.environ.get("SCHOLAR_FETCH_ADAPTER_MODULE")
if adapter_root and adapter_module:
    sys.path.insert(0, adapter_root)
    runpy.run_module(adapter_module, run_name="__main__", alter_sys=True)
else:
    runpy.run_path("/adapter.py", run_name="__main__")
