"""
Logging utility for CSV to XML conversion.
This module provides configurable logging functionality for the conversion process.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
import re
from datetime import datetime

# Imported both as ``src.logging_util`` (package) and standalone ``logging_util``
# (fix_sba_xml / xml_validator add src/ to sys.path), so resolve path_safety both ways.
try:
    from .path_safety import output_base, resolve_within
except ImportError:  # pragma: no cover - exercised only under standalone import
    from path_safety import output_base, resolve_within


class SingleLineFormatter(logging.Formatter):
    """A Formatter whose records can't be forged by what they quote (CWE-117).

    Messages quote CSV cells, and a cell may hold line breaks: a Class/Event ID
    of "EV1", a newline, then a made-up record was logged as two records, the
    second indistinguishable from a real one. Control characters are written
    escaped, and a traceback, which ends with the exception's own message, is
    indented so that none of its lines can pass for a record.
    """

    def _escape(self, text: str) -> str:
        # Everything that ends a line or drives a terminal, tab aside: the C0
        # and C1 control characters, DEL, and Unicode's two line separators.
        return re.sub(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]",
                      lambda m: m.group().encode("unicode_escape").decode("ascii"), text)

    def formatMessage(self, record: logging.LogRecord) -> str:
        return self._escape(super().formatMessage(record))

    def formatException(self, ei) -> str:
        return "\n".join(f"  {self._escape(line)}" for line in super().formatException(ei).split("\n"))


class ConversionLogger:
    """Handles logging for the CSV to XML conversion process and other utilities."""
    
    def __init__(self,
                 logger_name="conversion_logger",
                 log_level=logging.INFO,
                 log_to_file=True,
                 log_dir="logs",
                 log_file_path=None,
                 max_bytes=10 * 1024 * 1024,
                 backup_count=5,
                 console_format='%(levelname)s: %(message)s',
                 file_format='%(asctime)s - %(name)s - %(levelname)s - %(message)s') -> None:
        """
        Initialize the logger.
        
        Args:
            logger_name: Name for the logger instance.
            log_level: The logging level (e.g., logging.INFO, logging.DEBUG).
            log_to_file: Whether to save logs to a file.
            log_dir: Directory to store log files if log_file_path is not specified.
            log_file_path: Specific path for the log file. Overrides log_dir and timestamped name.
            max_bytes: Max size in bytes of a log file before it rotates (default 10 MB).
            backup_count: Number of rotated log files to keep (default 5).
            console_format: Format string for console handler.
            file_format: Format string for file handler.
        """
        self.logger = logging.getLogger(logger_name)
        self.logger.setLevel(log_level)
        self.logger.handlers = []  # Clear existing handlers to avoid duplicates
        
        # Add console handler
        console_handler = logging.StreamHandler()
        console_handler.setLevel(log_level)
        console_formatter = SingleLineFormatter(console_format)
        console_handler.setFormatter(console_formatter)
        self.logger.addHandler(console_handler)
        
        # Determine if file logging is active
        effective_log_to_file = log_to_file or (log_file_path is not None)

        if effective_log_to_file:
            # Confine the log file within the allowed base (CWE-22): a stray
            # --log-dir / log_file_path can't write outside SBA_OUTPUT_BASE.
            base = output_base()
            actual_log_file_path = log_file_path
            if actual_log_file_path:
                actual_log_file_path = resolve_within(base, actual_log_file_path)
                # Ensure directory for the specified log_file_path exists
                log_file_dir = os.path.dirname(actual_log_file_path)
                if log_file_dir and not os.path.exists(log_file_dir):
                    os.makedirs(log_file_dir)
            else:
                # Use log_dir and generate timestamped name
                log_dir = resolve_within(base, log_dir)
                if not os.path.exists(log_dir):
                    os.makedirs(log_dir)
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                actual_log_file_path = resolve_within(log_dir, f"{logger_name}_{timestamp}.log")
            
            # Rotate so a long-running CLI doesn't grow the log file unbounded
            # (QUAL-5): cap each file at max_bytes and keep backup_count old files.
            file_handler = RotatingFileHandler(
                actual_log_file_path, maxBytes=max_bytes, backupCount=backup_count
            )
            file_handler.setLevel(log_level)
            file_formatter = SingleLineFormatter(file_format)
            file_handler.setFormatter(file_formatter)
            self.logger.addHandler(file_handler)
            
            self.logger.info(f"Logging to file: {actual_log_file_path}")
    
    def info(self, message: str) -> None:
        """Log an info message."""
        self.logger.info(message)
    
    def warning(self, message: str, record_id: str | None = None) -> None:
        """
        Log a warning message.
        
        Args:
            message: The warning message
            record_id: Optional ID to identify the record with the issue
        """
        if record_id:
            self.logger.warning(f"[Record {record_id}] {message}")
        else:
            self.logger.warning(message)
    
    def error(self, message: str, record_id: str | None = None) -> None:
        """
        Log an error message.
        
        Args:
            message: The error message
            record_id: Optional ID to identify the record with the issue
        """
        if record_id:
            self.logger.error(f"[Record {record_id}] {message}")
        else:
            self.logger.error(message)
    
    def debug(self, message: str) -> None:
        """Log a debug message."""
        self.logger.debug(message)

# No module-level logger instance here on purpose. There used to be one, and
# merely importing this module therefore ran ConversionLogger.__init__, which
# does `self.logger.handlers = []` -- i.e. importing a utility module mutated
# global logging state as a side effect. Nothing imported it (every caller
# constructs its own ConversionLogger), so it was pure side effect.
