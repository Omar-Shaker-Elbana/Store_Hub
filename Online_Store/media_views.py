"""Production-capable media serving (32).

Public uploads (product/store pictures, profile avatars) are served from
MEDIA_ROOT under MEDIA_URL in both development and production. Chat
attachments are *never* served from the public /media/ route — they live under
the chat/ prefixes and are only downloadable through the permission-checked
views in `chat/views.py` (32).
"""

import posixpath

from django.conf import settings
from django.http import HttpResponseForbidden
from django.views.static import serve

# Attachment folders stored beneath MEDIA_ROOT that require an access check.
PROTECTED_MEDIA_PREFIXES = ("chat/direct/", "chat/announcements/")


def serve_media(request, path):
    clean_path = posixpath.normpath((path or "").replace("\\", "/")).lstrip("/")
    if clean_path.startswith("..") or any(
        clean_path.startswith(prefix) for prefix in PROTECTED_MEDIA_PREFIXES
    ):
        return HttpResponseForbidden(
            "This file is private. Open it from the conversation or announcement."
        )
    return serve(request, clean_path, document_root=settings.MEDIA_ROOT)
