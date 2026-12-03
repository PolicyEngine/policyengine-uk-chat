"""Check the PostgreSQL integration test wiring without a database."""

import os
import subprocess
import sys
from pathlib import Path

import yaml

TESTS_WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/tests.yml"


def test_pull_request_ci_requires_disposable_postgres():
    workflow = yaml.safe_load(TESTS_WORKFLOW.read_text())
    backend_environment = workflow["jobs"]["backend"]["env"]
    assert backend_environment["CAPABILITY_TEST_POSTGRES_URL"].startswith("postgresql://")
    assert backend_environment["CAPABILITY_TEST_POSTGRES_REQUIRED"] == "1"


def test_a_missing_url_fails_these_tests_only_where_postgres_is_required():
    environment = {
        name: value
        for name, value in os.environ.items()
        if name
        not in {
            "CAPABILITY_TEST_POSTGRES_URL",
            "CAPABILITY_TEST_POSTGRES_REQUIRED",
            "PYTEST_ADDOPTS",
        }
        and not name.startswith(("COV_CORE_", "COVERAGE_"))
    }

    def run(**extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                str(Path(__file__).with_name("test_data_api_lockdown.py")),
                "-q",
                "-p",
                "no:cacheprovider",
                "-k",
                "test_privilege_lists_follow_the_server_version",
            ],
            env={**environment, **extra},
            capture_output=True,
            text=True,
            timeout=300,
        )

    required = run(CAPABILITY_TEST_POSTGRES_REQUIRED="1")
    assert required.returncode == 1, required.stdout + required.stderr
    assert "CAPABILITY_TEST_POSTGRES_URL is not set" in required.stdout
    assert "1 error" in required.stdout

    optional = run()
    assert optional.returncode == 0, optional.stdout + optional.stderr
    assert "1 skipped" in optional.stdout
