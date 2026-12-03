from __future__ import annotations

from pathlib import Path
from typing import Any

from django.core.exceptions import ValidationError

from apps.accounts.models import SystemPolicy

ALLOWED_SUPPORTING_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".pdf"}
ALLOWED_CONTENT_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "application/pdf",
}


def validate_supporting_file(uploaded_file: Any) -> Any:
    """
    Validates optional supporting photos/PDFs across Lost & Found and Facility modules
    (SRS Section 18 File Handling: allowed extensions + configurable max MB, default 5 MB).
    """
    if uploaded_file is None:
        return None

    ext = Path(getattr(uploaded_file, "name", "")).suffix.lower()
    if ext not in ALLOWED_SUPPORTING_EXTENSIONS:
        allowed_str = ", ".join(sorted(ALLOWED_SUPPORTING_EXTENSIONS))
        raise ValidationError(
            f"Unsupported file type '{ext or 'unknown'}'. Allowed formats: {allowed_str}."
        )

    content_type = getattr(uploaded_file, "content_type", "")
    if content_type and content_type.lower() not in ALLOWED_CONTENT_TYPES:
        raise ValidationError(
            f"Invalid file MIME type '{content_type}'. Upload a valid JPG, PNG, WEBP, or PDF."
        )

    try:
        max_mb = SystemPolicy.get_active().max_attachment_mb
    except Exception:
        max_mb = 5

    max_bytes = int(max_mb) * 1024 * 1024
    file_size = getattr(uploaded_file, "size", 0) or 0
    if file_size > max_bytes:
        raise ValidationError(
            f"Attachment exceeds the maximum allowed size of {max_mb} MB."
        )
    if file_size <= 0:
        raise ValidationError("Uploaded file cannot be empty.")

    return uploaded_file
