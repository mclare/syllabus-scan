"""Pass 2: Skeptical QA verification and reclassification of candidate Brock EE claims."""

import csv
import json
import sys
import logging
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ee_common import (
    EE_CATEGORIES_WITH_DEFINITIONS,
    EE_CATEGORY_LIST,
    EXTERNAL_PARTNER_REQUIRED_CATEGORIES,
    MAX_CHAR_LIMIT,
    VALID_EE_CATEGORIES,
    call_ollama_json,
    clean_text,
    extract_text,
    iter_syllabus_files,
    parse_bool,
    setup_logging,
)

INPUT_CSV = Path("./ee_results.csv")
OUTPUT_CSV = Path("./verified_ee_results.csv")
LOG_FILE = Path("./verification.log")

CSV_FIELDNAMES = [
    "Course Code",
    "Original Category",
    "Verified Category",
    "Is Valid",
    "External Partner Present",
    "Activity Description",
    "Auditor Reason",
]

# Property order places 'audit_reason' BEFORE 'is_valid' and 'verified_category'
# so autoregressive generation completes reasoning prior to committing to a verdict.
AUDIT_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "audits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "original_category": {"type": "string"},
                    "description": {"type": "string"},
                    "has_external_partner": {"type": "boolean"},
                    "audit_reason": {"type": "string"},
                    "is_valid": {"type": "boolean"},
                    "verified_category": {
                        "type": "string",
                        "enum": EE_CATEGORY_LIST + ["NONE"],
                    },
                },
                "required": [
                    "original_category",
                    "description",
                    "has_external_partner",
                    "audit_reason",
                    "is_valid",
                    "verified_category",
                ],
            },
        }
    },
    "required": ["audits"],
}


def enforce_audit_consistency(item: Dict[str, Any], course_code: str) -> Dict[str, Any]:
    """Enforces deterministic cross-field invariants between reason, partner status, and category."""
    orig_cat = clean_text(item.get("original_category", "UNKNOWN")) or "UNKNOWN"
    v_cat = clean_text(item.get("verified_category", "NONE")) or "NONE"
    is_valid = parse_bool(item.get("is_valid", False))
    has_partner = parse_bool(item.get("has_external_partner", False))
    desc = clean_text(item.get("description", ""))
    reason = clean_text(item.get("audit_reason", ""))

    if not is_valid or v_cat == "NONE":
        is_valid = False
        v_cat = "NONE"
    elif v_cat not in VALID_EE_CATEGORIES:
        logging.warning(f"Auditor returned non-standard category '{v_cat}' for {course_code}. Marking invalid.")
        is_valid = False
        reason = f"Category '{v_cat}' is not in the approved 20 EE categories. {reason}".strip()
        v_cat = "NONE"
    elif v_cat in EXTERNAL_PARTNER_REQUIRED_CATEGORIES and not has_partner:
        logging.info(
            f"Rule override for {course_code}: '{v_cat}' requires external partner, but has_external_partner=False."
        )
        is_valid = False
        reason = (
            f"Rejected via partner rule: '{v_cat}' requires an explicit external partner, "
            f"which was absent. {reason}"
        ).strip()
        v_cat = "NONE"

    return {
        "original_category": orig_cat,
        "verified_category": v_cat,
        "is_valid": is_valid,
        "has_external_partner": has_partner,
        "description": desc,
        "audit_reason": reason,
    }


def audit_claims_with_llm(
    text: str,
    course_code: str,
    claims: List[Dict[str, Any]],
    max_retries: int = 2,
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    """Audits Pass 1 EE claims against strict Brock definitions and negative constraints."""
    truncated_text = text[:MAX_CHAR_LIMIT]
    claims_json = json.dumps(claims, indent=2)

    prompt = f"""You are an expert academic quality assurance auditor for Brock University.
A first-pass extraction tool flagged the following candidate Experiential Education (EE) records for course: {course_code}.

Candidate Claims:
{claims_json}

Strict Brock University EE Categories & Definitions:
{EE_CATEGORIES_WITH_DEFINITIONS}

<syllabus_text>
{truncated_text}
</syllabus_text>

Instructions:
1. Scrutinize each candidate claim against the syllabus text and the strict definitions above.
2. Verify whether the activity genuinely meets the definition. Be skeptical of false positives:
   - "Events": REJECT if it does not involve a clear external partner or community audience (standard class presentations or student panels do NOT count).
   - "Creative Performance or Exhibit": REJECT if it is an in-class presentation, recorded media submitted only to the instructor, or work shared only with classmates.
   - "Consulting Projects" / "Service Learning / Community-Based Projects": REJECT if there is no genuine external client, community organization, or non-profit explicitly mentioned in the syllabus.
   - Standard lectures, discussion forums, quizzes, reading reflections, term papers, and peer reviews are NOT EE.
3. Write "audit_reason" FIRST explaining the specific evidence in the syllabus before setting "is_valid" and "verified_category".
4. If an activity is legitimate EE under a different approved category, set "is_valid": true and reclassify "verified_category" to the proper category from the 20 approved options.
5. If an activity is NOT valid EE, set "is_valid": false and "verified_category": "NONE".

Respond ONLY in valid JSON as an object with an "audits" list matching this exact key order:
{{
  "audits": [
    {{
      "original_category": "Events",
      "description": "Short explanation of the activity",
      "has_external_partner": false,
      "audit_reason": "In-class presentation to peers only; no external partner or public community event mentioned.",
      "is_valid": false,
      "verified_category": "NONE"
    }}
  ]
}}
"""

    raw_audits, error_msg = call_ollama_json(
        prompt=prompt,
        json_schema=AUDIT_JSON_SCHEMA,
        preferred_key="audits",
        item_marker_key="verified_category",
        course_code=course_code,
        max_retries=max_retries,
    )

    if error_msg is not None or raw_audits is None:
        return None, error_msg or "Unknown audit error"

    validated_audits = [enforce_audit_consistency(item, course_code) for item in raw_audits]
    return validated_audits, None


# --- CSV Management ---
def load_claims(csv_path: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Loads active Pass 1 claims grouped by course code."""
    claims_by_course: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if csv_path.exists():
        with open(csv_path, "r", newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                cat = (row.get("EE Category") or "").strip()
                code = (row.get("Course Code") or "").strip()
                if code and cat and cat not in {"NONE", "ERROR", "UNKNOWN"}:
                    claims_by_course[code].append(
                        {
                            "ee_category": cat,
                            "description": row.get("Description", ""),
                            "external_partner": parse_bool(row.get("External Partner Present", False)),
                        }
                    )
    return claims_by_course


def load_verified_courses(csv_path: Path) -> Set[str]:
    """Loads completed courses while excluding ERROR rows so transient failures are retried."""
    verified: Set[str] = set()
    if csv_path.exists():
        with open(csv_path, "r", newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                code = row.get("Course Code")
                if code and row.get("Verified Category") != "ERROR":
                    verified.add(code)
    return verified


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
            if not (row.get("Course Code") == course_code and row.get("Verified Category") == "ERROR"):
                rows.append(row)

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def write_verified_results(
    csv_path: Path,
    course_code: str,
    audited_claims: Optional[List[Dict[str, Any]]],
    error_msg: Optional[str] = None,
) -> None:
    """Writes audited records with before/after tracking and non-destructive ERROR logging."""
    clean_previous_errors_for_course(csv_path, course_code)
    file_exists = csv_path.exists()

    with open(csv_path, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        if not file_exists:
            writer.writeheader()

        if error_msg is not None or audited_claims is None:
            writer.writerow(
                {
                    "Course Code": course_code,
                    "Original Category": "ERROR",
                    "Verified Category": "ERROR",
                    "Is Valid": False,
                    "External Partner Present": False,
                    "Activity Description": "Audit failed; queued for automatic retry on next run.",
                    "Auditor Reason": clean_text(error_msg or "Unknown error"),
                }
            )
            return

        if not audited_claims:
            writer.writerow(
                {
                    "Course Code": course_code,
                    "Original Category": "NONE",
                    "Verified Category": "NONE",
                    "Is Valid": False,
                    "External Partner Present": False,
                    "Activity Description": "No candidate claims were verified as valid EE.",
                    "Auditor Reason": "Auditor returned an empty claim list.",
                }
            )
            return

        for claim in audited_claims:
            writer.writerow(
                {
                    "Course Code": course_code,
                    "Original Category": claim["original_category"],
                    "Verified Category": claim["verified_category"],
                    "Is Valid": claim["is_valid"],
                    "External Partner Present": claim["has_external_partner"],
                    "Activity Description": claim["description"],
                    "Auditor Reason": claim["audit_reason"],
                }
            )


def run_verification(root_dir: Path) -> None:
    if not INPUT_CSV.exists():
        logging.error(f"Input file {INPUT_CSV} does not exist. Run extract_ee_syllabuses.py first.")
        return

    claims_by_course = load_claims(INPUT_CSV)
    verified_courses = load_verified_courses(OUTPUT_CSV)

    logging.info(
        f"Loaded {len(claims_by_course)} courses with active EE claims "
        f"({len(verified_courses)} already verified)."
    )

    for course_code, filepath in iter_syllabus_files(root_dir):
        if course_code in verified_courses or course_code not in claims_by_course:
            continue

        logging.info(f"Auditing course: {course_code} ({filepath.name})")
        text = extract_text(filepath)

        if not text:
            logging.warning(f"Could not extract text for {course_code} during audit. Logging as ERROR.")
            write_verified_results(
                OUTPUT_CSV,
                course_code,
                audited_claims=None,
                error_msg="Could not extract text from syllabus file.",
            )
            continue

        claims = claims_by_course[course_code]
        audited_results, error_msg = audit_claims_with_llm(text, course_code, claims)
        write_verified_results(
            OUTPUT_CSV,
            course_code,
            audited_claims=audited_results,
            error_msg=error_msg,
        )

        if error_msg is None:
            verified_courses.add(course_code)
            logging.info(f"Successfully audited {course_code}")


if __name__ == "__main__":
    setup_logging(LOG_FILE)
    target_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("./")

    if target_path.exists():
        run_verification(target_path)
    else:
        logging.error(f"Directory {target_path} does not exist.")
