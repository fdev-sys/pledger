import os
import subprocess
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def git_commit_label():
    configured_label = os.environ.get("PLEDGER_VERSION")
    if configured_label:
        return configured_label

    repository = Path(__file__).resolve().parent.parent
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), "log", "-1", "--pretty=%s"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return "development build"
    return result.stdout.strip() or "development build"


def build_info(request):
    return {"git_commit_label": git_commit_label()}
