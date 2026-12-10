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


if __name__ == "__main__":
    unittest.main()
