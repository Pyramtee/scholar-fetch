"""Bootstrap an adapter with an explicitly mounted site-packages directory."""

import os
import runpy
import sys

site_packages = os.environ.get("SCHOLAR_FETCH_SITE_PACKAGES")
if site_packages:
    sys.path.insert(0, site_packages)

runpy.run_path("/adapter.py", run_name="__main__")
