"""Wraps existing CSV-to-XML converters for use by the FastAPI service."""

import csv
import io
import logging
import os
import sys
import tempfile
from typing import Callable, Optional

# Add the repo root's src/ to the Python path so we can import existing code
_SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.converters.counseling_converter import CounselingConverter
from src.converters.training_converter import TrainingConverter
from src.converters.training_client_converter import TrainingClientConverter
from src.converters.base_converter import EmptyCSVError  # noqa: F401  (re-exported: routes/convert.py imports it from here)
from src.validation_report import ValidationTracker
from src.logging_util import ConversionLogger
from src.data_cleaning import bounded_rows, decode_csv_bytes, encoding_warning, normalize_header
from src.xml_validator import validate_against_xsd
from src.xsd_error_mapping import build_error_details
from src.config import ValidationCategory

from ..core.paths import XSD_MAP, default_schemas_dir
from .cancellation import ConversionCancelledError
from .diff_service import generate_cleaning_diff
from .preview_service import get_expected_columns
from .column_requirements import (
    classify_columns,
    read_header_row,
    RequiredColumnsMissingError,
)


def unreadable_csv_detail(error: Exception) -> str:
    """A user-facing reason for a csv.Error.

    The module's own wording ("field larger than field limit (131072)") reads
    like an internal fault; a cell that long almost always means a quote that
    was opened and never closed, which swallows the rest of the file.
    """
    if "field larger than field limit" in str(error):
        return ("A cell in the CSV is longer than 131,072 characters. This usually means "
                "a quotation mark is opened and never closed; check the row where the "
                "data stops looking right.")
    return f"The CSV could not be read: {error}"


# Type alias mirroring BaseConverter.ProgressCallback so the worker
# service doesn't need to import from src/converters/.
ProgressCallback = Callable[[int, int], None]

# `_log`, not `logger`: run_conversion binds a local `logger` (the
# ConversionLogger handed to the converter) further down.
_log = logging.getLogger(__name__)

# Module-level by design: tests monkeypatch this attribute (see core/paths.py
# for why the default is computed rather than hardcoded).
SCHEMAS_DIR = os.environ.get("SCHEMAS_DIR", default_schemas_dir())

CONVERTER_MAP = {
    "counseling": CounselingConverter,
    "training": TrainingConverter,
    "training-client": TrainingClientConverter,
}


def _sanitize_column_mapping(
    column_mapping: dict[str, str], converter_type: str
) -> dict[str, str]:
    """Drop mapping entries whose TARGET isn't a column the converter expects.

    The training mapping page once auto-suggested renaming a real header to an
    internal snake_case key (e.g. ``{"Class/Event ID": "event_id"}``); such an
    entry renames the source column out from under the converter, which then
    can't find it. A persisted bad mapping would keep breaking a job even after
    the suggestion bug is fixed, so we defensively ignore any entry whose target
    isn't a known expected column. A legitimate alias rename (target IS an
    expected header, e.g. ``{"Partner Organization": "Cosponsor"}``) is kept.
    """
    expected = set(get_expected_columns(converter_type))
    if not expected:
        # No expected-column list for this type; don't second-guess the mapping.
        return dict(column_mapping)
    return {src: dst for src, dst in column_mapping.items() if dst in expected}


def run_conversion(
    csv_path: str,
    xml_path: str,
    converter_type: str,
    column_mapping: dict[str, str] | None = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    on_progress: Optional[ProgressCallback] = None,
    source_encoding: str | None = None,
) -> dict:
    """
    Run a CSV-to-XML conversion using the existing converter logic.

    All paths must be constructed and validated by the calling route.
    Returns a dict with stats, issues, xsd_valid, xsd_errors, xsd_error_details.

    If ``is_cancelled`` is provided, it is polled at each major phase
    boundary. When it returns True, ``ConversionCancelledError`` is raised
    and the partial XML output is discarded. See
    ``apps/worker/app/services/cancellation.py`` for design notes.

    If ``on_progress`` is provided, it is installed as the converter's
    ``progress_callback`` and receives ``(processed, total)`` tuples
    roughly every 25 rows (counseling) or every 5 event groups
    (training). See docs/reviews/UX_REVIEW.md §3.6.

    ``source_encoding`` is how the upload was decoded before its text got
    here, named as ``decode_csv_bytes`` names it; the web sends it, and an
    encoding that needs one gets the same file-level warning the command
    line records. A name it doesn't know records nothing.
    """
    if converter_type not in CONVERTER_MAP:
        raise ValueError(f"Unknown converter type: {converter_type}")

    def _checkpoint() -> None:
        if is_cancelled is not None and is_cancelled():
            raise ConversionCancelledError()

    # Early-exit before any work if the user cancelled before we got here.
    _checkpoint()

    # Apply column mapping if provided (rename CSV columns before conversion)
    actual_csv_path = csv_path
    tmp_mapped = None
    unmatched: dict[str, str] = {}
    staged_encoding = None
    if column_mapping:
        safe_mapping = _sanitize_column_mapping(column_mapping, converter_type)
        # Both sides by normalize_header: the mapping page keys the mapping by
        # the preview's normalized headers, so a raw header "Co-sponsor " was
        # never renamed by {"Co-sponsor": "Cosponsor"} and its column was
        # silently not read.
        by_header = {normalize_header(name): target for name, target in safe_mapping.items()}
        # Decoded as the converter decodes (a BOM dropped, Windows-1252 when
        # it isn't UTF-8): a strict UTF-8 read raised on the first accented
        # name of a file the converter itself reads. The copy is UTF-8.
        with open(csv_path, "rb") as source:
            text, staged_encoding = decode_csv_bytes(source.read())
        # Rows as lists, renaming only the header: a dict per row kept one
        # column of each duplicated header, so the converter never saw the
        # duplicate to report it, and a blank later "Date" erased the first.
        reader = csv.reader(io.StringIO(text))
        header = next(reader, [])
        fieldnames = [by_header.get(normalize_header(name), name) for name in header]
        present = {normalize_header(name) for name in header}
        unmatched = {name: target for name, target in by_header.items() if name not in present}
        # Materialized before opening the writer so a malformed CSV fails
        # before a half-written temp file exists.
        data_rows = list(bounded_rows(reader, len(present)))
        tmp_mapped = tempfile.NamedTemporaryFile(
            suffix=".csv", delete=False, dir=os.path.dirname(csv_path)
        )
        tmp_mapped.close()
        with open(tmp_mapped.name, "w", encoding="utf-8", newline="") as target:
            writer = csv.writer(target)
            writer.writerow(fieldnames)
            writer.writerows(data_rows)
        actual_csv_path = tmp_mapped.name

    _checkpoint()

    # Generate cleaning diff before conversion. Best-effort -- the diff is a
    # review aid, not part of the filing -- but a failure must be visible in
    # the logs, since the results page otherwise just shows "no cleaning
    # changes" for a file that had plenty.
    try:
        diffs = generate_cleaning_diff(actual_csv_path, converter_type)
    except Exception:
        _log.warning("Cleaning diff failed; results will show no cleaning changes", exc_info=True)
        diffs = []

    _checkpoint()

    try:
        # Set up logger and tracker
        # The logging.Logger, as the CLI passes: the ConversionLogger wrapper's
        # error() takes no exc_info, so the converters' per-row error handler
        # raised TypeError and failed the whole job instead of one row.
        logger = ConversionLogger(
            logger_name="WebConverter",
            log_to_file=False,
        ).logger
        tracker = ValidationTracker()
        # The converter reads a UTF-8 copy -- the text the web sent, staged by
        # the route, or the one the mapping wrote -- so it can't tell how the
        # upload had to be decoded. The web says so in source_encoding; a file
        # given to this function directly says so when the mapping decodes it.
        message = encoding_warning(source_encoding or "") or encoding_warning(staged_encoding or "")
        if message:
            tracker.add_issue("file", "warning", ValidationCategory.FILE_ACCESS, "input_file", message)
        for name, target in unmatched.items():
            tracker.add_issue(
                "file", "warning", ValidationCategory.MISSING_FIELD, name,
                f"The column mapping renames '{name}' to '{target}', but the CSV has no '{name}' "
                "column, so nothing was renamed.")

        # CONV-1: validate the (post-mapping) header set before converting. A missing
        # required column hard-fails the job; missing conditional / fabrication-risk
        # columns become warnings so absent source data is never silently defaulted
        # into the federal XML.
        header = read_header_row(actual_csv_path)
        if len(header) != len(set(header)):
            # CONV-2: two columns collapsed to one name after whitespace
            # normalization; only the last is used. Surface it rather than
            # silently dropping a column.
            tracker.add_issue(
                "file",
                "warning",
                ValidationCategory.INVALID_FORMAT,
                "input_file",
                "Two or more columns share the same name after whitespace "
                "normalization; only the last occurrence was used.",
            )
        classification = classify_columns(header, converter_type)
        if classification["missing_required"]:
            raise RequiredColumnsMissingError(
                converter_type, classification["missing_required"]
            )
        for col in classification["missing_warn"]:
            tracker.add_issue(
                "file",
                "warning",
                ValidationCategory.MISSING_FIELD,
                col,
                f"Column '{col}' is absent; dependent values are left blank or "
                f"defaulted rather than taken from the source data.",
            )

        # Run conversion
        converter_cls = CONVERTER_MAP[converter_type]
        converter = converter_cls(logger, tracker)
        # The XSD check below reports a failure no record explains (xsd_errors).
        converter.caller_reports_xsd_errors = True
        if on_progress is not None:
            converter.progress_callback = on_progress
        converter.convert(actual_csv_path, xml_path)

        _checkpoint()

        # Validate against XSD
        xsd_file = os.path.join(SCHEMAS_DIR, XSD_MAP[converter_type])
        xsd_valid = False
        xsd_errors: list[str] = []
        xsd_error_details: list[dict] = []
        if os.path.exists(xml_path) and os.path.exists(xsd_file):
            result = validate_against_xsd(xml_path, xsd_file)
            xsd_valid = result.get("is_valid", False)
            xsd_errors = result.get("errors", [])
            if not xsd_valid and xsd_errors:
                # Feature 2.4: map each raw error string back to the record
                # (row) and CSV column it came from for the fix-it view.
                xsd_error_details = build_error_details(
                    xml_path, xsd_errors, converter_type, converter.record_sources
                )

        _checkpoint()

        tracker_data = tracker.to_dict()
        summary = tracker_data["summary"]

        return {
            "xml_path": xml_path,
            "stats": {
                "total": summary["total_records"],
                "successful": summary["successful_records"],
                "errors": summary["error_count"],
                "warnings": summary["warning_count"],
            },
            "xsd_valid": xsd_valid,
            "xsd_errors": xsd_errors,
            "xsd_error_details": xsd_error_details,
            "issues": tracker_data["issues"],
            "cleaning_diff": diffs,
        }
    finally:
        if tmp_mapped and os.path.exists(tmp_mapped.name):
            os.unlink(tmp_mapped.name)
