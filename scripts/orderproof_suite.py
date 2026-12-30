"""Check the trusted, offline OrderProof bundle or explicitly refresh its source pin."""

import argparse
from pathlib import Path
import re

from quality_flow.suites.registry import SuiteRegistry
from quality_flow.suites.revision import CACHE_DIRS, check_revision, source_revision

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "demo_suites/orderproof"
REGISTRY = ROOT / "config/suites.yaml"
MODULES = ("orderproof", "audit", "tests", "pgchecks", "experiments")
TOP = ("requirements.txt", "pytest.ini", "ruff.toml")
TEXT = {".py", ".sql", ".html", ".css", ".js", ".svg"}


def sources(root: Path) -> dict[str, bytes]:
    """Never mirror a repository root, generated reports, databases or local settings."""
    paths = [root / name for name in TOP]
    for folder in MODULES:
        directory = root / folder
        if directory.is_symlink():
            raise ValueError(f"cannot bundle linked folder {folder}")
        paths.extend(
            p for p in directory.rglob("*")
            if p.suffix in TEXT and not CACHE_DIRS.intersection(p.relative_to(root).parts)
        )
    result = {}
    for path in paths:
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"not a regular project file: {path.name}")
        relative = path.relative_to(root).as_posix()
        result[relative] = path.read_text(encoding="utf-8").encode("utf-8")
    if not {"orderproof/__init__.py", "tests/conftest.py"} <= result.keys():
        raise ValueError("OrderProof source is incomplete")
    return result


def bundle_files():
    for path in BUNDLE.rglob("*"):
        if not CACHE_DIRS.intersection(path.relative_to(BUNDLE).parts):
            if path.is_symlink():
                raise ValueError(f"linked bundle entry: {path.name}")
            if path.is_file():
                yield path.relative_to(BUNDLE).as_posix()


def refresh(source: Path) -> None:
    """Refresh only from an explicitly given, separately reviewed checkout."""
    files = sources(source)
    extra = set(bundle_files()) - files.keys()
    if extra:
        raise ValueError(f"review and remove obsolete bundle files first: {sorted(extra)}")
    for name, content in files.items():
        dest = BUNDLE / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(content)
    # Case IDs are a separate review decision. Never bless missing tests by discovery.
    pin = source_revision(BUNDLE)
    text, count = re.subn(
        r"(?m)(^  orderproof-api:\n    source_revision: )sha256:[0-9a-f]{64}$",
        lambda m: m[1] + pin,
        REGISTRY.read_text(encoding="utf-8"),
    )
    if count != 1:
        raise ValueError("expected a single OrderProof pin, review registry before updating")
    REGISTRY.write_text(text, encoding="utf-8", newline="\n")


def verify(source: Path | None = None) -> None:
    suite = SuiteRegistry.from_yaml(REGISTRY, ROOT).get("orderproof-api")
    if suite.working_directory != BUNDLE or not suite.source_revision.startswith("sha256:"):
        raise ValueError("expected a pinned local OrderProof suite")
    local = sources(BUNDLE)
    if set(bundle_files()) != set(local):
        raise ValueError("unexpected file in OrderProof bundle")
    if source is not None:
        other = sources(source)
        drift = [p for p in local.keys() | other.keys() if local.get(p) != other.get(p)]
        if drift:
            raise ValueError(f"OrderProof source drift: {sorted(drift)}")
    check_revision(BUNDLE, suite.source_revision)
    if not suite.gate_policy.required_cases:
        raise ValueError("OrderProof requires a reviewed case inventory")
    print(f"OrderProof: {len(local)} files, {len(suite.gate_policy.required_cases)} required cases")
    print(suite.source_revision)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="path to a reviewed OrderProof checkout")
    parser.add_argument("--sync", action="store_true", help="copy approved source types and update pin")
    args = parser.parse_args()
    if args.sync and not args.source:
        parser.error("--sync requires --source")
    try:
        if args.sync:
            refresh(args.source)
        verify(args.source)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"OrderProof check failed: {exc}\n")


if __name__ == "__main__":
    main()
