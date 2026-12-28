"""Build an in-toto provenance statement and verify privately signed release files."""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
from zipfile import ZipFile


REPO = "https://github.com/harsha-iiiv/cow-agent"
NAMESPACE = "cow-agent-release"
PROVENANCE = "provenance.intoto.json"
MANIFEST = "SHA256SUMS"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def payload(directory, tag):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("Expected a tag in vX.Y.Z format")
    # Signed bundles through v0.3.0 predate the PyPI distribution name.
    version = tuple(int(part) for part in tag[1:].split("."))
    distribution = "cow_agent" if version <= (0, 3, 0) else "cow_agent_cli"
    stem = f"{distribution}-{tag[1:]}"
    return [directory / name for name in (
        stem + "-py3-none-any.whl", stem + ".tar.gz", "sbom.cdx.json", "cow-agent.rb"
    )]


def manifest(files):
    return "".join(f"{digest(path)}  {path.name}\n" for path in files).encode()


def check_files(directory, files):
    if set(directory.iterdir()) != set(files) or any(p.is_symlink() or not p.is_file() for p in files):
        raise ValueError("Use an isolated release directory containing only the expected files")


def check_source_headers(source):
    """Check both the optional pax extension and each regular tar header."""
    with tarfile.open(source, "r:gz") as archive, gzip.open(source, "rb") as raw:
        if not archive.getmembers():
            raise ValueError("Empty source distribution")
        for member in archive:
            # tarfile accepts GNU headers as well, so inspect the on-disk magic.
            for offset in sorted({member.offset, member.offset_data - tarfile.BLOCKSIZE}):
                raw.seek(offset + 257)
                if raw.read(8) != tarfile.POSIX_MAGIC:
                    raise ValueError(f"Expected a POSIX pax header for {member.name}")


def prepare(directory, tag, commit):
    files = payload(directory, tag)
    wheel, source, sbom, formula = files
    check_files(directory, files[:-1])
    check_source_headers(source)
    distribution = wheel.name.split("-", 1)[0]
    name = distribution.replace("_", "-")
    with ZipFile(wheel) as archive:
        metadata = archive.read(f"{distribution}-{tag[1:]}.dist-info/METADATA").decode()
        headers = metadata.split("\n\n", 1)[0].splitlines()
        if f"Name: {name}" not in headers or f"Version: {tag[1:]}" not in headers:
            raise ValueError("Wheel metadata does not match the release")
    bom = json.loads(sbom.read_bytes())
    component = bom["metadata"]["component"]
    if component["name"] != name or component["version"] != tag[1:] or not bom["components"]:
        raise ValueError("SBOM must cover this release and its runtime dependencies")
    template = Path(__file__).resolve().parents[1] / "Formula/cow-agent.rb"
    head = f'  head "{REPO}.git", branch: "main"'
    text = template.read_text()
    if text.count(head) != 1:
        raise ValueError("Homebrew template has changed")
    formula.write_text(text.replace(head, f'  url "{REPO}.git", tag: "{tag}", revision: "{commit}"'))
    workflow = REPO + "/.github/workflows/ci.yml"
    run = os.environ.get("GITHUB_RUN_ID")
    invocation = f"{REPO}/actions/runs/{run}/attempts/{os.environ['GITHUB_RUN_ATTEMPT']}" if run else "local"
    statement = {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": path.name, "digest": {"sha256": digest(path)}} for path in files],
        "predicateType": "https://slsa.dev/provenance/v1",
        "predicate": {
            "buildDefinition": {
                "buildType": f"{REPO}/blob/{commit}/docs/release.md#build",
                "externalParameters": {"tag": tag},
                "resolvedDependencies": [{"uri": f"git+{REPO}.git", "digest": {"gitCommit": commit}}],
            },
            "runDetails": {
                "builder": {"id": f"{workflow}@{commit}" if run else "urn:cow-agent:local"},
                "metadata": {"invocationId": invocation},
            },
        },
    }
    provenance = directory / PROVENANCE
    provenance.write_text(json.dumps(statement, sort_keys=True, indent=2) + "\n")
    (directory / MANIFEST).write_bytes(manifest([*files, provenance]))


def verify(directory, tag, commit, public_key):
    files = payload(directory, tag)
    provenance = directory / PROVENANCE
    signature = directory / (MANIFEST + ".sig")
    check_files(directory, [*files, provenance, directory / MANIFEST, signature])
    checksums = (directory / MANIFEST).read_bytes()
    key = public_key.read_text().strip()
    if "\n" in key or not key.startswith("ssh-ed25519 "):
        raise ValueError("Expected one trusted OpenSSH Ed25519 public key")
    with tempfile.TemporaryDirectory() as tmp:
        allowed = Path(tmp) / "allowed_signers"
        allowed.write_text(f"cow-agent {key}\n")
        try:
            subprocess.run(["ssh-keygen", "-Y", "verify", "-n", NAMESPACE, "-I", "cow-agent",
                            "-f", allowed, "-s", signature], input=checksums, check=True, capture_output=True)
        except subprocess.CalledProcessError as error:
            raise ValueError("Invalid release signature or signing key") from error
    if checksums != manifest([*files, provenance]):
        raise ValueError("Release checksum mismatch")
    data = json.loads(provenance.read_bytes())
    definition = data["predicate"]["buildDefinition"]
    if (definition["externalParameters"]["tag"] != tag or
            definition["resolvedDependencies"][0]["digest"]["gitCommit"] != commit or
            data["subject"] != [{"name": p.name, "digest": {"sha256": digest(p)}} for p in files]):
        raise ValueError("Provenance mismatch")
    print(f"Verified {tag} at {commit}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "sign", "verify"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--public-key", type=Path)
    parser.add_argument("--private-key", type=Path)
    args = parser.parse_args()
    if not re.fullmatch("[0-9a-f]{40}", args.commit):
        parser.error("Supply the full commit SHA")
    if args.action == "prepare":
        prepare(args.directory, args.tag, args.commit)
        return
    if not args.public_key:
        parser.error("Supply a trusted public key")
    if args.action == "sign":
        if not args.private_key:
            parser.error("Supply a private signing key")
        subprocess.run(["ssh-keygen", "-Y", "sign", "-n", NAMESPACE, "-f", args.private_key,
                        args.directory / MANIFEST], check=True, stdin=subprocess.DEVNULL)
    verify(args.directory, args.tag, args.commit, args.public_key)


if __name__ == "__main__":
    main()
