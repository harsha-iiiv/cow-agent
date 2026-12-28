"""Exercise the signed release format with a disposable signer and synthetic wheel."""

import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from zipfile import ZipFile

from scripts import release


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bundle = self.root / "dist"
        self.bundle.mkdir()
        self.commit = "b" * 40
        self.tag = "v2.3.4"
        wheel, source, self.sbom, self.formula = release.payload(self.bundle, self.tag)
        with ZipFile(wheel, "w") as archive:
            archive.writestr("cow_agent_cli-2.3.4.dist-info/METADATA", "Name: cow-agent-cli\nVersion: 2.3.4\n")
        self.source = source
        with tarfile.open(source, "w:gz", format=tarfile.PAX_FORMAT) as archive:
            archive.addfile(tarfile.TarInfo("cow_agent_cli-2.3.4/PKG-INFO"))
        self.sbom.write_text(json.dumps({
            "metadata": {"component": {"name": "cow-agent-cli", "version": "2.3.4"}},
            "components": [{"name": "mcp"}],
        }))

    def test_existing_release_keeps_original_artifact_names(self):
        wheel, source, _, _ = release.payload(self.bundle, "v0.3.0")
        self.assertEqual(wheel.name, "cow_agent-0.3.0-py3-none-any.whl")
        self.assertEqual(source.name, "cow_agent-0.3.0.tar.gz")

    def test_reject_gnu_source_headers_before_signing(self):
        with tarfile.open(self.source, "w:gz", format=tarfile.GNU_FORMAT) as archive:
            archive.addfile(tarfile.TarInfo("cow_agent_cli-2.3.4/PKG-INFO"))
        with self.assertRaisesRegex(ValueError, "POSIX pax"):
            release.prepare(self.bundle, self.tag, self.commit)
        self.assertFalse((self.bundle / release.MANIFEST).exists())

    def test_provenance_pins_exact_artifacts_and_source(self):
        release.prepare(self.bundle, self.tag, self.commit)
        self.assertIn(f'tag: "{self.tag}", revision: "{self.commit}"', self.formula.read_text())
        document = json.loads((self.bundle / release.PROVENANCE).read_bytes())
        subjects = {item["name"]: item["digest"]["sha256"] for item in document["subject"]}
        expected = release.payload(self.bundle, self.tag)
        self.assertEqual(subjects, {p.name: release.digest(p) for p in expected})
        definition = document["predicate"]["buildDefinition"]
        self.assertEqual(definition["resolvedDependencies"][0]["digest"]["gitCommit"], self.commit)
        self.assertEqual(definition["externalParameters"]["tag"], self.tag)

    def test_reject_wrong_version_and_unexpected_assets(self):
        with self.assertRaises(ValueError):
            release.prepare(self.bundle, "v9.9.9", self.commit)
        extra = self.bundle / "unexpected"
        extra.touch()
        with self.assertRaises(ValueError):
            release.prepare(self.bundle, self.tag, self.commit)
        extra.unlink()
        self.sbom.write_text(self.sbom.read_text().replace("2.3.4", "2.3.5"))
        with self.assertRaises(ValueError):
            release.prepare(self.bundle, self.tag, self.commit)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "requires OpenSSH for local signing")
    def test_signed_bundle_rejects_modified_files_and_wrong_commit(self):
        release.prepare(self.bundle, self.tag, self.commit)
        key = self.root / "temporary"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
        subprocess.run(["ssh-keygen", "-Y", "sign", "-n", release.NAMESPACE, "-f", key,
                        self.bundle / release.MANIFEST], check=True, capture_output=True)
        trusted = key.with_suffix(".pub")
        key.unlink()
        release.verify(self.bundle, self.tag, self.commit, trusted)
        with self.assertRaisesRegex(ValueError, "Provenance mismatch"):
            release.verify(self.bundle, self.tag, "f" * 40, trusted)
        self.formula.write_text("modified after signing")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            release.verify(self.bundle, self.tag, self.commit, trusted)
        (self.bundle / release.MANIFEST).write_bytes(b"forged manifest")
        with self.assertRaisesRegex(ValueError, "Invalid release signature"):
            release.verify(self.bundle, self.tag, self.commit, trusted)


if __name__ == "__main__":
    unittest.main()
