import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from exclude import exclude

REPORT = "### Website URL\n\nhttps://o.github.io/p/\n\n### Source repository\n\n{}\n"


class ExcludeTests(unittest.TestCase):
    def test_report_adds_its_repository_once_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "exclusions.json"
            path.write_text('{"repositories": ["Kept/one"], "urls": []}')
            for address in (
                "https://github.com/Owner/Pro.ject",
                "https://github.com/owner/pro.ject/",
            ):
                self.assertEqual(
                    exclude(REPORT.format(address), path).casefold(), "owner/pro.ject"
                )
            self.assertEqual(
                json.loads(path.read_text())["repositories"],
                ["Kept/one", "Owner/Pro.ject"],
            )
            for junk in (
                "owner/project",
                "https://github.com/a/b/../../c",
                "https://github.com/a/b; rm -rf",
                "https://evil.example/a/b",
            ):
                with self.assertRaises(SystemExit):
                    exclude(REPORT.format(junk), path)
            with self.assertRaises(SystemExit):
                exclude("https://github.com/owner/project", path)


if __name__ == "__main__":
    unittest.main()
