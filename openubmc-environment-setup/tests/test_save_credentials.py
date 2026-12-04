"""Tests for non-interactive local default/target credential saving and default-user inheritance."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "openubmc-environment-setup" / "scripts" / "save_credentials.py"
sys.path.insert(0, str(ROOT / "openubmc-target-runtime"))
from openubmc_target_runtime import CredentialResolver


class SaveCredentialsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("OPENUBMC_", "XDG_"))
        }
        self.env["HOME"] = str(self.home)
        self.env["XDG_CONFIG_HOME"] = str(self.home / ".config")
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"

    def run_cli(self, *args: str, payload: dict) -> tuple[int, dict, str]:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args],
            input=json.dumps(payload),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        combined = result.stdout + result.stderr
        return result.returncode, json.loads(result.stdout), combined

    def _resolver(self) -> CredentialResolver:
        return CredentialResolver(environ=self.env)

    def test_save_defaults_and_resolve_new_bmc_and_os_targets(self):
        code, body, combined = self.run_cli(
            "--scope", "defaults", "--from-stdin",
            payload={
                "bmc": {"user": "bmc-default-user", "password": "bmc-default-secret"},
                "os": {"user": "os-default-user", "password": "os-default-secret"},
            },
        )
        self.assertEqual(code, 0, combined)
        self.assertTrue(body["saved"])
        self.assertEqual(body["scope"], "defaults")
        self.assertEqual(body["purposes"], ["bmc", "os"])
        self.assertNotIn("bmc-default-secret", combined)
        self.assertNotIn("os-default-secret", combined)

        resolver = self._resolver()
        bmc_ssh = resolver.resolve_local(task_id="t1", host="192.0.2.10", purpose="bmc", transport="ssh")
        bmc_rf = resolver.resolve_local(task_id="t1", host="192.0.2.10", purpose="bmc", transport="redfish")
        os_ssh = resolver.resolve_local(task_id="t1", host="192.0.2.11", purpose="os", transport="ssh")
        self.assertEqual((bmc_ssh.credentials.user, bmc_ssh.credentials.password), ("bmc-default-user", "bmc-default-secret"))
        self.assertEqual((bmc_rf.credentials.user, bmc_rf.credentials.password), ("bmc-default-user", "bmc-default-secret"))
        self.assertEqual((os_ssh.credentials.user, os_ssh.credentials.password), ("os-default-user", "os-default-secret"))

    def test_password_only_target_override_inherits_default_username(self):
        code, _, combined = self.run_cli(
            "--scope", "defaults", "--from-stdin",
            payload={
                "bmc": {"user": "bmc-default-user", "password": "bmc-default-secret"},
                "os": {"user": "os-default-user", "password": "os-default-secret"},
            },
        )
        self.assertEqual(code, 0, combined)

        code, body, combined = self.run_cli(
            "--scope", "target", "--target", "192.0.2.20", "--purpose", "bmc", "--from-stdin",
            "--os-ip", "192.0.2.21", "--confirm-same-device",
            payload={"password": "host-only-bmc-secret"},
        )
        self.assertEqual(code, 0, combined)
        self.assertTrue(body["saved"])
        self.assertTrue(body["inherited_default_user"])
        self.assertEqual(body["associated_os_ip"], "192.0.2.21")
        self.assertNotIn("host-only-bmc-secret", combined)

        code, os_body, os_combined = self.run_cli(
            "--scope", "target", "--target", "192.0.2.21", "--purpose", "os", "--from-stdin",
            payload={"password": "host-only-os-secret"},
        )
        self.assertEqual(code, 0, os_combined)
        self.assertTrue(os_body["saved"])
        self.assertTrue(os_body["inherited_default_user"])
        self.assertNotIn("host-only-os-secret", os_combined)

        resolver = self._resolver()
        bmc = resolver.resolve_local(task_id="t2", host="192.0.2.20", purpose="bmc", transport="redfish")
        os_cred = resolver.resolve_local(task_id="t2", host="192.0.2.21", purpose="os", transport="ssh")
        other_bmc = resolver.resolve_local(task_id="t2", host="192.0.2.99", purpose="bmc", transport="ssh")
        self.assertEqual((bmc.credentials.user, bmc.credentials.password), ("bmc-default-user", "host-only-bmc-secret"))
        self.assertEqual((os_cred.credentials.user, os_cred.credentials.password), ("os-default-user", "host-only-os-secret"))
        self.assertEqual((other_bmc.credentials.user, other_bmc.credentials.password), ("bmc-default-user", "bmc-default-secret"))
        self.assertEqual(resolver.associated_os(task_id="t2", bmc_host="192.0.2.20"), "192.0.2.21")

    def test_password_only_without_default_user_fails_cleanly(self):
        code, body, combined = self.run_cli(
            "--scope", "target", "--target", "192.0.2.30", "--purpose", "bmc", "--from-stdin",
            payload={"password": "orphan-secret"},
        )
        self.assertEqual(code, 2)
        self.assertEqual(body, {"saved": False, "code": "default_user_missing"})
        self.assertNotIn("orphan-secret", combined)

    def test_os_association_conflict_requires_explicit_replacement(self):
        code, _, _ = self.run_cli(
            "--scope", "defaults", "--from-stdin",
            payload={"bmc": {"user": "bmc-default-user", "password": "bmc-default-secret"}},
        )
        self.assertEqual(code, 0)
        code, _, _ = self.run_cli(
            "--scope", "target", "--target", "192.0.2.40", "--purpose", "bmc", "--from-stdin",
            "--os-ip", "192.0.2.41", "--confirm-same-device",
            payload={"password": "s1"},
        )
        self.assertEqual(code, 0)
        code, conflict, _ = self.run_cli(
            "--scope", "target", "--target", "192.0.2.40", "--purpose", "bmc", "--from-stdin",
            "--os-ip", "192.0.2.42", "--confirm-same-device",
            payload={"password": "s1"},
        )
        self.assertEqual(code, 2)
        self.assertEqual(conflict, {"saved": False, "code": "association_conflict", "existing_os_ip": "192.0.2.41"})


if __name__ == "__main__":
    unittest.main()
