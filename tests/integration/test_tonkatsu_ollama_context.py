import hashlib
import io
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[2] / "infra/containers/prepare_tonkatsu_ollama_context.py"
SPEC = importlib.util.spec_from_file_location("prepare_tonkatsu_ollama_context", SCRIPT)
assert SPEC and SPEC.loader
context = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(context)


class TonkatsuOllamaContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        self.output = self.root / "context"
        self.base_image = f"ollama/ollama@sha256:{'a' * 64}"
        config = self.write_blob(b"config")
        model = self.write_blob(b"model")
        self.model_blob = self.store / "blobs" / model["digest"].replace(":", "-")
        self.manifest = self.store / context.MANIFEST
        self.manifest.parent.mkdir(parents=True)
        manifest = json.dumps({"config": config, "layers": [model]}).encode()
        self.manifest.write_bytes(manifest)
        pin = patch.object(context, "MANIFEST_SHA256", hashlib.sha256(manifest).hexdigest())
        pin.start()
        self.addCleanup(pin.stop)

    def write_blob(self, content):
        digest = hashlib.sha256(content).hexdigest()
        blobs = self.store / "blobs"
        blobs.mkdir(parents=True, exist_ok=True)
        (blobs / f"sha256-{digest}").write_bytes(content)
        return {"digest": f"sha256:{digest}", "size": len(content)}

    def test_only_verified_model_files_are_copied(self):
        self.write_blob(b"unreferenced blob")
        (self.store / "id_ed25519").write_text("unrelated file")
        context.prepare_context(self.store, self.output, self.base_image)
        self.assertEqual((self.output / "models" / context.MANIFEST).read_bytes(),
                         self.manifest.read_bytes())
        self.assertTrue((self.output / "models" / "manifests-v2").is_dir())
        self.assertEqual(len(list((self.output / "models" / "blobs").iterdir())), 2)
        self.assertEqual({path.name for path in self.output.iterdir()}, {"Dockerfile", "harden_ollama_noble.sh", "models"})
        expected_hardening = SCRIPT.with_name("harden_ollama_noble.sh").read_bytes()
        self.assertEqual((self.output / "harden_ollama_noble.sh").read_bytes(), expected_hardening)
        dockerfile = (self.output / "Dockerfile").read_text()
        self.assertLess(dockerfile.index("RUN --mount=type=bind"), dockerfile.index("COPY models/"))
        self.assertIn(f"FROM {self.base_image}\n", dockerfile)
        self.assertIn("OLLAMA_HOST=127.0.0.1:11434", dockerfile)
        self.assertIn("OLLAMA_NO_CLOUD=1", dockerfile)
        self.assertIn('VOLUME ["/run/foodtech-ollama"]', dockerfile)
        self.assertIn("TMPDIR=/run/foodtech-ollama", dockerfile)
        self.assertIn("USER 65532:65532", dockerfile)

    def test_hardening_pins_signed_snapshot_and_keeps_the_manifest_smoke_offline(self):
        patch_script = SCRIPT.with_name("harden_ollama_noble.sh").read_text()
        self.assertIn("https://snapshot.ubuntu.com/ubuntu/20261129T120000Z/", patch_script)
        self.assertIn("Suites: noble noble-security noble-updates", patch_script)
        self.assertIn("Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg", patch_script)
        self.assertIn("Acquire::Retries=0", patch_script)
        self.assertIn("APT::Update::Error-Mode=any update", patch_script)
        self.assertNotIn("Check-Valid-Until: no", patch_script)
        self.assertIn('test "$actual" = "$expected"', patch_script)
        pins = patch_script.split("done <<'VERSIONS'\n", 1)[1].split("\nVERSIONS", 1)[0]
        self.assertEqual(dict(line.split() for line in pins.splitlines()), {
            "apt": "2.8.4ubuntu0.1", "elfutils": "0.190-1.1ubuntu0.2",
            "expat": "2.6.1-2ubuntu0.7", "glibc": "2.39-0ubuntu8.12",
            "pcre2": "10.42-4ubuntu2.2", "perl": "5.38.2-3.2ubuntu0.7",
        })
        workflow = SCRIPT.parents[2] / ".github/workflows/publish-tonkatsu-ollama-image.yml"
        steps = workflow.read_text()
        smoke = steps.split("Run offline CPU smoke test", 1)[1].split("Obtain short-lived", 1)[0]
        self.assertIn("--network none --read-only --cap-drop ALL", smoke)
        self.assertIn("import MANIFEST_SHA256", smoke)
        self.assertIn("sha256sum -c -", smoke)

    def test_registry_reconstructs_same_reviewed_manifest_and_verifies_blobs(self):
        upstream = self.manifest.read_bytes()
        digest = hashlib.sha256(upstream).hexdigest()
        expected_manifest = json.loads(upstream)
        expected_manifest["layers"].append({
            "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
            "digest": f"sha256:{digest}",
            "size": len(upstream),
        })
        expected_bytes = json.dumps(expected_manifest, separators=(",", ":")).encode()
        paths = {
            "manifests/8b": upstream,
            **{f"blobs/{path.name.replace('sha256-', 'sha256:')}": path.read_bytes()
               for path in (self.store / "blobs").iterdir()},
        }

        def registry(path):
            return io.BytesIO(paths[path])

        with (
            patch.object(context, "REGISTRY_MANIFEST_SHA256", digest),
            patch.object(context, "MANIFEST_SHA256", hashlib.sha256(expected_bytes).hexdigest()),
            patch.object(context, "registry_open", side_effect=registry),
        ):
            context.prepare_context(None, self.output, self.base_image)
        store = self.output / "models"
        self.assertEqual((store / context.MANIFEST).read_bytes(), expected_bytes)
        self.assertEqual((store / "blobs" / f"sha256-{digest}").read_bytes(), upstream)

    def test_changed_public_manifest_is_rejected_before_blob_requests(self):
        with patch.object(context, "registry_open", return_value=io.BytesIO(b"changed")) as request:
            with self.assertRaisesRegex(ValueError, "public manifest differs"):
                context.prepare_context(None, self.output, self.base_image)
        request.assert_called_once_with("manifests/8b")
        self.assertFalse(self.output.exists())

    def test_rejects_changed_blob_and_removes_partial_output(self):
        self.model_blob.write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "blob digest or size mismatch"):
            context.prepare_context(self.store, self.output, self.base_image)
        self.assertFalse(self.output.exists())

    def test_rejects_symlinked_blob(self):
        replacement = self.model_blob.rename(self.root / "replacement")
        self.model_blob.symlink_to(replacement)
        with self.assertRaises(OSError):
            context.prepare_context(self.store, self.output, self.base_image)
        self.assertFalse(self.output.exists())

    def test_rejects_changed_manifest_before_creating_context(self):
        self.manifest.write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "manifest differs"):
            context.prepare_context(self.store, self.output, self.base_image)
        self.assertFalse(self.output.exists())

    def test_rejects_mutable_base_and_preserves_existing_directory(self):
        with self.assertRaisesRegex(ValueError, "pinned"):
            context.prepare_context(self.store, self.output, "ollama/ollama:latest")
        self.output.mkdir()
        marker = self.output / "keep"
        marker.touch()
        with self.assertRaises(FileExistsError):
            context.prepare_context(self.store, self.output, self.base_image)
        self.assertTrue(marker.exists())
