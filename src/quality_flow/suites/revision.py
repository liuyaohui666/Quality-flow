"""Content pins for trusted text suites, independent of checkout line endings."""

from hashlib import sha256
from pathlib import Path

CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache"})


def source_revision(root: Path) -> str:
    """Hash relative names and content digests with unambiguous record boundaries."""
    digest = sha256()
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        if CACHE_DIRS.intersection(path.relative_to(root).parts):
            continue
        if path.is_symlink():
            raise ValueError("source revision does not allow symlinks")
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
            digest.update(sha256(path.read_bytes().replace(b"\r\n", b"\n")).digest())
    return "sha256:" + digest.hexdigest()


def check_revision(workspace: Path, expected: str) -> None:
    """Legacy revision labels are descriptive. A sha256 pin is mandatory if specified."""
    if expected.startswith("sha256:") and source_revision(workspace) != expected:
        raise ValueError("source revision mismatch in copied attempt workspace")
