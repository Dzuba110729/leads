"""Offline integrity/signature verification of the project-private official npm pin.

Run before rollout or after restoring the pin. No API/auth/network access.
Registry metadata, public keys and tarballs are retained under secrets/codex-runtime.
The public npm registry key is trusted via HTTPS at installation, not Apple signing.
"""
from pathlib import Path
import base64
import hashlib
import io
import json
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.172.0"
EXPECTED_BINARY = "f30a99714dc984876864239ef60563949b1e21421a7c9180422f51fd39186bc6"
REGISTRY_KEY = "SHA256:DhQ8wR5APBvFHLF/+Tc+AYvPOdTpcIDqOhxsBHRwC7U"
REGISTRY_KEY_DER_SHA256 = "fb190a462123443500cbcdb6519623e7179e9f38d84ad4e9362b72d2b68b62c1"
RUNTIME = ROOT / "secrets/codex-runtime" / VERSION
MEMBER = "package/vendor/aarch64-apple-darwin/bin/codex"


def verify():
    keys = json.loads((RUNTIME / "npm-keys.json").read_text())["keys"]
    result = {"version": VERSION, "registry": "https://registry.npmjs.org",
              "repository": "https://github.com/openai/codex", "packages": {}}
    for name, version in (("platform", VERSION + "-darwin-arm64"), ("wrapper", VERSION)):
        meta = json.loads((RUNTIME / f"npm-{name}.json").read_text())
        assert meta["name"] == "@openai/codex" and meta["version"] == version
        assert meta["repository"]["url"] == "git+https://github.com/openai/codex.git"
        assert meta["dist"]["tarball"].startswith("https://registry.npmjs.org/@openai/codex/-/")
        archive = (RUNTIME / f"{name}.tgz").read_bytes()
        integrity = "sha512-" + base64.b64encode(hashlib.sha512(archive).digest()).decode()
        assert integrity == meta["dist"]["integrity"], "npm archive integrity mismatch"
        signatures = 0
        with tempfile.TemporaryDirectory(prefix="og1-npm-verify-") as tmp:
            work = Path(tmp)
            (work / "message").write_text(f"{meta['name']}@{meta['version']}:{integrity}")
            for sig in meta["dist"]["signatures"]:
                assert sig["keyid"] == REGISTRY_KEY
                key = next(k for k in keys if k["keyid"] == REGISTRY_KEY)
                der = base64.b64decode(key["key"])
                assert hashlib.sha256(der).hexdigest() == REGISTRY_KEY_DER_SHA256
                (work / "key.der").write_bytes(der)
                (work / "signature").write_bytes(base64.b64decode(sig["sig"]))
                subprocess.run(["/usr/bin/openssl", "dgst", "-sha256", "-verify", str(work / "key.der"),
                                "-keyform", "DER", "-signature", str(work / "signature"), str(work / "message")],
                               check=True, capture_output=True)
                signatures += 1
        assert signatures > 0
        result["packages"][name] = {"version": version, "tarball": meta["dist"]["tarball"],
            "sha256": hashlib.sha256(archive).hexdigest(), "integrity": integrity,
            "registry_signatures_verified": signatures, "registry_key": REGISTRY_KEY}
        if name == "platform":
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                official = tar.extractfile(MEMBER).read()
            binary = RUNTIME / "platform" / MEMBER
            assert binary.read_bytes() == official, "installed payload differs from official archive"
            assert hashlib.sha256(official).hexdigest() == EXPECTED_BINARY
            assert binary.stat().st_mode & 0o111, "binary not executable"
    result.update(binary_sha256=EXPECTED_BINARY, binary_relative_path=str(binary.relative_to(ROOT)),
                  trust="HTTPS official npm namespace + npm ECDSA registry signatures + SHA-512 archives + exact binary SHA-256",
                  apple_strict_signature="invalid even in exact official npm payload; not used as integrity proof",
                  sigstore_attestation="retained for audit; not independently cryptographically verified")
    (RUNTIME / "manifest.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
