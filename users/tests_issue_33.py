"""Issue 33: repository hygiene — no duplicate seed scripts, clutter, or secrets."""

import tempfile
from io import StringIO
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

PROJECT_ROOT = Path(settings.BASE_DIR)

SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".ruff_cache",
    ".pytest_cache",
    "staticfiles",
    "node_modules",
}


def _repo_python_files():
    matches = []
    for path in PROJECT_ROOT.rglob("*.py"):
        if any(part in SKIP_DIRS for part in path.relative_to(PROJECT_ROOT).parts):
            continue
        matches.append(path.relative_to(PROJECT_ROOT).as_posix())
    return matches


class RepositoryClutterTests(TestCase):
    def test_only_one_seed_script_in_repository(self):
        seed_files = [
            p for p in _repo_python_files() if Path(p).name == "seed_demo_data.py"
        ]
        self.assertEqual(
            seed_files, ["users/management/commands/seed_demo_data.py"]
        )

    def test_clutter_directories_and_files_are_removed(self):
        clutter_paths = [
            "patches",
            "unused",
            "Progress_19-07-2026.pdf",
            "Store_Hub_Code_Review.pdf",
            "demo_credentials.txt",
            "seed.sh",
            "seed_demo_data.py",
            "merchant_interface/functions.py",
            "Store_Hub.git",
        ]
        for rel in clutter_paths:
            self.assertFalse(
                (PROJECT_ROOT / rel).exists(), f"{rel} should not exist in repo"
            )

    def test_no_tracked_patch_files_anywhere(self):
        patch_files = [
            p.relative_to(PROJECT_ROOT).as_posix()
            for p in PROJECT_ROOT.rglob("*.patch")
            if ".git" not in p.relative_to(PROJECT_ROOT).parts
        ]
        self.assertEqual(patch_files, [])

    def test_gitignore_ignores_credentials_env_and_caches(self):
        gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
        lines = {
            line.strip() for line in gitignore.splitlines() if line.strip()
        }
        self.assertIn("demo_credentials.txt", lines)
        self.assertIn(".env", lines)
        self.assertIn("__pycache__/", lines)
        self.assertIn(".ruff_cache/", lines)
        self.assertIn("staticfiles/", lines)


class SeedCommandHygieneTests(TestCase):
    def test_credentials_written_to_base_dir_and_demo_users_can_log_in(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            with override_settings(BASE_DIR=tmp_path):
                call_command(
                    "seed_demo_data",
                    "--shoppers",
                    "2",
                    "--couriers",
                    "1",
                    stdout=StringIO(),
                    stderr=StringIO(),
                )
                creds_file = tmp_path / "demo_credentials.txt"
                self.assertTrue(creds_file.exists())
                content = creds_file.read_text(encoding="utf-8")
                self.assertIn("LOGIN CREDENTIALS", content)
                self.assertIn("storehub.test", content)
                # Nothing leaked into a cwd-relative path outside BASE_DIR.
                self.assertFalse((PROJECT_ROOT / "demo_credentials.txt").exists())

        # Pre-verified EmailAddress rows mean allauth's mandatory email
        # verification does not lock demo accounts out of logging in.
        response = self.client.post(
            reverse("account_login"),
            {"login": "shopper1@storehub.test", "password": "Shopper123!"},
            follow=True,
        )
        self.assertTrue(response.wsgi_request.user.is_authenticated)
        self.assertRedirects(response, reverse("shopper_interface:home"))

    def test_double_seed_raises_command_error(self):
        from django.core.management import CommandError

        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(BASE_DIR=Path(tmpdir)):
                call_command(
                    "seed_demo_data",
                    "--shoppers",
                    "1",
                    "--couriers",
                    "1",
                    stdout=StringIO(),
                    stderr=StringIO(),
                )
                with self.assertRaises(CommandError):
                    call_command(
                        "seed_demo_data",
                        "--shoppers",
                        "1",
                        "--couriers",
                        "1",
                        stdout=StringIO(),
                        stderr=StringIO(),
                    )
