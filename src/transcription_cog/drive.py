"""Google Drive helpers for transcription-cog.

Thin wrappers around mini_app_polis.google.GoogleAPI that handle the
specific operations this cog needs: reading transcript text, archiving
processed files, and setting aside files that are not lessons.
"""

from __future__ import annotations

from mini_app_polis import logger as log
from mini_app_polis.google import GoogleAPI

LOG = log.get_logger()

DOC_MIME = "application/vnd.google-apps.document"
TXT_MIME = "text/plain"


def read_transcript_text(g: GoogleAPI, file_id: str, mime_type: str) -> str:
    """Read transcript text from a Google Doc or plain .txt file.

    Args:
        g:         Authenticated GoogleAPI instance.
        file_id:   Drive file ID.
        mime_type: MIME type of the file.

    Returns:
        Raw transcript text.

    Raises:
        ValueError: If the MIME type is not supported.
        TypeError:  If the Drive client does not expose a bytes download method.
    """
    if mime_type == DOC_MIME:
        return g.drive.export_google_doc_as_text(file_id)

    if mime_type == TXT_MIME:
        for method_name in (
            "download_bytes",
            "download_file_bytes",
            "download_file_as_bytes",
            "get_file_bytes",
        ):
            if hasattr(g.drive, method_name):
                raw = getattr(g.drive, method_name)(file_id)
                if isinstance(raw, bytes | bytearray):
                    return bytes(raw).decode("utf-8", errors="replace")

        # Raw service fallback
        if hasattr(g.drive, "service"):
            try:
                req = g.drive.service.files().get_media(fileId=file_id)
                data = req.execute()
                if isinstance(data, bytes | bytearray):
                    return bytes(data).decode("utf-8", errors="replace")
            except Exception:
                pass

        raise TypeError(
            "Drive client does not expose a supported bytes download method for text/plain files"
        )

    raise ValueError(f"Unsupported mime type for transcript: {mime_type!r}")


def archive_file(
    g: GoogleAPI, file_id: str, processed_folder_id: str, name: str
) -> None:
    """Move a processed file to the archive folder.

    Per PIPE-005: raw inputs are archived after processing, never deleted.

    Idempotent: if the file is already parented under
    processed_folder_id (i.e. a prior run archived it before a later
    task failed and forced a retry), this is logged and treated as a
    success. Without this guard, retries crash on "file missing from
    source parent" after a partial-failure flow run.

    Args:
        g:                    Authenticated GoogleAPI instance.
        file_id:              Drive file ID to move.
        processed_folder_id:  Destination folder ID.
        name:                 File name (for logging only).
    """
    _move_once(g, file_id, processed_folder_id, name, what="processed file")


def set_aside_file(g: GoogleAPI, file_id: str, folder_id: str, name: str) -> None:
    """Move a file whose name is not a lesson's out of the input folder.

    Unprocessed, and never deleted: the owner renames a lesson there and
    moves it back to the input folder, which processes it. Idempotent in
    the same way as :func:`archive_file`.

    Args:
        g:          Authenticated GoogleAPI instance.
        file_id:    Drive file ID to move.
        folder_id:  The not-a-lesson folder's ID.
        name:       File name (for logging only).
    """
    _move_once(g, file_id, folder_id, name, what="file that is not a lesson")


def _move_once(
    g: GoogleAPI, file_id: str, folder_id: str, name: str, *, what: str
) -> None:
    """Move a file into ``folder_id`` unless it is already there."""
    try:
        meta = g.drive.service.files().get(fileId=file_id, fields="parents").execute()
        current_parents = meta.get("parents", []) or []
    except Exception as exc:
        # Metadata fetch is best-effort — if it fails, fall through
        # and attempt the move. The move itself will surface any real
        # auth/API errors.
        LOG.warning(
            log.with_log_prefix(
                log.LOG_WARNING,
                f"Could not read Drive parents for {name} "
                f"(file_id={file_id}): {exc}. Proceeding with move.",
            )
        )
        current_parents = []

    if folder_id in current_parents:
        LOG.info(
            log.with_log_prefix(
                log.LOG_SUCCESS,
                f"Already moved: {name} "
                f"(file_id={file_id}, parent={folder_id}). "
                "Skipping move.",
            )
        )
        return

    LOG.info(
        log.with_log_prefix(
            log.LOG_SUCCESS,
            f"Moving {what}: {name} → {folder_id}",
        )
    )
    g.drive.move_file(file_id, new_parent_id=folder_id)


def infer_source_type(filename: str) -> str:
    """Infer the transcript source from the filename.

    Returns a SourceType literal string. Falls back to 'unknown'.
    """
    lower = filename.lower()
    if "plaud" in lower:
        return "plaud"
    if "otter" in lower:
        return "otter"
    if "zoom" in lower:
        return "zoom"
    if "meet" in lower:
        return "google_meet"
    return "unknown"
