"""
Enhanced data cleaning and formatting utilities for Salesforce CSV to XML conversion.
This module contains functions for cleaning and standardizing Salesforce data formats.
"""

from __future__ import annotations

import codecs
import csv
import logging
import math
import re
import unicodedata
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from .config import (
    CounselingConfig,
    DATE_INPUT_FORMATS as DEFAULT_DATE_FORMATS,
    DEMOGRAPHIC_GENDER_KEYWORDS,
    MULTI_VALUE_DELIMITER,
    RACE_KEYWORDS,
    RACE_XSD_CODES,
)

_logger = logging.getLogger(__name__)

UNITED_STATES = "United States"
UNITED_KINGDOM = "United Kingdom"

# Named constants for magic numbers
PHONE_NUMBER_DIGITS = 10
PHONE_WITH_COUNTRY_CODE_DIGITS = 11
PERCENTAGE_MIN = 0
PERCENTAGE_MAX = 100
# Largest power of ten clean_numeric reads (see there). Far beyond any facet in
# SBA's schemas, so a number merely too large for its field ('1E+40') reaches
# the schema guard and is reported as over the maximum; a thousand digits is
# still cheap to write out.
NUMERIC_MAX_EXPONENT = 1000


def is_empty(value: Any) -> bool:
    """Check if a value is empty, None, or NaN."""
    if not value:
        return True
    s = str(value).strip()
    return s == "" or s.lower() == "nan"


# What Excel (and Google Sheets) write in a cell whose formula failed: a
# VLOOKUP that found nothing, a deleted reference. Not a value -- "#N/A" in the
# Class/Event ID column was filed as an event called "#N/A".
EXCEL_ERROR_VALUES = frozenset({
    "#N/A", "#VALUE!", "#REF!", "#NAME?", "#DIV/0!", "#NULL!", "#NUM!",
    "#SPILL!", "#CALC!", "#ERROR!",
})

# What a decoder reads bytes that aren't text as.
REPLACEMENT_CHARACTER = "\ufffd"

# Characters nobody sees: controls (Cc), format characters (Cf -- the
# zero-width space, a BOM, direction marks, the word joiner) and the halves of
# a damaged UTF-16 character (Cs). str.strip() keeps all of them, so a cell of
# nothing else was read as filled in.
_INVISIBLE_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})


def is_excel_error(value: Any) -> bool:
    """True for a cell holding one of EXCEL_ERROR_VALUES."""
    text = str(value).strip() if value else ""
    return text.startswith("#") and text.upper() in EXCEL_ERROR_VALUES


def is_invisible(value: Any) -> bool:
    """True for a cell with nothing a reader can see: only whitespace and
    invisible characters (see _INVISIBLE_CATEGORIES), or nothing at all."""
    text = str(value) if value else ""
    if text.isprintable():  # the usual case, decided without a per-character scan
        return not text.strip()
    return all(ch.isspace() or ch in "￾￿" or unicodedata.category(ch) in _INVISIBLE_CATEGORIES
               for ch in text)


def is_blank_cell(value: Any) -> bool:
    """True for a cell that holds no value: blank, invisible, only what bytes
    that aren't text were read as ('�', see decode_csv_bytes), or an Excel
    error. Every reader treats these as blank, so each column's own blank-cell
    handling (an error for a missing ID, a reported default) applies; a
    Contact ID of '�' was filed as the client's ID."""
    text = str(value) if value else ""
    if REPLACEMENT_CHARACTER in text:
        text = text.replace(REPLACEMENT_CHARACTER, "")
    return is_invisible(text) or is_excel_error(value)


def remove_format_chars(text: str) -> str:
    """`text` without invisible format characters (Unicode category Cf)."""
    if text.isprintable():
        return text
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")

DEFAULT_STATE_MAPPINGS = {
    'AL': 'Alabama', 'AK': 'Alaska', 'AZ': 'Arizona', 'AR': 'Arkansas', 'CA': 'California',
    'CO': 'Colorado', 'CT': 'Connecticut', 'DE': 'Delaware', 'FL': 'Florida', 'GA': 'Georgia',
    'HI': 'Hawaii', 'ID': 'Idaho', 'IL': 'Illinois', 'IN': 'Indiana', 'IA': 'Iowa',
    'KS': 'Kansas', 'KY': 'Kentucky', 'LA': 'Louisiana', 'ME': 'Maine', 'MD': 'Maryland',
    'MA': 'Massachusetts', 'MI': 'Michigan', 'MN': 'Minnesota', 'MS': 'Mississippi',
    'MO': 'Missouri', 'MT': 'Montana', 'NE': 'Nebraska', 'NV': 'Nevada', 'NH': 'New Hampshire',
    'NJ': 'New Jersey', 'NM': 'New Mexico', 'NY': 'New York', 'NC': 'North Carolina',
    'ND': 'North Dakota', 'OH': 'Ohio', 'OK': 'Oklahoma', 'OR': 'Oregon', 'PA': 'Pennsylvania',
    'RI': 'Rhode Island', 'SC': 'South Carolina', 'SD': 'South Dakota', 'TN': 'Tennessee',
    'TX': 'Texas', 'UT': 'Utah', 'VT': 'Vermont', 'VA': 'Virginia', 'WA': 'Washington',
    'WV': 'West Virginia', 'WI': 'Wisconsin', 'WY': 'Wyoming', 'DC': 'District of Columbia',
    'AS': 'American Samoa', 'GU': 'Guam', 'MP': 'Northern Mariana Islands', 'PR': 'Puerto Rico',
    'VI': 'U.S. Virgin Islands'
}

# Default list of valid states, can be overridden by valid_states_list
DEFAULT_VALID_STATES = set(DEFAULT_STATE_MAPPINGS.values()) | {
    "Armed Forces Europe", "Armed Forces Pacific", "Armed Forces the Americas",
    "Federated States of Micronesia", "Marshall Islands", "Republic of Palau",
    "United States Minor Outlying Islands"
}

# Reverse mapping: lowercase full name -> canonical full name
_STATE_NAME_LOOKUP = {name.lower(): name for name in DEFAULT_STATE_MAPPINGS.values()}


def _resolve_state_name(state_str: str, valid_states_list: set[str] | list[str] | None) -> str:
    """Resolve a state string to its canonical name via abbreviation, full name, or valid states lookup."""
    if state_str.lower() == 'd.c.':
        return 'District of Columbia'

    upper = state_str.upper()
    if upper in DEFAULT_STATE_MAPPINGS:
        return DEFAULT_STATE_MAPPINGS[upper]

    lower = state_str.lower()
    if lower in _STATE_NAME_LOOKUP:
        return _STATE_NAME_LOOKUP[lower]

    reference_list = valid_states_list if valid_states_list is not None else DEFAULT_VALID_STATES
    for valid_st in reference_list:
        if lower == valid_st.lower():
            return valid_st

    return state_str


def _case_insensitive_lookup(name: str, valid_states_list: set[str] | list[str]) -> str | None:
    """Find name in valid_states_list case-insensitively. Returns canonical name or None."""
    lower = name.lower()
    for item in valid_states_list:
        if lower == item.lower():
            return item
    return None


def standardize_state_name(state_value: str | None, valid_states_list: set[str] | list[str] | None = None, default_return: str = "") -> str:
    """
    Standardizes state codes/names. Converts abbreviations to full names,
    validates against an optional list, and handles various formats.

    Args:
        state_value: State name or code.
        valid_states_list: Optional list/set of valid state names. If provided,
                           the standardized name must be in this list.
        default_return: Value to return if input is empty, unstandardizable,
                        or not in valid_states_list (if provided).

    Returns:
        Standardized and validated state name, or default_return.
    """
    if is_empty(state_value):
        return default_return

    state_str = str(state_value).strip()
    standardized_name = _resolve_state_name(state_str, valid_states_list)

    if not standardized_name:
        return default_return

    if valid_states_list is not None and standardized_name not in valid_states_list:
        match = _case_insensitive_lookup(standardized_name, valid_states_list)
        return match if match else default_return

    return standardized_name

def map_value(value: Any, mapping_dict: dict, default_value: Any, case_sensitive: bool = False) -> Any:
    """
    Maps an input value using a dictionary, with options for case sensitivity
    and a default return value.

    Args:
        value: The input value to map.
        mapping_dict: A dictionary where keys are input values and values are
                      the mapped output values.
        default_value: The value to return if the input value is not found
                       in mapping_dict or if value is None/empty.
        case_sensitive: Boolean, if False (default), perform case-insensitive
                        matching for keys in mapping_dict.

    Returns:
        The mapped value or default_value.
    """
    if value is None:
        return default_value
    
    value_str = str(value).strip()
    if not value_str: # Handles empty string and strings that become empty after strip
        return default_value

    if not case_sensitive:
        # Iterate through dict keys for case-insensitive comparison
        for k, v in mapping_dict.items():
            if str(k).lower() == value_str.lower():
                return v
        # If no case-insensitive match, proceed to return default_value
    else:
        # Case-sensitive lookup
        if value_str in mapping_dict:
            return mapping_dict[value_str]
        # Check if original value (if not string) is in mapping_dict
        elif value in mapping_dict:
             return mapping_dict[value]


    return default_value

def standardize_country_code(country: str | None) -> str:
    """
    Standardizes country codes to ensure they match the required format in XSD.
    Handles various forms of country codes including "US", "USA", etc.

    Args:
        country: Country name or code

    Returns:
        Standardized country name
    """
    if is_empty(country):
        return UNITED_STATES  # Default to United States if empty

    country_upper = str(country).strip().upper()

    country_map = {
        "US": UNITED_STATES,
        "USA": UNITED_STATES,
        "U.S.": UNITED_STATES,
        "U.S.A.": UNITED_STATES,
        "UNITED STATES": UNITED_STATES,
        "UNITED STATES OF AMERICA": UNITED_STATES,
        "AMERICA": UNITED_STATES,
        "CA": "Canada",
        "CAN": "Canada",
        "MX": "Mexico",
        "MEX": "Mexico",
        "UK": UNITED_KINGDOM,
        "GB": UNITED_KINGDOM,
        "GBR": UNITED_KINGDOM,
        "GREAT BRITAIN": UNITED_KINGDOM,
        "ENGLAND": UNITED_KINGDOM,
    }

    return country_map.get(country_upper, str(country).strip())

def clean_phone_number(phone: str | None) -> str:
    """
    Removes all non-numeric characters from a phone number and normalizes to 10 digits.
    Strips leading country code '1' from 11-digit numbers.
    Returns empty string if phone is None, empty, or cannot be normalized to
    exactly 10 digits -- the XSD constrains phone numbers to [0-9]{10}, so a
    short number like "555-0101" has to be dropped rather than emitted as a
    7-digit value that fails validation for the whole document.

    Examples:
        "(123) 456-7890" -> "1234567890"
        "123.456.7890" -> "1234567890"
        "+1 (123) 456-7890" -> "1234567890"
        "123-456-7890 ext 123" -> "1234567890"
        "555-0101" -> ""
        "+44 20 7946 0958" -> ""

    The number is read run by run of digits, so what follows it -- an
    extension, a second number -- is cut off where it starts. Taking the
    first ten digits of all of them filed a different number with no word
    in the report: "+44 20 7946 0958" as 4420794609, "1234567890 x5" as
    2345678905 (the 1 read as a country code), "1-515-555-1234 ext 12" as
    1515555123. A number whose digits run on past ten, or that has a
    country code other than 1, is not a US number and is left out instead.
    """
    if is_empty(phone):
        return ""

    text = str(phone).strip()
    # ASCII digits only: the XSD's [0-9] does not match fullwidth ones.
    runs = re.findall(r"[0-9]+", text)
    if not runs:
        return ""
    if text.startswith("+") and not runs[0].startswith("1"):
        return ""
    if len(runs[0]) == PHONE_WITH_COUNTRY_CODE_DIGITS and runs[0].startswith("1"):
        runs[0] = runs[0][1:]  # "15155551234"
    elif runs[0] == "1" and len(runs) > 1:
        runs.pop(0)  # "1-515-555-1234", "+1 (515) 555-1234"
    digits = ""
    for run in runs:
        digits += run
        if len(digits) >= PHONE_NUMBER_DIGITS:
            break
    return digits if len(digits) == PHONE_NUMBER_DIGITS else ""

def format_date(date_str: str | None, input_formats: list[str] | None = None, default_return: str = "") -> str:
    """
    Converts date from various formats to YYYY-MM-DD format.
    Returns default_return if date_str is empty, None, or cannot be parsed.
    
    Args:
        date_str: The date string to parse.
        input_formats: Optional list of strptime formats to try.
                       If None, uses a default list.
        default_return: Value to return if parsing fails or input is empty.
    """
    if is_empty(date_str):
        return default_return

    date_str = str(date_str).strip()

    if input_formats is None or not input_formats:
        input_formats = DEFAULT_DATE_FORMATS

    for candidate in dict.fromkeys((date_str, date_part(date_str))):
        for fmt in input_formats:
            try:
                dt_object = _two_digit_year_in_past(datetime.strptime(candidate, fmt), fmt)
                result = dt_object.strftime('%Y-%m-%d')
                _logger.debug("Parsed date '%s' with format '%s' -> '%s'", date_str, fmt, result)
                return result
            except ValueError:
                continue

    _logger.debug("Failed to parse date '%s' with any known format", date_str)
    return default_return


# A time after the date, as Salesforce writes a Date/Time field: "1/15/2025
# 10:30 AM" in a report export, "2025-01-15T14:30:00.000Z" from the API.
_TRAILING_TIME = re.compile(
    r"(?P<date>.+?),?[ T]\s*\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?\s*(?:[AaPp]\.?[Mm]\.?)?"
    r"\s*(?P<zone>Z|[+-]\d{2}:?\d{2})?")
# Longer than any date with a time ("September 30, 2025, 11:59:59.999 PM
# +05:30" is 41). A longer cell isn't tried, so a crafted one can't make the
# regex above slow; it is simply not a date.
_MAX_DATE_TIME = 48


def _trailing_time(date_str: str):
    text = date_str.strip()
    return _TRAILING_TIME.fullmatch(text) if len(text) <= _MAX_DATE_TIME else None


def date_part(date_str: str) -> str:
    """`date_str` without a trailing time of day ("1/15/2025, 10:30 AM",
    "Jan 15, 2025 10:30 AM"). The forms record a date, and the date kept is
    the one written; has_zoned_time says when that may not be the local one."""
    match = _trailing_time(date_str)
    return match.group("date") if match else date_str


def has_zoned_time(date_str: str | None) -> bool:
    """True for a date written with a UTC time or a time-zone offset, as
    Salesforce's API and Data Loader export a Date/Time field
    ("2025-01-15T23:30:00.000Z"). The date written is the UTC one: an evening
    session in the US can carry the next day's date."""
    match = _trailing_time(str(date_str or ""))
    return bool(match and match.group("zone"))


def _two_digit_year_in_past(parsed: datetime, fmt: str) -> datetime:
    """strptime reads a two-digit year 00-68 as 20xx, so a birth or business
    start date of 01/05/68 became 2068. None of the dates on these forms is
    more than a year ahead, so a two-digit year past that is last century."""
    if '%y' not in fmt or parsed.year <= datetime.now().year + 1:
        return parsed
    try:
        return parsed.replace(year=parsed.year - 100)
    except ValueError:  # 29 February in a year that was not a leap year
        return parsed


def is_ambiguous_date(date_str: str | None) -> bool:
    """True when a date is ambiguous between US (month-first) and EU (day-first)
    reading — i.e. both interpretations parse and yield *different* dates (CONV-3).

    e.g. ``03/04/2025`` (Mar 4 vs Apr 3) -> True; ``03/03/2025`` (same either way),
    ``13/04/2025`` (only day-first valid), and unambiguous ``2025-03-04`` -> False.
    ``format_date`` resolves these month-first; this lets the converter flag the
    value for human review without changing the emitted date.
    """
    if is_empty(date_str):
        return False
    s = date_part(str(date_str).strip())

    def _try(formats):
        for fmt in formats:
            try:
                return datetime.strptime(s, fmt).strftime('%Y-%m-%d')
            except ValueError:
                continue
        return None

    month_first = _try(('%m/%d/%Y', '%m/%d/%y', '%m-%d-%Y', '%m-%d-%y'))
    day_first = _try(('%d/%m/%Y', '%d/%m/%y', '%d-%m-%Y', '%d-%m-%y'))
    return month_first is not None and day_first is not None and month_first != day_first


def normalize_header(name: str) -> str:
    """Normalize a CSV header for consistent column matching (CONV-2).

    Strips surrounding whitespace and collapses internal whitespace runs to a
    single space, so a stray trailing/leading or doubled space in an exported
    header can't silently break a column lookup. Must be applied identically on
    every read path (the converters, the CONV-1 required-column check, and the
    preview/diff readers) so they all agree on the column set. Invisible format
    characters go too: a zero-width space, or the BOM a second export pasted
    below the first brings with it, made "Contact ID" a different column.
    """
    return re.sub(r'\s+', ' ', remove_format_chars(str(name))).strip()


def normalize_row_keys(row: dict) -> dict:
    """Return a copy of a CSV row dict with its header keys normalized (CONV-2).

    If two headers collapse to the same normalized name the later column wins
    (dict semantics); callers that care about collisions compare header counts.

    None values are coerced to "". csv.DictReader fills missing fields with None
    when a row has fewer cells than the header, and consumers call .strip() on
    the result -- an AttributeError there was caught by the per-record handler
    and dropped the whole record with an opaque "processing error", so one short
    row silently cost a full counseling record. A ragged row now behaves the
    same as one with blank cells. The restkey entry (extra trailing cells, keyed
    None) is dropped for the same reason: normalize_header can't take a None key.
    """
    return {
        normalize_header(key): ("" if value is None else value)
        for key, value in row.items()
        if key is not None
    }


# How large a CSV is read. The size of the file doesn't bound what reading it
# costs: every row is padded to the header's width, so a 46 KB file of 6,000
# column names over 6,000 one-value rows took 2.4 GB, and a 50 MB upload could
# ask for far more than any machine has.
# MAX_COLUMNS is an Excel sheet's own limit. MAX_CELLS (rows times columns)
# bounds the memory reading takes, at roughly 1.3 GB. MAX_ROWS bounds what
# converting adds to that, the XML built from each row: about 40 KB for
# counseling however little the row holds, so roughly 4 GB at the limit.
MAX_COLUMNS = 16_384
MAX_ROWS = 100_000
MAX_CELLS = 20_000_000


class CSVTooLargeError(csv.Error):
    """The CSV is over MAX_COLUMNS, MAX_ROWS or MAX_CELLS. A csv.Error, so
    every caller already reports it as a problem with the file. The message
    continues "The CSV could not be read: "."""


def bounded_rows(reader, columns: int):
    """Yield the rows of a csv.reader positioned after its header, raising
    CSVTooLargeError instead of reading past the limits above. Blank lines are
    skipped, so a double-spaced export isn't counted as twice its rows.

    `columns` is the number of distinct column names: a sheet's thousands of
    unnamed trailing columns are all one, as they are in a row's dict.
    """
    if columns > MAX_COLUMNS:
        raise CSVTooLargeError(
            f"it has {columns:,} columns, and a spreadsheet holds at most {MAX_COLUMNS:,}. "
            "Check that its first line is the header row.")
    max_rows = min(MAX_ROWS, MAX_CELLS // max(columns, 1))
    for number, cells in enumerate(filter(None, reader), 1):
        if number > max_rows:
            with_columns = "" if max_rows == MAX_ROWS else f" with {columns:,} columns"
            # An event split across files would be filed once from each.
            raise CSVTooLargeError(
                f"it has more than {max_rows:,} rows, the most that can be converted at once"
                f"{with_columns}. Split it into smaller files, keeping all the rows of a "
                "training event in the same file.")
        yield cells


class NormalizedDictReader:
    """``csv.DictReader`` with normalized headers that keeps duplicate columns.

    DictReader builds each row with ``dict(zip(headers, cells))``, so when two
    columns share a header the later one silently wins -- a blank second
    "Date" column erased a filled first one, with no issue anywhere. Here a
    blank cell never overwrites a value from an earlier column of the same
    name (when both are filled the later column still wins, as before), and
    ``duplicates`` names each repeated header so callers can report it.

    Otherwise it matches DictReader followed by normalize_row_keys: headers
    normalized, blank lines skipped, a short row padded with "", extra trailing
    cells dropped.

    Two shapes of row that lose data without an error are recorded for the
    caller to report, numbered as the converters number rows (1 for the first
    data row): ``long_rows``, (row, the values past the last column), for a row
    with more values than the header has columns -- the mark of a comma that
    isn't inside quotes, which shifts every later value one column over; and
    ``swallowed_rows``, (row, column, lines), for a cell holding what look like
    further rows -- the mark of a quotation mark opened and never closed, which
    reads every following line into the one cell until the next quotation mark.
    A short row is not recorded: exports leave trailing blank cells off.

    Iterating raises CSVTooLargeError for a file over the limits above.
    """

    def __init__(self, lines):
        self._reader = csv.reader(lines)
        header = next(self._reader, None) or []
        self.fieldnames = [normalize_header(name) for name in header]
        self.duplicates = {name: count for name, count in Counter(self.fieldnames).items()
                           if count > 1}
        self.long_rows: list[tuple[int, list[str]]] = []
        self.swallowed_rows: list[tuple[int, str, int]] = []

    def __iter__(self):
        width = len(self.fieldnames)
        blank_row = dict.fromkeys(self.fieldnames, "")
        for number, cells in enumerate(bounded_rows(self._reader, len(blank_row)), 1):
            # Copied, not rebuilt: fromkeys walks every header, repeats too,
            # so 200,000 unnamed columns cost seconds per thousand rows.
            row = blank_row.copy()
            # Cell by cell only for a repeated header: is_blank_cell on every
            # cell of a 20,000-row file doubled the time it took to read.
            if self.duplicates:
                for name, value in zip(self.fieldnames, cells, strict=False):
                    if not is_blank_cell(value) or is_blank_cell(row[name]):
                        row[name] = value
            else:
                row.update(zip(self.fieldnames, cells, strict=False))
            swallowed = self._swallowed(number, row)
            extra = [value for value in cells[width:] if not is_invisible(value)]
            if extra and not swallowed:  # the swallowed rows explain those
                self.long_rows.append((number, extra))
            yield row

    def _swallowed(self, number: int, row: dict) -> bool:
        """Record, and return whether, a cell of this row holds lines with as
        many commas as a row of this file has -- at least four, so a line of a
        note listing a few things is not taken for a row."""
        delimiters = max(len(self.fieldnames) - 1, 4)
        found = False
        for name, value in row.items():
            if "\n" not in value:
                continue
            lines = sum(1 for line in value.split("\n")[1:] if line.count(",") >= delimiters)
            if lines:
                self.swallowed_rows.append((number, name, lines))
                found = True
        return found


def duplicate_header_message(name: str, count: int) -> str:
    """The file-level warning for a header that appears more than once."""
    return (f"The column '{name}' appears {count} times. Each row uses the last of them that "
            "has a value; check that this is the column you meant.")


# cp1252 leaves five bytes (0x81, 0x8D, 0x8F, 0x90, 0x9D) undefined; decode
# them as the C1 control of the same value, as the WHATWG decoder (and so the
# web upload path, apps/web/src/lib/csv-decode.ts) does.
codecs.register_error(
    "c1_passthrough",
    lambda error: (error.object[error.start:error.end].decode("latin-1"), error.end),
)


# decode_csv_bytes' encodings for a UTF-16 file with bytes that aren't text:
# some read as '�', an odd number of bytes (the last left out), or both.
UTF16_DAMAGED = "utf-16 (damaged)"
UTF16_ODD_LENGTH = "utf-16 (odd length)"
UTF16_DAMAGED_ODD_LENGTH = "utf-16 (damaged, odd length)"

_ODD_LENGTH = ("The file is UTF-16 but has an odd number of bytes, so one of them is stray; the "
               "last byte was left out")
_GARBLED = ("If the values from some row on look garbled, the stray byte is there: export the "
            "file again.")
_ENCODING_WARNINGS = {
    UTF16_DAMAGED: ("The file is UTF-16 but has bytes that are not text (a stray byte, or half of "
                    "an emoji); they were replaced with '�'. Check the values around them."),
    UTF16_ODD_LENGTH: f"{_ODD_LENGTH}. {_GARBLED}",
    UTF16_DAMAGED_ODD_LENGTH: f"{_ODD_LENGTH}, and bytes that are not text were replaced with '�'. {_GARBLED}",
    "windows-1252": ("The file is not UTF-8, so it was read as Windows-1252 (Excel's \"CSV (Comma "
                     "delimited)\"). Check that accented names came through correctly."),
}


def encoding_warning(encoding: str) -> str | None:
    """The file-level warning for how decode_csv_bytes had to read a file,
    or None when it was plain UTF-8 or UTF-16."""
    return _ENCODING_WARNINGS.get(encoding)


def decode_csv_bytes(data: bytes) -> tuple[str, str]:
    """Decode a CSV the way spreadsheet tools write it; returns (text, encoding).

    The same order of trust as the web's decodeCsvBuffer: a UTF-16 BOM, then
    strict UTF-8 (a UTF-8 BOM is dropped), then Windows-1252 -- what Excel on
    Windows writes for "CSV (Comma delimited)". Reading those files as UTF-8
    failed the whole conversion on the first accented name. Line endings are
    normalized to "\n", as reading the file in text mode did.
    """
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        # An odd number of bytes: one is stray, most often one added at the
        # end (a newline written as a single byte). Decoded, it was a last
        # line of '�', read as a row; it is left out instead.
        odd = len(data) % 2 == 1
        if odd:
            data = data[:-1]
        try:
            text, encoding = data.decode("utf-16"), UTF16_ODD_LENGTH if odd else "utf-16"
        except UnicodeDecodeError:
            # A stray byte or half an emoji: replaced with U+FFFD, as the web's
            # TextDecoder does, rather than failing the whole file.
            text = data.decode("utf-16", errors="replace")
            encoding = UTF16_DAMAGED_ODD_LENGTH if odd else UTF16_DAMAGED
    else:
        try:
            text, encoding = data.decode("utf-8-sig"), "utf-8"
        except UnicodeDecodeError:
            text, encoding = data.decode("cp1252", errors="c1_passthrough"), "windows-1252"
    return text.replace("\r\n", "\n").replace("\r", "\n"), encoding


def clean_whitespace(text: str | None) -> str:
    """
    Cleans excess whitespace from text while preserving normal spacing between words and sentences.
    - Replaces multiple spaces with a single space
    - Removes leading/trailing whitespace
    - Preserves single newlines but removes extras

    Bracketed labels are kept: a pattern meant for "[User]:" artifacts also
    deleted "[Q3]:" and any other note that began that way.
    """
    if is_empty(text):
        return ""
        
    # Convert to string explicitly
    text = str(text)
    
    # Split on newlines and handle each line
    lines = text.split('\n')
    cleaned_lines = []
    
    for line in lines:
        # Remove leading/trailing whitespace from each line
        line = line.strip()
        # Replace multiple spaces with single space
        line = ' '.join(line.split())
        if line:  # Only add non-empty lines
            cleaned_lines.append(line)
    
    # Join with single newlines
    return '\n'.join(cleaned_lines)

def map_gender_to_sex(gender_value: str | None) -> str:
    """
    Maps various gender values to just 'Female' or 'Male' per XSD requirements.
    Returns empty string if no match or missing.
    """
    if is_empty(gender_value):
        return ""
    
    gender_str = str(gender_value).lower()
    # Whole words as well as the substrings: "F", "M", "Woman" and "Man" were
    # left out of the filing with no issue, though config lists them. Words of
    # any alphabet: splitting on [a-z] cut "préfère" into "pr", "f", "re", and
    # the stray "f" counted a declined answer as Female.
    words = set(re.findall(r"[^\W\d_]+", gender_str))

    if "female" in gender_str or words & set(DEMOGRAPHIC_GENDER_KEYWORDS["female"]):
        return "Female"
    if "male" in gender_str or words & set(DEMOGRAPHIC_GENDER_KEYWORDS["male"]):
        return "Male"

    # Return empty string for any other values like "Non-binary", "Prefer not to say", etc.
    return ""

def split_multi_value(value: str | None, delimiter: str = MULTI_VALUE_DELIMITER) -> list[str]:
    """
    Splits multi-value fields with the specified delimiter.
    Returns an empty list if the value is empty or None.
    """
    if is_empty(value):
        return []
    
    return [item.strip() for item in str(value).split(delimiter) if item.strip()]

def is_affirmative(value: str | None) -> bool:
    """True when a yes/no-style field affirmatively means "yes" (yes/y/true/1).

    Blank, "no", and "prefer not to say" are not affirmative."""
    if is_empty(value):
        return False
    return str(value).strip().lower() in {"yes", "y", "true", "1"}


def is_negative(value: str | None) -> bool:
    """True when a yes/no-style field explicitly means "no" (no/n/false/0).

    Blank/unknown is neither affirmative nor negative, so callers can exclude it
    from both sides of a count rather than assuming a blank means "no"."""
    if is_empty(value):
        return False
    return str(value).strip().lower() in {"no", "n", "false", "0"}


def classify_ethnicity(value: str | None) -> str | None:
    """Classify a Salesforce ethnicity value as 'hispanic', 'non_hispanic', or None.

    Returns None for blank or "Prefer not to say". Critically, "Non Hispanic or
    Latino" classifies as non_hispanic -- a bare substring test for "hispanic"
    mis-buckets it as hispanic.
    """
    if is_empty(value):
        return None
    v = str(value).strip().lower()
    if "prefer not" in v:
        return None
    if "hispanic" not in v and "latino" not in v and "latina" not in v:
        return None
    if re.search(r"\bnon\b|\bnot\b", v):  # "Non Hispanic", "Not Hispanic or Latino"
        return "non_hispanic"
    return "hispanic"


def classify_races(value: str | None, keyword_map: dict) -> set:
    """Return the set of race-category keys present in a (multi-value) race field.

    Salesforce joins multiple races with ';' (e.g. "Black or African American; White;").
    Each token is matched against keyword_map ({category: [keywords]}); blank and
    "Prefer not to say" tokens contribute nothing. A set is returned so a multi-race
    person counts once toward each of their categories and never twice toward one.
    Punctuation reads as a space, so "African-American" matches 'african american'.
    """
    categories = set()
    for token in split_multi_value(value):
        token_lower = " ".join(re.sub(r"[^\w\s]|_", " ", token.lower()).split())
        if "prefer not" in token_lower:
            continue
        for category, keywords in keyword_map.items():
            if any(_starts_word(kw, token_lower) for kw in keywords):
                categories.add(category)
    return categories


def _starts_word(keyword: str, text: str) -> bool:
    """True when `keyword` occurs in `text` starting at a word boundary.

    A bare substring test counted every "Caucasian" attendee as Asian (and so
    as underserved) because 'asian' is inside it. Anchoring only the start
    keeps prefix keywords working: 'middle east' still matches "Middle
    Eastern".
    """
    return re.search(r"\b" + re.escape(keyword), text) is not None


# "Non-veteran", "Not a veteran", "non veteran": a negated veteran status. The
# word boundary after the hyphen in "non-veteran" means a keyword match alone
# reads it as a veteran.
_NEGATED_VETERAN = re.compile(r"\b(?:non|not|never)\b[\s-]*(?:an?\s+)?(?:military\s+)?veteran")


def classify_military(value: str | None, keyword_map: dict) -> set:
    """Return the set of military-status category keys for a status value.

    Categories may overlap: "Service Disabled Veteran" yields both the veteran and
    service-disabled-veteran keys (service-disabled veterans are a subset of all
    veterans). Blank, "No military service" and "Prefer not to say" yield an empty set.

    A "Veteran Status" checkbox exports as Yes/No (true/false, 1/0): yes is a
    veteran and no is no service, as map_military_status_to_xsd files them on
    the counseling form. Training counted no veterans for it.
    """
    if is_empty(value):
        return set()
    if is_affirmative(value):
        return {"veteran"} & set(keyword_map)
    v = str(value).strip().lower()
    if ("prefer not" in v or "no military" in v or v in {"none", "n/a", "na"} or is_negative(value)
            or _NEGATED_VETERAN.search(v)):
        return set()
    categories = set()
    for category, keywords in keyword_map.items():
        if any(_starts_word(kw, v) for kw in keywords):
            categories.add(category)
    return categories


# The three functions below map free-text CSV values onto the exact enumerations
# the counseling XSD accepts. Salesforce exports the *label*, not the schema
# token -- "Not Hispanic or Latino" and "No" (for Veteran Status) are both
# routine exports and both fail validation verbatim. Each returns "" when the
# value can't be mapped, which the caller treats as "omit the element" (all
# three are minOccurs="0") rather than emitting something invalid.

def declines_to_answer(value: str | None) -> bool:
    """True for an answer that declines a demographic question: "Decline to
    answer", "Refused", "Unknown", "Not stated" -- the wordings Race files as
    "Prefer not to say", the value SBA renamed "Unknown/Not Stated" to."""
    return not is_empty(value) and bool(_RACE_REFUSAL.search(str(value).strip().lower()))


def map_ethnicity_to_xsd(value: str | None) -> str:
    """Map an ethnicity value onto the XSD enumeration.

    Delegates the hispanic/non-hispanic decision to classify_ethnicity so the
    "Not Hispanic or Latino" trap is handled in exactly one place. A refusal
    is read only from a label that gives no answer: "Hispanic or Latino
    (origin unknown)" answers the question, and was filed as "Prefer not to
    say" for its "unknown".
    """
    if is_empty(value):
        return ""
    bucket = classify_ethnicity(value)
    if bucket == "hispanic":
        return "Hispanic or Latino"
    if bucket == "non_hispanic":
        return "Non Hispanic or Latino"
    if declines_to_answer(value):
        return "Prefer not to say"
    return ""


def map_disability_to_xsd(value: str | None) -> str:
    """Map a disability value onto the XSD enumeration (Yes/No/Prefer not to
    say); a refusal, as for ethnicity, only when the label gives no answer."""
    if is_empty(value):
        return ""
    if is_affirmative(value):
        return "Yes"
    if is_negative(value):
        return "No"
    if declines_to_answer(value):
        return "Prefer not to say"
    return ""


# Ordered longest-intent-first: "service disabled veteran" must win over the
# bare "veteran" substring, and "spouse" must win before either.
_MILITARY_STATUS_XSD_RULES = (
    ("prefer not", "Prefer not to say"),
    ("spouse", "Spouse of Military Member"),
    ("service disabled", "Service Disabled Veteran"),
    ("service-disabled", "Service Disabled Veteran"),
    ("national guard", "Member of National Guard"),
    ("reserve", "Member of the Reserve"),
    ("active duty", "Active Duty"),
    ("no military", "No military service"),
    ("veteran", "Veteran"),
)


def map_military_status_to_xsd(value: str | None) -> str:
    """Map a military/veteran-status value onto the XSD enumeration.

    A bare "No" (how Salesforce exports a "Veteran Status" checkbox) means the
    client has no military service, so it maps to "No military service" rather
    than being dropped.
    """
    if is_empty(value):
        return ""
    v = str(value).strip().lower()
    if _NEGATED_VETERAN.search(v):
        return "No military service"
    for needle, mapped in _MILITARY_STATUS_XSD_RULES:
        if needle in v:
            return mapped
    if is_negative(value) or v in {"none", "n/a", "na"}:
        return "No military service"
    if is_affirmative(value):
        return "Veteran"
    return ""


RACE_PREFER_NOT_TO_SAY = "Prefer not to say"
RACE_SELF_DESCRIBE = "Prefer to Self-Describe"

# Answers that decline the question rather than describe a race.
_RACE_REFUSAL = re.compile(
    r"\b(?:prefer not|declin|refus|rather not|do(?: not|n't) wish|no answer|not answered|"
    r"not (?:stated|specified|disclosed|reported|provided|given)|undisclosed|unknown)")
_RACE_REFUSAL_EXACT = {"n/a", "na", "none", "-", "?"}
_RACE_SELF_DESCRIBE = re.compile(r"(?:prefer to )?self[- ]describe[ds]?")


def classify_race_label(value: str | None) -> tuple[str, str | None]:
    """(Race/Code, self-description) for one race answer.

    Synonyms resolve through RACE_KEYWORDS ("Caucasian" -> "White", "Asian
    Indian" -> "Asian"); answers that decline the question ("Decline to
    answer", "Unknown") are "Prefer not to say", the value SBA renamed
    "Unknown/Not Stated" to (change 41 in the schema). Anything else -- a label that
    matches no category or more than one, such as "Two or More Races" or
    "Middle Eastern or North African" -- is filed the way the schema provides
    for answers outside its list: "Prefer to Self-Describe", with the answer as
    written for SelfDescribedRace. It used to be returned unchanged, and since
    Race is required, one such answer made the whole file fail SBA validation.
    """
    if is_empty(value):
        return "", None
    text = str(value).strip()
    lowered = text.lower()
    if lowered in _RACE_REFUSAL_EXACT or _RACE_REFUSAL.search(lowered):
        return RACE_PREFER_NOT_TO_SAY, None
    self_described = _RACE_SELF_DESCRIBE.search(lowered)
    if self_described:
        # "Prefer to Self-Describe: Arab American" carries its own description.
        rest = (text[:self_described.start()] + text[self_described.end():]).strip(" :-–—")
        return RACE_SELF_DESCRIBE, rest or None
    categories = classify_races(text, RACE_KEYWORDS)
    if len(categories) == 1:
        return RACE_XSD_CODES[categories.pop()], None
    return RACE_SELF_DESCRIBE, text


def is_self_describe_answer(value: str | None) -> bool:
    """True when the answer itself chose "Prefer to Self-Describe"."""
    return bool(value) and _RACE_SELF_DESCRIBE.search(str(value).lower()) is not None


def map_race_to_xsd(value: str | None) -> str:
    """The counseling XSD's Race/Code for one race answer (see
    classify_race_label); "" for a blank one."""
    return classify_race_label(value)[0]

# Abbreviations and short forms for the BranchOfService enumeration. Keys are
# lower-cased with any leading "US"/"U.S."/"United States" removed.
_BRANCH_OF_SERVICE_SYNONYMS = {
    "usmc": "Marine Corps", "marines": "Marine Corps", "marine": "Marine Corps",
    "marine corps": "Marine Corps",
    "usaf": "Air Force", "air force": "Air Force",
    "usn": "Navy", "navy": "Navy",
    "army": "Army",
    "uscg": "Coast Guard", "coast guard": "Coast Guard",
    "ussf": "Space Force", "space force": "Space Force",
}


def map_branch_of_service_to_xsd(value: str | None) -> str:
    """Map a branch label onto the XSD's BranchOfService spelling ("USMC" ->
    "Marine Corps", "U.S. Army" -> "Army"); anything else is returned
    unchanged for the schema guard to judge."""
    if is_empty(value):
        return ""
    text = str(value).strip()
    key = re.sub(r"[^a-z ]", "", text.lower())
    key = re.sub(r"^(?:united states|us)\s+", "", " ".join(key.split()))
    return _BRANCH_OF_SERVICE_SYNONYMS.get(key, text)


def clean_numeric(value: str | int | float | None) -> str:
    """
    Cleans a numeric string by removing commas, currency symbols, and whitespace.
    Extracts digits and optional decimal point.
    """
    if is_empty(value):
        return ""
    
    cleaned_str = str(value).replace(" ", "").replace("$", "").replace(",", "")
    # Accounting format: Excel writes a negative as "(1,500)". Read as anything
    # else it failed to parse and the converter filed a fabricated 0.
    if len(cleaned_str) > 2 and cleaned_str.startswith("(") and cleaned_str.endswith(")"):
        cleaned_str = "-" + cleaned_str[1:-1]

    # Parse with Decimal, not float (CONV-4): a float round-trip loses cents on
    # large financial values and can emit scientific notation like '1E+15', which
    # is invalid for XSD decimal/integer types.
    try:
        dec = Decimal(cleaned_str)
    except (InvalidOperation, ValueError, TypeError):
        return ""
    if not dec.is_finite():  # reject NaN / Infinity rather than emitting them
        return ""
    # Before the bound: a zero's exponent counts too, so "0E+5000" and "0."
    # with 33 zeros were refused as no number at all.
    if dec.is_zero():
        return "0"
    # An exponent is only ever a few digits of real data ("1.5E+6"). "1e5000"
    # is not an amount, and writing out "1E+99999999" in full never finishes.
    # The bound used to be 10^30, and an amount of "1E+40" was then filed as
    # a fabricated 0 instead of being omitted as over the schema's maximum.
    if abs(dec.adjusted()) > NUMERIC_MAX_EXPONENT:
        return ""

    # Integer check BEFORE normalize(): Decimal('100').normalize() is Decimal('1E+2'),
    # so take the integral branch first to keep whole numbers as plain integers.
    if dec == dec.to_integral_value():
        return str(int(dec))
    return format(dec.normalize(), 'f')

def clean_percentage(value: str | int | float | None) -> str:
    """
    Cleans a percentage string, removing the % symbol and converting to a decimal.
    Returns a number between 0 and 100.
    """
    if is_empty(value):
        return "0"
    
    value_str = str(value).strip()
    if value_str.endswith('%'):
        value_str = value_str[:-1].strip()

    try:
        float_val = float(value_str)
        if math.isnan(float_val):
            # max()/min() pass NaN through in one order and drop it in the
            # other: "NaN%" came out as 100.
            raise ValueError(value_str)
        # Ensure it's between 0 and 100
        float_val = float(max(PERCENTAGE_MIN, min(PERCENTAGE_MAX, float_val)))

        if float_val.is_integer():
            return str(int(float_val))

        return str(float_val)
    except (ValueError, TypeError):
        return "0"


def is_percentage(value: str | int | float | None) -> bool:
    """True when ``clean_percentage`` reads ``value`` as a number, rather than
    falling back to 0 for text such as "N/A" or "Majority"."""
    if is_empty(value):
        return False
    value_str = str(value).strip()
    if value_str.endswith('%'):
        value_str = value_str[:-1].strip()
    try:
        return not math.isnan(float(value_str))
    except (ValueError, TypeError):
        return False


def percentage_was_clamped(value: str | int | float | None) -> bool:
    """True when ``clean_percentage`` would clamp ``value`` into [0, 100] (CONV-7),
    i.e. it parses to a number below 0 or above 100. Lets the converter record an
    audit warning while clean_percentage still clamps the emitted value.
    """
    if is_empty(value):
        return False
    value_str = str(value).strip()
    if value_str.endswith('%'):
        value_str = value_str[:-1].strip()
    try:
        float_val = float(value_str)
    except (ValueError, TypeError):
        return False
    return float_val < PERCENTAGE_MIN or float_val > PERCENTAGE_MAX

def truncate_counselor_notes(notes: str | None, max_length: int = CounselingConfig.MAX_FIELD_LENGTHS["CounselorNotes"]) -> str:
    """
    Cleans counselor notes and ensures they don't exceed the maximum length.
    If notes exceed max_length, they are truncated at a sentence or word boundary.
    
    Args:
        notes: The counselor notes text
        max_length: Maximum allowed length (default from config)
        
    Returns:
        Cleaned and truncated notes
    """
    # First clean the whitespace
    cleaned_notes = clean_whitespace(notes)
    
    # If already within limit, return as is
    if len(cleaned_notes) <= max_length:
        return cleaned_notes
    
    # Try to truncate at a sentence boundary
    truncated = cleaned_notes[:max_length]

    # A boundary only counts in the last fifth of the window. Taking the last
    # one anywhere turned "Met with Mr. Smith ..." into "Met with Mr." --
    # throwing away nearly a thousand characters to end on an abbreviation.
    earliest_cut = int(max_length * 0.8)
    last_boundary_pos = max(truncated.rfind(b) for b in ('.', '!', '?', '\n'))
    if last_boundary_pos >= earliest_cut:
        return cleaned_notes[:last_boundary_pos + 1]

    # Otherwise try to truncate at a word boundary
    last_space = truncated.rfind(' ')
    if last_space >= earliest_cut:
        return cleaned_notes[:last_space]
    
    # If all else fails just truncate at max_length
    return truncated