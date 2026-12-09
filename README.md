# Syllabus Scan: Brock University Experiential Education (EE) Syllabus Review Pipeline
Python script to use rights-control AI model to review and record elements from Brock University course syllabai. [Brock University has a syllabus template](https://brocku.ca/pedagogical-innovation/syllabus-template/), however instructors are not obliged to use it, only to meet the obligations of the [Faculty Handbook](https://brocku.ca/university-secretariat/faculty-handbook/section-3/#10.1_Duties_of_the_Instructor).

A two-pass Python pipeline for identifying, classifying, and auditing Experiential Education (EE) activities across course syllabuses (`.pdf`, `.docx`, `.html`, `.htm`) mapped strictly to Brock University's 20 official EE categories.

The pipeline separates **broad candidate discovery (Pass 1)** from **skeptical quality-assurance verification and reclassification (Pass 2)** to maximize recall without letting classroom activities or missing external-partner claims slip through as false positives.

...Or at least that's how it worked when this was written. See TODO.md for a rough roadmap.

## Architecture & Two-Pass Workflow

### Shared Core (`ee_common.py`)
* **Multi-Format Parsing & Sanitization:** Extracts text via `pdfplumber`, `python-docx` (reading interleaved paragraphs and tables in XML document order, deduplicating merged cells by XML identity, and capturing headers and textboxes), and `BeautifulSoup` (stripping `<script>`, `<style>`, and `<noscript>` tags), followed by Mojibake and whitespace cleanup.
* **Deterministic File Discovery:** Recursively scans `syllabus_*` files (case-insensitive) while ignoring `syllabus_table*` files and Word temporary lock files (`~$*`).
* **Structured Ollama Inference:** Calls Ollama's `/api/generate` endpoint with `temperature: 0`, `think: False`, output token caps (`num_predict`), JSON Schema enforcement (with automatic fallback to `"format": "json"` if rejected), and automatic retry on truncation (`done_reason == "length"`) or timeouts.

### Pass 1: Extraction (`extract_ee_syllabuses.py`)
* **Role:** High-recall curriculum analyst identifying candidate EE components from syllabus text.
* **Validation:** [Enforces Brock's 20 approved EE](https://brocku.ca/ccee/experiential-education/experiential-education-descriptions/) categories via JSON Schema enum and Python-side set checks, logging courses with no matches as `NONE` and API/read failures as `ERROR`.
* **Output:** `ee_results.csv` with columns: `Course Code`, `EE Category`, `Description`, `External Partner Present`.

### Pass 2: Audit & Reclassification (`verify_ee_syllabuses.py`)
* **Role:** Skeptical QA auditor reviewing candidate claims from `ee_results.csv` against the syllabus text and strict negative constraints (filtering out standard class presentations, non-public media assignments, routine coursework, and external-partner categories lacking external partners).
* **Reasoning & Rule Checks:** Generates `audit_reason` before `is_valid` and `verified_category`, reclassifies valid activities into their proper category when mislabeled, and enforces deterministic consistency rules.
* **Output:** `verified_ee_results.csv` with columns: `Course Code`, `Original Category`, `Verified Category`, `Is Valid`, `External Partner Present`, `Activity Description`, `Auditor Reason`.

---

## Prerequisites & Setup

1. **Python Dependencies:** Install `pdfplumber`, `python-docx`, `beautifulsoup4`, and `requests`.
2. **Ollama Runtime & Model:** Install and start [Ollama](https://ollama.com/) locally, then pull your target model (for example, `gemma4:12b-mlx` or `llama3.1:8b-instruct-q8_0`):
   ```bash
   ollama pull gemma4:12b-mlx
   ```

## Usage

From the repository directory, install the Python dependencies:

```bash
python3 -m pip install -r requirements.txt
```

Place syllabuses in a folder using filenames that start with `syllabus_`, for example
`syllabus_RELS101.pdf` or `syllabus_COSC2P03.docx`. The scripts recursively search the
target folder for supported `.pdf`, `.docx`, `.html`, and `.htm` files.

Run Pass 1 to extract candidate EE activities:

```bash
python3 extract_ee_syllabuses.py /path/to/syllabuses
```

This writes `ee_results.csv` and `processing.log` to the directory where you run the
command.

After extraction completes, run Pass 2 to audit and reclassify the candidates:

```bash
python3 verify_ee_syllabuses.py /path/to/syllabuses
```

This reads `ee_results.csv` from the current directory and writes
`verified_ee_results.csv` and `verification.log`.


## Environment Variables & Configuration

Currently in ee_config.yaml.

### Technical Configuration

Defaulting to gemma4:12b-mlx to be run on Apple silicon.

OLLAMA_MODEL: Model tag to run (defaults to "gemma4:12b-mlx" in ee_common.py)
.
OLLAMA_ENDPOINT: Ollama generate API URL (defaults to "http://localhost:11434/api/generate")

In ee_common.py, MAX_CONTEXT_TOKENS (12288), MAX_OUTPUT_TOKENS (2048), MAX_CHAR_LIMIT (36000), and TIMEOUT_SECONDS (600) can be tuned for your hardware and memory budget.

### Functional Configurations

ee_category_list Describes the categories of experiential education opportunities.

ee_categories_with_definitions defines the ee_category_list. It's a little more refined than [Brock University Senate approved experiential education definitions](https://brocku.ca/ccee/experiential-education/experiential-education-descriptions/) to prevent misidentification.


## Resumption & Error Handling

Both scripts track already-completed course codes from their output CSVs so interrupted runs can be resumed by re-running the same command. Rows logged with ERROR are excluded from the completed set and automatically retried on subsequent runs.