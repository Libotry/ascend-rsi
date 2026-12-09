"""Offline integrity checks for shipped documentation and license assets."""
import hashlib
import json
from pathlib import Path
import re
import unittest
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]


class PackageAssetTests(unittest.TestCase):
    def test_documentation_relative_links_resolve(self):
        files = list(ROOT.glob("*.md"))
        for directory in ("docs", "shared/references", "skills"):
            files.extend((ROOT / directory).rglob("*.md"))
        files.append(ROOT / "third_party/README.md")
        checked = 0
        for file in files:
            # Fenced examples describe hypothetical paths, not shipped assets.
            text = re.sub(r"(?ms)^```[^\n]*\n.*?^```[^\n]*$", "", file.read_text(encoding="utf-8"))
            for match in re.finditer(r"\[[^\]]*\]\((?:<([^>]+)>|([^\s)]+))\)", text):
                target = match.group(1) or match.group(2)
                parsed = urlsplit(target)
                if parsed.scheme or parsed.netloc or not parsed.path:
                    continue
                checked += 1
                destination = (file.parent / unquote(parsed.path)).resolve()
                with self.subTest(file=str(file.relative_to(ROOT)), target=target):
                    self.assertTrue(destination.is_relative_to(ROOT), "local link escaped package")
                    self.assertTrue(destination.exists(), "local link has no shipped target")
        self.assertGreater(checked, 100, "documentation links were not inspected")

    def test_license_inventory_hashes_and_targets(self):
        lock = json.loads((ROOT / "upstream-lock.json").read_text(encoding="utf-8"))
        self.assertTrue((ROOT / lock["notice_file"]).is_file())
        registered = set()
        for source in lock["sources"]:
            self.assertTrue(source["revision"])
            for target in source.get("targets", []):
                with self.subTest(source=source["id"], target=target):
                    self.assertTrue((ROOT / target).is_file())
            for asset in source.get("assets", []):
                with self.subTest(source=source["id"], asset=asset["local_path"]):
                    path = ROOT / asset["local_path"]
                    payload = path.read_bytes()
                    self.assertEqual(hashlib.sha256(payload).hexdigest(), asset["sha256"])
                    self.assertEqual(len(payload), asset["size_bytes"])
                    registered.add(path.resolve())
            review = source.get("license_review")
            if review:
                path = ROOT / review["local_license_review_text"]
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), review["local_sha256"])
                registered.add(path.resolve())
        actual = {p.resolve() for p in (ROOT / "third_party").rglob("LICENSE")}
        self.assertEqual(registered, actual)
        self.assertEqual(len(actual), 4)

    def test_skill_manifest_and_no_third_party_skill_registration(self):
        manifest = json.loads((ROOT / "package-manifest.json").read_text(encoding="utf-8"))
        skills = manifest["skills"]
        self.assertEqual(len(skills), len(set(skills)))
        self.assertEqual(len(skills), 8)
        actual = {p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md")}
        self.assertEqual(set(skills), actual)
        for name in skills:
            text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            with self.subTest(skill=name):
                self.assertTrue(text.startswith("---\n"))
                self.assertRegex(text, rf"(?m)^name: {re.escape(name)}$")
                self.assertRegex(text, r"(?m)^description: .+$")
        self.assertTrue((ROOT / manifest["root_skill"]).is_file())
        self.assertTrue((ROOT / manifest["agents_guide"]).is_file())
        self.assertEqual(list((ROOT / "third_party").rglob("SKILL.md")), [])


if __name__ == "__main__":
    unittest.main()
