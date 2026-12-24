import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pocketos import session_env
from profile_store import Profile, KEY_FILE, key_file, DEADLINE


class Sessions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_temporary_accepts_explicit_browser_without_private_disk(self):
        env = session_env(None, "brave")
        self.assertEqual(env["POCKETOS_BROWSER"], "brave")
        self.assertNotIn("POCKETOS_PROFILE_PIPE", env)
        self.assertNotIn("POCKETOS_PROFILE_NEW", env)

    def test_temporary_ignores_inherited_profile(self):
        inherited = dict(POCKETOS_PROFILE_PIPE="stale", POCKETOS_PROFILE_NEW="1",
                         POCKETOS_BROWSER="zen")
        with patch.dict(os.environ, inherited):
            self.assertTrue(session_env(None).keys().isdisjoint(inherited))

    def test_anonymous_key_can_be_reopened(self):
        import subprocess
        with key_file(b"fixture") as stream:
            for _ in range(2):
                self.assertEqual(subprocess.check_output(["cat", KEY_FILE], stdin=stream), b"fixture")

    def test_login_retry_and_reopen(self):
        def create(args, **kwargs):
            Path(args[-2]).write_bytes(b"LUKS\xba\xbe" + bytes(4090))

        with patch("profile_store.subprocess.run", side_effect=create):
            profile = Profile(self.root)
            password = "Длинная фраза 12345"
            key = profile.login(password)
        self.assertEqual(len(key), 44)
        self.assertEqual(len(profile.state.read_bytes()), 126)
        self.assertTrue(session_env(profile)["POCKETOS_PROFILE_NEW"] == "1")
        profile.initialized()
        for _ in range(5):
            self.assertIsNone(Profile(self.root).login("wrong"))
        profile = Profile(self.root)
        self.assertIn(profile.remaining(), range(58, 61))
        self.assertIsNone(profile.login(password))
        profile.data[DEADLINE:DEADLINE+8] = bytes(8)
        profile.save()
        self.assertEqual(Profile(self.root).login(password), key)
        self.assertFalse(Profile(self.root).needs_setup)
        with profile.disk.open("r+b") as disk:
            disk.seek(512)
            disk.write(b"changed")
        with self.assertRaises(ValueError):
            Profile(self.root)


if __name__ == "__main__":
    unittest.main()
