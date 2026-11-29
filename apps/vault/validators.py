"""Strict file upload validation: size limits, extension allowlist, MIME checks, and magic bytes."""

import io
import os
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from PIL import Image, UnidentifiedImageError

OLE2_MAGIC = b'\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1'

BLOCKED_EXTENSIONS = frozenset({
    'exe', 'dll', 'bat', 'cmd', 'com', 'scr', 'pif', 'ps1', 'psm1', 'sh', 'bash', 'zsh',
    'js', 'mjs', 'cjs', 'ts', 'jsx', 'tsx', 'html', 'htm', 'xhtml', 'shtml',
    'svg', 'svgz', 'xml', 'xsl', 'php', 'py', 'pl', 'rb', 'jar', 'msi',
    'vbs', 'vbe', 'ws', 'wsf', 'jse', 'cpl', 'hta', 'reg', 'lnk', 'url', 'zip',
})

DANGEROUS_CLAIMED_MIMES = frozenset({
    'text/html', 'application/xhtml+xml', 'image/svg+xml', 'text/javascript',
    'application/javascript', 'application/x-javascript', 'application/x-msdownload',
    'application/x-executable', 'application/x-sh', 'application/x-bat',
})


@dataclass(frozen=True)
class FileFormatSpec:
    extension: str
    canonical_mime: str
    accepted_mimes: frozenset
    resource_type: str
    cloudinary_format: str
    previewable: bool
    category: str
    kind: str  # 'image', 'pdf', 'ooxml', 'ole2', 'text'
    ooxml_marker: str = ''
    pillow_format: str = ''


FILE_FORMAT_SPECS = {
    'jpg': FileFormatSpec('jpg', 'image/jpeg', frozenset({'image/jpeg', 'image/jpg', 'image/pjpeg'}), 'image', 'jpg', True, 'image', 'image', pillow_format='JPEG'),
    'jpeg': FileFormatSpec('jpeg', 'image/jpeg', frozenset({'image/jpeg', 'image/jpg', 'image/pjpeg'}), 'image', 'jpg', True, 'image', 'image', pillow_format='JPEG'),
    'png': FileFormatSpec('png', 'image/png', frozenset({'image/png'}), 'image', 'png', True, 'image', 'image', pillow_format='PNG'),
    'webp': FileFormatSpec('webp', 'image/webp', frozenset({'image/webp'}), 'image', 'webp', True, 'image', 'image', pillow_format='WEBP'),
    'gif': FileFormatSpec('gif', 'image/gif', frozenset({'image/gif'}), 'image', 'gif', True, 'image', 'image', pillow_format='GIF'),
    'pdf': FileFormatSpec('pdf', 'application/pdf', frozenset({'application/pdf', 'application/x-pdf'}), 'image', 'pdf', True, 'pdf', 'pdf'),
    'docx': FileFormatSpec('docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', frozenset({'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'application/zip'}), 'raw', '', False, 'document', 'ooxml', ooxml_marker='word/document.xml'),
    'xlsx': FileFormatSpec('xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', frozenset({'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'application/zip'}), 'raw', '', False, 'document', 'ooxml', ooxml_marker='xl/workbook.xml'),
    'pptx': FileFormatSpec('pptx', 'application/vnd.openxmlformats-officedocument.presentationml.presentation', frozenset({'application/vnd.openxmlformats-officedocument.presentationml.presentation', 'application/zip'}), 'raw', '', False, 'document', 'ooxml', ooxml_marker='ppt/presentation.xml'),
    'doc': FileFormatSpec('doc', 'application/msword', frozenset({'application/msword', 'application/x-msword'}), 'raw', '', False, 'document', 'ole2'),
    'xls': FileFormatSpec('xls', 'application/vnd.ms-excel', frozenset({'application/vnd.ms-excel', 'application/msexcel'}), 'raw', '', False, 'document', 'ole2'),
    'ppt': FileFormatSpec('ppt', 'application/vnd.ms-powerpoint', frozenset({'application/vnd.ms-powerpoint'}), 'raw', '', False, 'document', 'ole2'),
    'txt': FileFormatSpec('txt', 'text/plain', frozenset({'text/plain'}), 'raw', '', False, 'document', 'text'),
    'csv': FileFormatSpec('csv', 'text/csv', frozenset({'text/csv', 'application/csv', 'text/plain', 'application/vnd.ms-excel'}), 'raw', '', False, 'document', 'text'),
}

PREVIEWABLE_EXTENSIONS = frozenset(ext for ext, spec in FILE_FORMAT_SPECS.items() if spec.previewable)


def get_max_file_size_bytes():
    return int(getattr(settings, 'VAULT_MAX_FILE_SIZE_BYTES', 25 * 1024 * 1024))


def sanitize_filename(raw_name):
    """Strip path segments and unsafe control characters from an uploaded filename."""
    cleaned = str(raw_name or '').replace('\\', '/').split('/')[-1]
    cleaned = re.sub(r'[\x00-\x1f\x7f]+', '', cleaned).strip()
    cleaned = cleaned.lstrip('.')
    if not cleaned or cleaned in ('.', '..'):
        raise ValidationError(_("A valid filename with an allowed extension is required."))
    if len(cleaned) > 255:
        stem, ext = os.path.splitext(cleaned)
        cleaned = f"{stem[:max(1, 255 - len(ext))]}{ext}"
    return cleaned


def _validate_claimed_mime(spec, claimed_mime):
    mime = (claimed_mime or '').split(';', 1)[0].strip().lower()
    if not mime or mime == 'application/octet-stream':
        return
    if mime in DANGEROUS_CLAIMED_MIMES:
        raise ValidationError(_("Claimed MIME type '%(mime)s' is not permitted.") % {'mime': mime})
    if mime not in spec.accepted_mimes:
        raise ValidationError(
            _("File content type '%(mime)s' does not match '.%(ext)s'.") % {
                'mime': mime, 'ext': spec.extension,
            }
        )


def _validate_image_bytes(raw_bytes, spec):
    max_pixels = int(getattr(settings, 'VAULT_MAX_IMAGE_PIXELS', 40_000_000))
    prev_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            if (img.format or '').upper() != spec.pillow_format:
                raise ValidationError(
                    _("Image signature does not match extension '.%(ext)s'.") % {'ext': spec.extension}
                )
            width, height = img.size
            if width <= 0 or height <= 0 or (width * height) > max_pixels:
                raise ValidationError(_("Image dimensions exceed maximum safe resolution limits."))
            img.verify()

        with Image.open(io.BytesIO(raw_bytes)) as img_load:
            img_load.load()
    except ValidationError:
        raise
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise ValidationError(_("Uploaded image could not be safely decoded or is corrupted.")) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_limit


_PDF_HEADER_RE = re.compile(rb'^%PDF-(?:1\.[0-7]|2\.0)')
_PDF_OBJ_RE = re.compile(rb'\b\d+\s+\d+\s+obj\b')


def _validate_pdf_bytes(raw_bytes):
    leading = raw_bytes[:1024].lstrip(b' \t\r\n\xef\xbb\xbf')
    if not _PDF_HEADER_RE.match(leading):
        raise ValidationError(_("Invalid PDF header signature."))
    if not _PDF_OBJ_RE.search(raw_bytes) or b'endobj' not in raw_bytes:
        raise ValidationError(_("Uploaded PDF lacks valid object structure."))
    tail = raw_bytes[-2048:]
    if b'startxref' not in tail or b'%%EOF' not in tail:
        raise ValidationError(_("Uploaded PDF is truncated or missing EOF trailer."))


def _validate_ooxml_bytes(raw_bytes, spec):
    if not raw_bytes.startswith(b'PK\x03\x04'):
        raise ValidationError(_("Invalid Office OOXML archive header for '.%(ext)s'.") % {'ext': spec.extension})
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            names = set(zf.namelist())
            if spec.ooxml_marker not in names:
                raise ValidationError(
                    _("Uploaded archive is missing required '.%(ext)s' document structure.") % {'ext': spec.extension}
                )
    except ValidationError:
        raise
    except zipfile.BadZipFile as exc:
        raise ValidationError(_("Uploaded Office document is corrupted.")) from exc


def _validate_ole2_bytes(raw_bytes, spec):
    if not raw_bytes.startswith(OLE2_MAGIC):
        raise ValidationError(_("Invalid legacy Office header for '.%(ext)s'.") % {'ext': spec.extension})


def _validate_text_bytes(raw_bytes):
    if b'\x00' in raw_bytes:
        raise ValidationError(_("Binary NUL bytes are not allowed in text/CSV documents."))
    try:
        decoded = raw_bytes.decode('utf-8')
    except UnicodeDecodeError:
        try:
            decoded = raw_bytes.decode('cp1252')
        except UnicodeDecodeError as exc:
            raise ValidationError(_("Text file contains unsupported non-text byte encoding.")) from exc
    lower_sample = decoded.lstrip()[:512].lower()
    if lower_sample.startswith(('<!doctype html', '<html', '<script', '<svg')):
        raise ValidationError(_("HTML or SVG markup masquerading as plain text is not permitted."))


def validate_uploaded_document(uploaded_file):
    """
    Validate file size, name, allowlisted extension, claimed MIME, and real binary signature.
    Returns normalized metadata dict and leaves uploaded_file rewound to offset 0.
    """
    if uploaded_file is None:
        raise ValidationError(_("No file was supplied."))

    max_size = get_max_file_size_bytes()
    declared_size = getattr(uploaded_file, 'size', None)
    if declared_size is not None and declared_size > max_size:
        raise ValidationError(
            _("File size exceeds maximum allowed limit of %(mb).1f MB.") % {'mb': max_size / (1024 * 1024)}
        )
    if declared_size == 0:
        raise ValidationError(_("Empty (0-byte) files cannot be uploaded."))

    clean_name = sanitize_filename(getattr(uploaded_file, 'name', ''))
    ext = Path(clean_name).suffix.lower().lstrip('.')
    if not ext or ext in BLOCKED_EXTENSIONS or ext not in FILE_FORMAT_SPECS:
        raise ValidationError(
            _("File type '.%(ext)s' is not allowed in the Document Vault.") % {'ext': ext or 'unknown'}
        )

    spec = FILE_FORMAT_SPECS[ext]
    _validate_claimed_mime(spec, getattr(uploaded_file, 'content_type', ''))

    if hasattr(uploaded_file, 'seek'):
        uploaded_file.seek(0)
    raw_bytes = uploaded_file.read(max_size + 1)
    if hasattr(uploaded_file, 'seek'):
        uploaded_file.seek(0)

    actual_size = len(raw_bytes)
    if actual_size == 0:
        raise ValidationError(_("Empty (0-byte) files cannot be uploaded."))
    if actual_size > max_size:
        raise ValidationError(
            _("File size exceeds maximum allowed limit of %(mb).1f MB.") % {'mb': max_size / (1024 * 1024)}
        )

    if spec.kind == 'image':
        _validate_image_bytes(raw_bytes, spec)
    elif spec.kind == 'pdf':
        _validate_pdf_bytes(raw_bytes)
    elif spec.kind == 'ooxml':
        _validate_ooxml_bytes(raw_bytes, spec)
    elif spec.kind == 'ole2':
        _validate_ole2_bytes(raw_bytes, spec)
    elif spec.kind == 'text':
        _validate_text_bytes(raw_bytes)

    return {
        'original_filename': clean_name,
        'display_name': clean_name,
        'file_extension': spec.extension,
        'mime_type': spec.canonical_mime,
        'file_size_bytes': actual_size,
        'resource_type': spec.resource_type,
        'cloudinary_format': spec.cloudinary_format,
        'previewable': spec.previewable,
        'category': spec.category,
    }
