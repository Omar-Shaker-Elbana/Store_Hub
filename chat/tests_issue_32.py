"""Issue 32: production static/media serving, clean `check --deploy`, secure
settings defaults, and permission-checked attachment downloads."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from merchant_interface.models import Membership, Niche, Store

from .models import (
    Announcement,
    AnnouncementAttachment,
    DirectConversation,
    DirectMessage,
    DirectMessageAttachment,
)
from .utils import serialize_direct_message

User = get_user_model()

# 1x1 transparent PNG header (enough bytes for a file body).
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class AttachmentDownloadTests(TestCase):
    def setUp(self):
        media_root = tempfile.mkdtemp(prefix="storehub-test-media-")
        self.addCleanup(shutil.rmtree, media_root, ignore_errors=True)
        self.enterContext(override_settings(MEDIA_ROOT=media_root))

        self.alice = self._user("alice32")
        self.bob = self._user("bob32")
        self.carol = self._user("carol32")  # merchant elsewhere, not in convo

        self.niche = Niche.objects.create(name="Chat32 Niche")
        self.store = Store.objects.create(name="Chat32 Store", niche=self.niche)
        other_store = Store.objects.create(name="Other32 Store", niche=self.niche)
        self.alice_membership = Membership.objects.create(
            user=self.alice, store=self.store, role="owner", wage_type="percentage", wage=10
        )
        self.bob_membership = Membership.objects.create(
            user=self.bob, store=self.store, role="helper", wage_type="percentage", wage=10
        )
        Membership.objects.create(
            user=self.carol, store=other_store, role="owner", wage_type="percentage", wage=10
        )

        self.convo, _ = DirectConversation.objects.get_or_create_between(
            self.alice, self.bob
        )
        self.message = DirectMessage.objects.create(
            conversation=self.convo, sender=self.alice, content="private file"
        )
        self.attachment = DirectMessageAttachment.objects.create(
            message=self.message,
            file=SimpleUploadedFile("secret.pdf", b"secret pdf bytes", content_type="application/pdf"),
            original_filename="secret.pdf",
            content_type="application/pdf",
            size=len(b"secret pdf bytes"),
        )
        self.image = DirectMessageAttachment.objects.create(
            message=self.message,
            file=SimpleUploadedFile("pic.png", PNG_BYTES, content_type="image/png"),
            original_filename="pic.png",
            content_type="image/png",
            size=len(PNG_BYTES),
        )

        self.announcement = Announcement.objects.create(
            store=self.store, author=self.alice, content="store notice"
        )
        self.ann_attachment = AnnouncementAttachment.objects.create(
            announcement=self.announcement,
            file=SimpleUploadedFile("notice.txt", b"announcement bytes", content_type="text/plain"),
            original_filename="notice.txt",
            content_type="text/plain",
            size=len(b"announcement bytes"),
        )

    def _user(self, username):
        return User.objects.create_user(
            username=username, email=f"{username}@example.com", password="pass12345"
        )

    def test_participants_can_download_direct_attachment(self):
        for user in (self.alice, self.bob):
            self.client.force_login(user)
            response = self.client.get(self.attachment.download_url)
            self.assertEqual(response.status_code, 200)
            body = b"".join(response.streaming_content)
            self.assertEqual(body, b"secret pdf bytes")
            self.assertIn("secret.pdf", response["Content-Disposition"])
            self.assertIn("attachment", response["Content-Disposition"])
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_images_stream_inline_for_participants(self):
        self.client.force_login(self.bob)
        response = self.client.get(self.image.download_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("inline", response["Content-Disposition"])
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(b"".join(response.streaming_content), PNG_BYTES)

    def test_non_participant_gets_403_html_and_json(self):
        self.client.force_login(self.carol)
        url = self.attachment.download_url
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(b"secret pdf bytes", response.content)

        json_response = self.client.get(url, HTTP_ACCEPT="application/json")
        self.assertEqual(json_response.status_code, 403)
        self.assertIn("error", json_response.json())

    def test_anonymous_cannot_download_attachments(self):
        response = self.client.get(self.attachment.download_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.url)

        ann_response = self.client.get(self.ann_attachment.download_url)
        self.assertEqual(ann_response.status_code, 302)

    def test_participants_still_download_old_attachments_after_relationship_ends(self):
        # Issue 22: sending stops when membership ends, old messages stay readable.
        self.bob_membership.is_active = False
        self.bob_membership.save(update_fields=["is_active"])

        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(self.attachment.download_url).status_code, 200)
        detail = self.client.get(
            reverse("chat:conversation_detail", args=[self.convo.id])
        )
        self.assertEqual(detail.status_code, 200)

        denied_send = self.client.post(
            reverse("chat:send_direct_attachment", args=[self.convo.id]),
            {"content": "should fail"},
        )
        self.assertEqual(denied_send.status_code, 403)

    def test_active_store_members_can_download_announcement_attachments(self):
        for user in (self.alice, self.bob):
            self.client.force_login(user)
            response = self.client.get(self.ann_attachment.download_url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"".join(response.streaming_content), b"announcement bytes")

    def test_non_members_and_inactive_members_cannot_download_announcement_files(self):
        self.client.force_login(self.carol)
        url = self.ann_attachment.download_url
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(
            self.client.get(url, HTTP_ACCEPT="application/json").status_code, 403
        )

        self.bob_membership.is_active = False
        self.bob_membership.save(update_fields=["is_active"])
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_raw_media_urls_for_chat_files_are_refused_even_to_participants(self):
        with override_settings(DEBUG=False):
            self.client.force_login(self.alice)
            for att in (self.attachment, self.image, self.ann_attachment):
                raw_url = settings.MEDIA_URL + att.file.name
                response = self.client.get(raw_url)
                self.assertEqual(response.status_code, 403)

            self.client.logout()
            self.assertEqual(
                self.client.get(settings.MEDIA_URL + self.attachment.file.name).status_code,
                403,
            )

    def test_templates_and_websocket_payload_use_download_urls_not_raw_media(self):
        self.client.force_login(self.alice)
        detail = self.client.get(
            reverse("chat:conversation_detail", args=[self.convo.id])
        ).content.decode()
        self.assertIn(self.attachment.download_url, detail)
        self.assertNotIn("/media/chat/", detail)

        ann_page = self.client.get(
            reverse("chat:store_announcements", args=[self.store.id])
        ).content.decode()
        self.assertIn(self.ann_attachment.download_url, ann_page)
        self.assertNotIn("/media/chat/", ann_page)

        payload = serialize_direct_message(self.message)
        urls = {item["url"] for item in payload["attachments"]}
        self.assertEqual(
            urls, {self.attachment.download_url, self.image.download_url}
        )
        self.assertTrue(all(not u.startswith("/media/") for u in urls))

    def test_missing_file_returns_404_for_allowed_user(self):
        self.attachment.file.delete(save=False)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(self.attachment.download_url).status_code, 404)

    def test_post_announcement_and_send_attachment_flows_produce_private_urls(self):
        with override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}):
            self.client.force_login(self.alice)
            res = self.client.post(
                reverse("chat:send_direct_attachment", args=[self.convo.id]),
                {
                    "content": "via view",
                    "file": SimpleUploadedFile("view.txt", b"view body", content_type="text/plain"),
                },
            )
            self.assertEqual(res.status_code, 200)
            urls = res.json()["message"]["attachments"]
            self.assertEqual(len(urls), 1)
            self.assertTrue(urls[0]["url"].startswith("/chat/attachments/message/"))

            ann_res = self.client.post(
                reverse("chat:post_announcement", args=[self.store.id]),
                {
                    "content": "with file",
                    "files": SimpleUploadedFile("a.txt", b"abc", content_type="text/plain"),
                },
            )
            self.assertEqual(ann_res.status_code, 302)
            self.client.force_login(self.bob)
            ann_page = self.client.get(
                reverse("chat:store_announcements", args=[self.store.id])
            ).content.decode()
            self.assertNotIn("/media/chat/", ann_page)


class ProductionMediaAndStaticTests(TestCase):
    def setUp(self):
        media_root = tempfile.mkdtemp(prefix="storehub-test-prod-media-")
        static_root = tempfile.mkdtemp(prefix="storehub-test-prod-static-")
        self.addCleanup(shutil.rmtree, media_root, ignore_errors=True)
        self.addCleanup(shutil.rmtree, static_root, ignore_errors=True)
        self.media_root = Path(media_root)
        self.static_root = Path(static_root)

    def test_public_media_is_served_when_debug_is_false(self):
        public_dir = self.media_root / "products"
        public_dir.mkdir(parents=True)
        (public_dir / "sample.txt").write_bytes(b"public product image data")

        with override_settings(DEBUG=False, MEDIA_ROOT=str(self.media_root)):
            response = self.client.get("/media/products/sample.txt")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"".join(response.streaming_content), b"public product image data")

            # Missing public file -> 404, not 500.
            self.assertEqual(self.client.get("/media/products/missing.txt").status_code, 404)

    def test_media_path_traversal_is_refused(self):
        with override_settings(DEBUG=False, MEDIA_ROOT=str(self.media_root)):
            response = self.client.get("/media/..%2f..%2fmanage.py")
            self.assertIn(response.status_code, (403, 404))

    def test_collectstatic_and_whitenoise_serve_static_with_debug_false(self):
        with override_settings(
            DEBUG=False,
            STATIC_ROOT=str(self.static_root),
            ALLOWED_HOSTS=["testserver"],
        ):
            call_command("collectstatic", "--noinput", verbosity=0)
            expected = self.static_root / "users" / "style" / "auth_forms.css"
            self.assertTrue(expected.exists(), "collectstatic did not write expected CSS")

            client = Client()
            response = client.get("/static/users/style/auth_forms.css")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(len(b"".join(response.streaming_content)) > 0)


class DeployCheckAndSecuritySettingsTests(TestCase):
    def _env(self):
        env = os.environ.copy()
        env.update(
            {
                "SECRET_KEY": "prod-check-9f8e7d6c5b4a39281706f5e4d3c2b1a0987654ZYWVUTSRQPONMLKJ",
                "DEBUG": "False",
                "ALLOWED_HOSTS": "storehub.example.com",
                "SECURE_SSL_REDIRECT": "True",
                "SESSION_COOKIE_SECURE": "True",
                "CSRF_COOKIE_SECURE": "True",
                "SECURE_HSTS_SECONDS": "31536000",
            }
        )
        return env

    def test_manage_py_check_deploy_is_clean(self):
        result = subprocess.run(
            [sys.executable, "manage.py", "check", "--deploy"],
            cwd=settings.BASE_DIR,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("System check identified no issues", result.stdout + result.stderr)

    def test_security_settings_default_on_outside_test_runner(self):
        env = self._env()
        # Remove explicit overrides so defaults themselves are exercised.
        for key in (
            "SECURE_SSL_REDIRECT",
            "SESSION_COOKIE_SECURE",
            "CSRF_COOKIE_SECURE",
            "SECURE_HSTS_SECONDS",
        ):
            env.pop(key, None)
        code = (
            "import os, django; "
            "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'Online_Store.settings'); "
            "django.setup(); "
            "from django.conf import settings as s; "
            "print(s.SECURE_SSL_REDIRECT, s.SESSION_COOKIE_SECURE, s.CSRF_COOKIE_SECURE, s.SECURE_HSTS_SECONDS)"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=settings.BASE_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("True True True 31536000", result.stdout)
