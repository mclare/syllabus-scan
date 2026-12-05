"""Shared constants, file parsers, and Ollama structured-output helpers for Brock EE syllabus review."""

import os
import re
import json
import time
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple, Union

import docx
from docx.document import Document as DocxDocument
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
import pdfplumber
import requests
from bs4 import BeautifulSoup
import yaml

_CONFIG_PATH = Path(__file__).with_name("ee_config.yaml")
with _CONFIG_PATH.open("r", encoding="utf-8") as config_file:
    _CONFIG = yaml.safe_load(config_file)
if not isinstance(_CONFIG, dict):
    raise ValueError(f"Configuration file must contain a YAML mapping: {_CONFIG_PATH}")

OLLAMA_ENDPOINT = os.environ.get("OLLAMA_ENDPOINT", _CONFIG["ollama_endpoint"])
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", _CONFIG["ollama_model"])

TIMEOUT_SECONDS: int = _CONFIG["timeout_seconds"]
MAX_CONTEXT_TOKENS: int = _CONFIG["max_context_tokens"]
MAX_OUTPUT_TOKENS: int = _CONFIG["max_output_tokens"]
MAX_CHAR_LIMIT: int = _CONFIG["max_char_limit"]

EE_CATEGORY_LIST: List[str] = _CONFIG["ee_category_list"]

VALID_EE_CATEGORIES = set(EE_CATEGORY_LIST)

EXTERNAL_PARTNER_REQUIRED_CATEGORIES = set(_CONFIG["external_partner_required_categories"])

EE_CATEGORIES_WITH_DEFINITIONS: str = _CONFIG["ee_categories_with_definitions"].strip()

SUPPORTED_EXTENSIONS = tuple(_CONFIG["supported_extensions"])


def setup_logging(log_file: Path) -> None:
    """Configures file and console logging while silencing noisy PDF font warnings."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    logging.getLogger("pdfminer").setLevel(logging.ERROR)


def clean_text(text: Any) -> str:
    """Repairs common Mojibake/Word glyph artifacts and normalizes horizontal/vertical whitespace."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    cleaned = (
        text.replace("‚Äô", "'")
        .replace("‚Äì", "-")
        .replace("‚Äî", "—")
        .replace("‚Äú", '"')
        .replace("‚Äù", '"')
        .replace("‚Ä¶", "...")
        .replace("Ø", "-")          # Common Word Wingdings/Symbol bullet artifact in Brock syllabuses
        .replace("\uf0b7", "-")     # Private-use Word bullet glyph
        .replace("\uf0a7", "-")     # Private-use Word square bullet glyph
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\xa0", " ")
        .replace("\u200b", "")
    )
    # Collapse repeated spaces/tabs on individual lines and strip trailing whitespace
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    # Collapse runs of 3+ newlines to preserve context budget
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def parse_bool(value: Any) -> bool:
    """Safely parses boolean values even if an LLM emits string literals like 'false'."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    if isinstance(value, (int, float)):
        return bool(value)
    return False


# --- File Parsing Functions ---
def extract_text_pdf(filepath: Path) -> str:
    pages_text: List[str] = []
    with pdfplumber.open(filepath) as pdf:
        for page in pdf.pages:
            extracted = page.extract_text()
            if extracted:
                pages_text.append(extracted)
    return "\n".join(pages_text)


def _iter_docx_blocks(parent: Union[DocxDocument, _Cell]) -> Iterator[Union[Paragraph, Table]]:
    """Yields Paragraph and Table children in exact document reading order."""
    parent_elm = parent.element.body if isinstance(parent, DocxDocument) else parent._tc
    for child in parent_elm.iterchildren():
        if isinstance(child, CT_P):
            yield Paragraph(child, parent)
        elif isinstance(child, CT_Tbl):
            yield Table(child, parent)


def _extract_docx_cell_text(cell: _Cell) -> str:
    """Extracts text from a Word table cell, including any nested sub-tables, in reading order."""
    parts: List[str] = []
    for block in _iter_docx_blocks(cell):
        if isinstance(block, Paragraph):
            txt = re.sub(r"\s+", " ", block.text).strip()
            if txt:
                parts.append(txt)
        elif isinstance(block, Table):
            nested_rows = _extract_docx_table_lines(block)
            if nested_rows:
                parts.append(" ; ".join(nested_rows))
    return " ".join(parts)


def _extract_docx_table_lines(table: Table) -> List[str]:
    """
    Extracts rows from a Word table using XML cell identity (`_tc`) to skip both
    horizontally and vertically merged duplicate cell references without dropping legitimate
    identical values (e.g., two assignments both worth '35%').
    """
    lines: List[str] = []
    seen_tcs: Set[Any] = set()

    for row in table.rows:
        row_cells: List[str] = []
        # Accessing row._tr.tc_lst avoids python-docx's slow O(R*C) grid-expansion pathology on large tables
        for tc in row._tr.tc_lst:
            if tc in seen_tcs:
                continue
            seen_tcs.add(tc)
            cell_text = _extract_docx_cell_text(_Cell(tc, table))
            if cell_text:
                row_cells.append(cell_text)
        if row_cells:
            lines.append(" | ".join(row_cells))

    return lines


def extract_text_docx(filepath: Path) -> str:
    """
    Extracts DOCX content in true top-to-bottom reading order:
    1. Unique section headers (where instructors often put course codes/titles)
    2. Interleaved body paragraphs and tables (preserving heading -> table context)
    3. Any floating Word textboxes (`w:txbxContent`) not captured in standard paragraphs
    """
    doc = docx.Document(filepath)
    chunks: List[str] = []

    # 1. Capture unique non-empty header text (skipping linked duplicate section headers)
    seen_headers: Set[str] = set()
    for section in doc.sections:
        header = section.header
        if header and not header.is_linked_to_previous:
            hdr_parts = [p.text.strip() for p in header.paragraphs if p.text.strip()]
            for tbl in header.tables:
                hdr_parts.extend(_extract_docx_table_lines(tbl))
            hdr_text = " | ".join(hdr_parts).strip()
            if hdr_text and hdr_text not in seen_headers:
                seen_headers.add(hdr_text)
                chunks.append(hdr_text)

    # 2. Stream paragraphs and tables in exact document sequence
    for block in _iter_docx_blocks(doc):
        if isinstance(block, Paragraph):
            txt = block.text.strip()
            if txt:
                chunks.append(txt)
        elif isinstance(block, Table):
            chunks.extend(_extract_docx_table_lines(block))

    # 3. Capture text inside floating Word textboxes/shapes (w:txbxContent), ignored by doc.paragraphs
    seen_textbox_texts: Set[str] = set()
    for txbx in doc.element.body.xpath(".//*[local-name()='txbxContent']"):
        tx_paras = [
            "".join(p.xpath(".//*[local-name()='t']/text()")).strip()
            for p in txbx.xpath("./*[local-name()='p']")
        ]
        tx_joined = "\n".join(p for p in tx_paras if p)
        if tx_joined and tx_joined not in seen_textbox_texts:
            seen_textbox_texts.add(tx_joined)
            chunks.append(tx_joined)

    return "\n".join(chunks)


def extract_text_html(filepath: Path) -> str:
    with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
        soup = BeautifulSoup(f.read(), "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)


def extract_text(filepath: Path) -> str:
    """Extracts and sanitizes syllabus text across PDF, DOCX, and HTML files."""
    ext = filepath.suffix.lower()
    try:
        if ext == ".pdf":
            raw = extract_text_pdf(filepath)
        elif ext == ".docx":
            raw = extract_text_docx(filepath)
        elif ext in (".html", ".htm"):
            raw = extract_text_html(filepath)
        else:
            logging.warning(f"Unsupported file type: {filepath}")
            return ""
        return clean_text(raw)
    except Exception as exc:
        logging.error(f"Error reading {filepath}: {exc}")
        return ""


def iter_syllabus_files(root_dir: Path) -> Iterator[Tuple[str, Path]]:
    """Yields (course_code, filepath) in deterministic order with case-insensitive stem handling."""
    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames.sort()
        for filename in sorted(filenames):
            fname_lower = filename.lower()
            # Skip Office temporary lock files (e.g., ~$syllabus_EDUC.docx) if any exist
            if fname_lower.startswith("~$"):
                continue
            if (
                fname_lower.startswith("syllabus_")
                and not fname_lower.startswith("syllabus_table")
                and fname_lower.endswith(SUPPORTED_EXTENSIONS)
            ):
                filepath = Path(dirpath) / filename
                course_code = re.sub(r"^syllabus_", "", filepath.stem, count=1, flags=re.IGNORECASE)
                yield course_code, filepath


# --- Ollama Structured Output & Fallback Unpacking ---
def strip_markdown_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def unwrap_json_list(
    parsed_json: Any,
    preferred_key: str,
    item_marker_key: str,
) -> List[Dict[str, Any]]:
    """Extracts a list of record dicts whether the model returned an object wrapper or bare array."""
    if isinstance(parsed_json, list):
        return [item for item in parsed_json if isinstance(item, dict)]

    if isinstance(parsed_json, dict):
        if preferred_key in parsed_json and isinstance(parsed_json[preferred_key], list):
            return [item for item in parsed_json[preferred_key] if isinstance(item, dict)]
        if item_marker_key in parsed_json:
            return [parsed_json]
        for value in parsed_json.values():
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]

    return []


def call_ollama_json(
    prompt: str,
    json_schema: Dict[str, Any],
    preferred_key: str,
    item_marker_key: str,
    course_code: str,
    max_retries: int = 2,
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    """
    Calls Ollama with deterministic settings (temperature=0), output cap (num_predict),
    thinking disabled (think=False), and JSON Schema enforcement.
    Automatically falls back to 'format': 'json' if running against an older Ollama version (<0.5)
    or a backend runner (e.g., certain MLX builds) that does not yet accept full JSON schemas.

    Returns:
        (records_list, None) on success (where records_list may legitimately be []).
        (None, error_message) on failure so callers never confuse API failures with empty results.
    """
    format_spec: Any = json_schema
    output_budget = MAX_OUTPUT_TOKENS
    use_think_param = True  # Fallback flag in case an older Ollama build rejects "think"

    for attempt in range(1, max_retries + 1):
        payload: Dict[str, Any] = {
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "format": format_spec,
            "keep_alive": "30m",
            "options": {
                "num_ctx": MAX_CONTEXT_TOKENS,
                "num_predict": output_budget,
                "temperature": 0,
            },
        }
        if use_think_param:
            payload["think"] = False

        try:
            response = requests.post(OLLAMA_ENDPOINT, json=payload, timeout=(30, TIMEOUT_SECONDS))

            if response.status_code == 400:
                err_lower = response.text.lower()
                if "context" in err_lower:
                    logging.error(f"Context window exceeded for {course_code}.")
                    return None, "Context window exceeded"
                if "think" in err_lower and use_think_param:
                    use_think_param = False
                    payload.pop("think", None)
                    response = requests.post(OLLAMA_ENDPOINT, json=payload, timeout=(30, TIMEOUT_SECONDS))
                if response.status_code == 400 and isinstance(format_spec, dict):
                    logging.warning(
                        f"Ollama rejected JSON schema for {course_code}; falling back to 'format': 'json'."
                    )
                    format_spec = "json"
                    payload["format"] = "json"
                    response = requests.post(OLLAMA_ENDPOINT, json=payload, timeout=(30, TIMEOUT_SECONDS))

            response.raise_for_status()
            res_data = response.json()

            # Catch token-limit truncation cleanly before json.loads() crashes
            if res_data.get("done_reason") == "length":
                logging.warning(
                    f"Output hit num_predict ({output_budget}) on {course_code} (Attempt {attempt}/{max_retries})."
                )
                output_budget = min(output_budget * 2, 4096)
                if attempt < max_retries:
                    continue
                return None, f"JSON output truncated at {output_budget} tokens (done_reason=length)"

            raw_response = strip_markdown_fences(res_data.get("response", "{}"))
            parsed_json = json.loads(raw_response)

            records = unwrap_json_list(
                parsed_json,
                preferred_key=preferred_key,
                item_marker_key=item_marker_key,
            )
            return records, None

        except requests.exceptions.Timeout:
            logging.warning(f"Timeout on attempt {attempt}/{max_retries} for {course_code}.")
            if attempt < max_retries:
                time.sleep(5)
            else:
                logging.error(f"All retries timed out for {course_code}.")
                return None, f"Read timeout (exceeded {TIMEOUT_SECONDS}s)"
        except Exception as exc:
            logging.error(f"Ollama API/parse error for {course_code} (Attempt {attempt}/{max_retries}): {exc}")
            if attempt == max_retries:
                return None, str(exc)
            time.sleep(3)

    return None, "Failed after max retries"
