"""Source-level pins for the GitHub Actions workflows."""

import re
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


class TestNoEarlyExitGrepAfterNetworkPipe(unittest.TestCase):
    def test_no_curl_piped_into_grep_q(self):
        # Under `set -o pipefail`, `curl ... | grep -q` fails exactly when grep matches: grep exits on the first
        # match, curl gets "Failed writing body" (23) and the pipeline reports failure. That made a healthy
        # production deploy roll itself back. Capture the body first, then grep it.
        offenders = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if not line.lstrip().startswith("#") and re.search(r"\bcurl\b[^|#]*\|\s*grep\s+-\w*q", line):
                    offenders.append(f"{path.name}:{n}: {line.strip()}")
        self.assertEqual(offenders, [])


def _jobs(text):
    """Yield (name, lines) for each job: a 2-space-indented key under the top-level `jobs:`."""
    in_jobs, name, body = False, None, []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" "):
            if name:
                yield name, body
            in_jobs, name, body = line.rstrip() == "jobs:", None, []
        elif in_jobs and re.match(r"^  [\w-]+:\s*$", line):
            if name:
                yield name, body
            name, body = line.strip()[:-1], []
        elif name:
            body.append(line)
    if name:
        yield name, body


def _job_permissions(body):
    """The keys of the job-level `permissions:` block (4-space indent), or None when the job sets none."""
    keys, inside = None, False
    for line in body:
        if re.match(r"^    permissions:", line):
            keys, inside = set(), True
        elif inside and re.match(r"^      [\w-]+:", line):
            keys.add(line.split(":")[0].strip())
        elif inside and not line.startswith("      "):
            inside = False
    return keys


class TestJobPermissionsKeepCheckout(unittest.TestCase):
    def test_job_permissions_that_check_out_keep_contents_read(self):
        # A job-level `permissions:` block replaces the workflow-level one. A job that set only `id-token: write`
        # lost `contents: read`, so the checkout failed ("Repository not found") while the repository was private.
        offenders = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for name, body in _jobs(path.read_text(encoding="utf-8")):
                keys = _job_permissions(body)
                if keys is not None and any("actions/checkout" in line for line in body) and "contents" not in keys:
                    offenders.append(f"{path.name}: job {name}")
        self.assertEqual(offenders, [])

    def test_ci_only_lints_and_the_docs_say_who_runs_the_tests(self):
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        self.assertEqual([name for name, _ in _jobs(text)], ["lint"])
        self.assertIn("uv run ruff check .", text)
        contributing = (WORKFLOWS.parent.parent / "CONTRIBUTING.md").read_text(encoding="utf-8")
        self.assertIn("CI only lints", contributing)
        self.assertIn("uv run --python 3.11", contributing)  # nothing else checks the oldest supported Python

    def test_the_oldest_supported_python(self):
        pyproject = (WORKFLOWS.parent.parent / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('requires-python = ">=3.11"', pyproject)

    def test_parser_sees_the_release_job(self):
        jobs = dict(_jobs((WORKFLOWS / "release.yml").read_text(encoding="utf-8")))
        self.assertIn("build-and-publish", jobs)
        self.assertEqual(_job_permissions(jobs["build-and-publish"]), {"contents", "id-token"})


class TestPublicRepositoryUsesHostedRunners(unittest.TestCase):
    def test_no_job_runs_on_a_self_hosted_runner(self):
        # Anyone can open a pull request here, and it runs the workflow files of that pull request.
        offenders = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.match(r"\s*runs-on:", line) and line.split(":", 1)[1].strip() != "ubuntu-latest":
                    offenders.append(f"{path.name}:{n}: {line.strip()}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
