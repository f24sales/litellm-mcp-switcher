import json

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp_switcher import citadel
from mcp_switcher.models import CitadelInput, Problem


class CitadelAccessTests(unittest.TestCase):
    def test_login_grant_is_independent_and_follows_only_enabled_logins(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "access.json"
            initial = "owner@example.org;virtual,other-client;virtual,another-key"
            path.write_text(json.dumps({"routes": {citadel.ROUTE: initial}}))
            path.chmod(0o600)
            with patch.dict("os.environ", {"LITELLM_MCP_SWITCHER_CITADEL_ACCESS_FILE": str(path)}):
                def save(login, direct, login_direct):
                    form = citadel.read("virtual", login)
                    form.update(direct=direct, login_direct=login_direct)
                    return citadel.update("virtual", CitadelInput(**form), login)

                with self.assertRaises(Problem):
                    save("", False, True)
                login_only = save("login", False, True)
                self.assertTrue(login_only["login_direct"])
                self.assertFalse(login_only["direct"])
                citadel.replace_login("virtual", "login", "rotated")
                self.assertTrue(citadel.read("virtual", "rotated")["login_direct"])
                self.assertNotIn("login;virtual", path.read_text())
                save("rotated", True, False)
                citadel.replace_login("virtual", "rotated", "next")
                self.assertFalse(citadel.read("virtual", "next")["login_direct"])
                save("next", True, True)
                citadel.replace_login("virtual", "next", "")
                citadel.replace_login("virtual", "next", "")  # Journal recovery is idempotent.
                effective = citadel.read("virtual", "")
                self.assertTrue(effective["direct"])
                self.assertFalse(effective["login_direct"])
                self.assertEqual(effective["emails"], ["owner@example.org"])
                self.assertNotIn("next;virtual", path.read_text())
                self.assertIn("other-client;virtual", path.read_text())

    def test_edit_rotate_and_remove_preserves_other_grants(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "access.json"
        initial = "original@example.org;first,separate-client;first,second"
        path.write_text(json.dumps({"routes": {citadel.ROUTE: initial}}))
        path.chmod(0o640)
        self.enterContext(patch.dict("os.environ", {"LITELLM_MCP_SWITCHER_CITADEL_ACCESS_FILE": str(path)}))

        def edit(key, email):
            return CitadelInput(emails=[email], direct=True, revision=citadel.read(key)["revision"])

        change = edit("first", "new@example.org")
        citadel.update("first", change)
        with self.assertRaises(Problem) as stale:
            citadel.update("first", change)
        assert stale.exception.status == 409
        with self.assertRaises(Problem) as collision:
            citadel.update("second", edit("second", "NEW@example.org"))
        assert collision.exception.status == 409
        citadel.replace_key("first", "rotated")
        assert citadel.read("rotated")["emails"] == ["new@example.org"]
        assert citadel.read("rotated")["direct"]
        assert "separate-client;rotated" in path.read_text()
        citadel.replace_key("rotated")
        assert json.loads(path.read_text())["routes"][citadel.ROUTE] == "second"
        assert path.stat().st_mode & 0o777 == 0o640
