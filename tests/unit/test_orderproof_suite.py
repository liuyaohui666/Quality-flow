"""Contracts shared by the embedded business suite and the release inventory."""

from pathlib import Path

import pytest

from quality_flow.suites.registry import SuiteRegistry


ROOT = Path(__file__).resolve().parents[2]


def test_revision_is_portable_but_covers_the_file_set_and_contents(tmp_path):
    from quality_flow.suites.revision import source_revision

    path = tmp_path / "source.py"
    path.write_bytes(b"a\r\nb\r\n")
    revision = source_revision(tmp_path)
    assert revision.startswith("sha256:")
    path.write_bytes(b"a\nb\n")
    assert source_revision(tmp_path) == revision
    path.write_bytes(b"a\nc\n")
    assert source_revision(tmp_path) != revision
    path.write_bytes(b"a\nb\n")
    path.rename(tmp_path / "renamed.py")
    assert source_revision(tmp_path) != revision
    path.write_bytes(b"a\nb\n")
    assert source_revision(tmp_path) != revision


def test_worker_refuses_to_prepare_a_modified_snapshot(tmp_path):
    from quality_flow.suites.revision import check_revision, source_revision

    (tmp_path / "test.py").write_text("pass")
    pin = source_revision(tmp_path)
    check_revision(tmp_path, pin)
    check_revision(tmp_path, "main")
    (tmp_path / "test.py").write_text("raise AssertionError")
    with pytest.raises(ValueError, match="revision"):
        check_revision(tmp_path, pin)


def test_registered_business_suite_has_a_reviewable_inventory_and_no_remote_input():
    from scripts.orderproof_suite import verify

    verify()
    suite = SuiteRegistry.from_yaml(ROOT / "config/suites.yaml", ROOT).get("orderproof-api")
    assert not suite.allowed_parameters
    assert suite.request_body is None
    assert suite.retry_policy.max_attempts == 1
    assert suite.gate_policy.required_cases
    assert suite.working_directory == ROOT / "demo_suites/orderproof"
    assert suite.source_revision.startswith("sha256:")
    assert suite.argv[:3] == ("python", "-m", "pytest")
