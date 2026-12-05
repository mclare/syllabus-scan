"""Pass 1: High-recall Experiential Education extraction from Brock University syllabuses."""

import csv
import sys
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ee_common import (
    EE_CATEGORIES_WITH_DEFINITIONS,
    EE_CATEGORY_LIST,
    MAX_CHAR_LIMIT,
    VALID_EE_CATEGORIES,
    call_ollama_json,
    clean_text,
    extract_text,
    iter_syllabus_files,
    parse_bool,
    setup_logging,
)

RESULTS_CSV = Path("./ee_results.csv")
LOG_FILE = Path("./processing.log")
CSV_FIELDNAMES = ["Course Code", "EE Category", "Description", "External Partner Present"]

# Structured Output Schema: enforces valid structure and exact 20-category enum at token sampling time
EXTRACTION_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "external_partner": {"type": "boolean"},
                    "ee_category": {
                        "type": "string",
                        "enum": EE_CATEGORY_LIST,
                    },
                },
                "required": ["description", "external_partner", "ee_category"],
            },
        }
    },
    "required": ["items"],
}


def analyze_syllabus_with_llm(
    text: str,
    course_code: str,
    max_retries: int = 2,
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], List[str]]:
    """
    Runs Pass 1 discovery on sanitized syllabus text.

    Returns:
        (validated_records, error_message, discarded_categories)
    """
    truncated_text = text[:MAX_CHAR_LIMIT]

    prompt = f"""You are an expert curriculum analyst for Brock University.
Review the following course syllabus and identify any Experiential Education (EE) components.

Brock University's 20 Experiential Education Categories and Definitions:
{EE_CATEGORIES_WITH_DEFINITIONS}

<syllabus_text>
{truncated_text}
</syllabus_text>

Task:
Extract all candidate instances of Experiential Education present in the syllabus according to the definitions above.

CRITICAL CONSTRAINTS:
1. You MUST ONLY use the exact 20 categories listed above. Do not invent categories (such as "Journaling", "Poster Presentation", or "Quiz Design").
2. Do NOT classify standard lectures, standard exams, readings, in-class discussions, or general office hours as Experiential Education.
3. Set "external_partner" to true ONLY when students explicitly engage with external clients, community organizations, or non-profits outside the classroom.
4. Respond ONLY in valid JSON as an object with an "items" list. If no EE is found, return {{"items": []}}.

EXAMPLE FORMAT:
{{
  "items": [
    {{
      "description": "Students work with a local non-profit to design a marketing strategy.",
      "external_partner": true,
      "ee_category": "Consulting Projects"
    }}
  ]
}}
"""

    raw_records, error_msg = call_ollama_json(
        prompt=prompt,
        json_schema=EXTRACTION_JSON_SCHEMA,
        preferred_key="items",
        item_marker_key="ee_category",
        course_code=course_code,
        max_retries=max_retries,
    )

    if error_msg is not None or raw_records is None:
        return None, error_msg or "Unknown extraction error", []

    validated_records: List[Dict[str, Any]] = []
    discarded_categories: List[str] = []

    for record in raw_records:
        cat = str(record.get("ee_category", "")).strip()
        if cat in VALID_EE_CATEGORIES:
            validated_records.append(
                {
                    "ee_category": cat,
                    "description": clean_text(record.get("description", "")),
                    "external_partner": parse_bool(record.get("external_partner", False)),
                }
            )
        else:
            discarded_categories.append(cat or "<empty>")
            logging.warning(f"Discarded unapproved category '{cat}' for {course_code}")

    return validated_records, None, discarded_categories


# --- CSV Management ---
def load_processed_courses(csv_path: Path) -> Set[str]:
    processed: Set[str] = set()
    if csv_path.exists():
        with open(csv_path, "r", newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                code = row.get("Course Code")
                if code and row.get("EE Category") != "ERROR":
                    processed.add(code)
    return processed


def clean_previous_errors_for_course(csv_path: Path, course_code: str) -> None:
    if not csv_path.exists():
        return

    rows: List[Dict[str, Any]] = []
    fieldnames = CSV_FIELDNAMES

    with open(csv_path, "r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames:
            fieldnames = list(reader.fieldnames)
        for row in reader:
            if not (row.get("Course Code") == course_code and row.get("EE Category") == "ERROR"):
                rows.append(row)

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def write_results(
    csv_path: Path,
    course_code: str,
    ee_records: Optional[List[Dict[str, Any]]],
    error_msg: Optional[str] = None,
    discarded_categories: Optional[List[str]] = None,
) -> None:
    clean_previous_errors_for_course(csv_path, course_code)
    file_exists = csv_path.exists()

    with open(csv_path, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        if not file_exists:
            writer.writeheader()

        if error_msg is not None or ee_records is None:
            writer.writerow(
                {
                    "Course Code": course_code,
                    "EE Category": "ERROR",
                    "Description": clean_text(error_msg or "Unknown error"),
                    "External Partner Present": False,
                }
            )
            return

        if not ee_records:
            none_desc = "No Experiential Education found in syllabus."
            if discarded_categories:
                joined = ", ".join(discarded_categories)
                none_desc = f"No approved EE found (discarded non-taxonomy labels: {joined})."
            writer.writerow(
                {
                    "Course Code": course_code,
                    "EE Category": "NONE",
                    "Description": clean_text(none_desc),
                    "External Partner Present": False,
                }
            )
            return

        for record in ee_records:
            writer.writerow(
                {
                    "Course Code": course_code,
                    "EE Category": record["ee_category"],
                    "Description": clean_text(record.get("description", "")),
                    "External Partner Present": parse_bool(record.get("external_partner", False)),
                }
            )


def process_directory(root_dir: Path) -> None:
    processed_courses = load_processed_courses(RESULTS_CSV)
    logging.info(f"Loaded {len(processed_courses)} already processed courses.")

    for course_code, filepath in iter_syllabus_files(root_dir):
        if course_code in processed_courses:
            logging.info(f"Skipping {course_code} (Already in results)")
            continue

        logging.info(f"Processing: {course_code} ({filepath.name})")
        text = extract_text(filepath)

        if not text:
            logging.warning(f"No text extracted from {filepath.name}. Logging as ERROR.")
            write_results(
                RESULTS_CSV,
                course_code,
                ee_records=None,
                error_msg="Could not extract text from file.",
            )
            continue

        ee_records, error_msg, discarded = analyze_syllabus_with_llm(text, course_code)
        write_results(
            RESULTS_CSV,
            course_code,
            ee_records=ee_records,
            error_msg=error_msg,
            discarded_categories=discarded,
        )

        if error_msg is None:
            processed_courses.add(course_code)
            count_label = len(ee_records) if ee_records else "NONE"
            logging.info(f"Successfully recorded {count_label} records for {course_code}")


if __name__ == "__main__":
    setup_logging(LOG_FILE)
    target_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("./")

    if target_path.exists():
        process_directory(target_path)
    else:
        logging.error(f"Directory {target_path} does not exist.")
