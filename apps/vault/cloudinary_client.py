"""Backend-only Cloudinary configuration, upload, destroy, and 5-minute signed URL helpers."""

import os
import time
import uuid

import cloudinary
import cloudinary.uploader
import cloudinary.utils
from django.conf import settings

from config.logging_utils import redact_secrets


class CloudinaryConfigError(RuntimeError):
    """Raised when CLOUDINARY_URL is absent or malformed."""


class CloudinaryOperationError(RuntimeError):
    """Raised when a remote Cloudinary upload or delete fails."""


def get_cloudinary_url():
    return (getattr(settings, 'CLOUDINARY_URL', '') or os.getenv('CLOUDINARY_URL', '')).strip()


def is_cloudinary_configured():
    raw = get_cloudinary_url()
    return raw.lower().startswith('cloudinary://') and '@' in raw and ':' in raw.split('@', 1)[0]


def configure_cloudinary():
    """Configure Cloudinary strictly in backend memory from CLOUDINARY_URL."""
    raw = get_cloudinary_url()
    if not is_cloudinary_configured():
        raise CloudinaryConfigError(
            "Cloudinary storage is not configured. Add a valid CLOUDINARY_URL in environment settings."
        )
    cloudinary.config(cloudinary_url=raw, secure=True)


def generate_opaque_public_id(file_extension, resource_type):
    """
    Generate an opaque random UUID public ID containing zero user PII or filenames.
    Cloudinary raw assets require the file extension inside public_id.
    """
    token = f"vault/{uuid.uuid4().hex}/{uuid.uuid4().hex}"
    if resource_type == 'raw' and file_extension:
        return f"{token}.{file_extension.lower().lstrip('.')}"
    return token


def upload_authenticated_asset(file_obj, public_id, resource_type):
    """Upload binary stream to Cloudinary using type='authenticated'."""
    configure_cloudinary()
    if hasattr(file_obj, 'seek'):
        file_obj.seek(0)
    try:
        return cloudinary.uploader.upload(
            file_obj,
            public_id=public_id,
            resource_type=resource_type,
            type='authenticated',
            overwrite=False,
            unique_filename=False,
            use_filename=False,
            timeout=30,
        )
    except Exception as exc:
        raise CloudinaryOperationError(redact_secrets(str(exc)) or "Cloudinary upload failed.") from exc


def destroy_authenticated_asset(public_id, resource_type, delivery_type='authenticated'):
    """
    Destroy an authenticated Cloudinary asset and return True if removed or already absent.
    Raises CloudinaryOperationError on transient/API errors so queue retries preserve tracking.
    """
    configure_cloudinary()
    try:
        resp = cloudinary.uploader.destroy(
            public_id,
            resource_type=resource_type,
            type=delivery_type,
            invalidate=True,
            timeout=20,
        )
    except Exception as exc:
        raise CloudinaryOperationError(redact_secrets(str(exc)) or "Cloudinary delete failed.") from exc

    result = (resp or {}).get('result', '') if isinstance(resp, dict) else ''
    if result in ('ok', 'not found'):
        return True
    raise CloudinaryOperationError(f"Unexpected Cloudinary destroy response: {result or 'empty'}")


def generate_signed_delivery_url(doc, attachment=False, ttl_seconds=None):
    """
    Generate an explicitly expiring (max 5-minute) private download/preview URL.
    Never exposes credentials and forces attachment=True for download-only document types.
    """
    configure_cloudinary()
    max_ttl = int(getattr(settings, 'VAULT_SIGNED_URL_TTL_SECONDS', 300) or 300)
    requested_ttl = max_ttl if ttl_seconds is None else int(ttl_seconds)
    ttl = max(1, min(300, max_ttl, requested_ttl))
    expires_at = int(time.time()) + ttl

    force_attachment = True if doc.is_download_only else bool(attachment)
    fmt = '' if doc.cloudinary_resource_type == 'raw' else (doc.cloudinary_format or doc.file_extension)

    return cloudinary.utils.private_download_url(
        doc.cloudinary_public_id,
        fmt,
        resource_type=doc.cloudinary_resource_type,
        type=doc.cloudinary_delivery_type,
        expires_at=expires_at,
        attachment=force_attachment,
    )
