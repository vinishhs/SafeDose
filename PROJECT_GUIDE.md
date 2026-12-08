# SafeDose / Prescription Verifier — Project Guide

This document describes the repository as it exists today: its purpose, design, data, runtime flow, user interface, API, supporting tools, and known limitations. It is intended to be detailed enough for a developer to reproduce the current implementation. Where the repository does not record a fact (especially clinical data provenance), that absence is stated rather than filled in with a guess.

## 1. Project summary

SafeDose is a local, prototype clinical decision-support application for checking a prescription against a small, curated set of drug rules and patient information. A user enters prescription text or uploads a prescription image, enters age, allergies, and current medications, and receives a structured report with normalized drug names, known drug–drug interaction entries, dose-range comparisons, allergy matches, alternatives, and parsing/data gaps.

The backend is deterministic and dataset-driven. The decision engine does not call an LLM, a remote medical API, or a live drug database. OCR is a separate text extraction capability; extracted text is then subject to the same text parser and rule pipeline as manually entered text. This is a prototype and not a prescribing, diagnostic, or emergency-care system. Results depend on the completeness and correctness of the local JSON files and the quality of the supplied/OCR text.

## 2. User problem and solution

Medication review involves comparing prescribed drugs with a patient's existing medicines, dose instructions, and known allergies. The project packages a limited, explainable version of those checks into a two-part application:

1. A Streamlit interface gathers patient context and prescription input, optionally requests OCR, calls the API, and renders the response.
2. A FastAPI service validates the input, maps drug names to known dataset terms, executes independent rule checks, and returns structured JSON with evidence/source identifiers and unknown items where inputs or rules cannot be resolved.

The main design choice is that clinical assertions are stored in editable JSON datasets and the code applies explicit rules to them. The code does not synthesize interaction mechanisms, severity, or replacement therapies.

## 3. Repository map

```text
.
├── README.md                         # Quick local run instructions
├── PROJECT_WORKFLOW.md               # Earlier/current deterministic workflow notes
├── PROJECT_GUIDE.md                  # This complete implementation guide
├── clinical_audit_report.md          # Existing forensic code/audit notes
├── requirements.txt                  # Root environment dependencies
├── run-project.ps1                   # Starts API and Streamlit on Windows
├── backend/
│   ├── main.py                       # Active FastAPI app, CORS, router registration
│   ├── app/main.py                   # Compatibility re-export of backend.main:app
│   ├── app/ocr_processor.py          # API-side image preprocessing and Tesseract OCR
│   ├── app/models.py                 # Legacy schemas; not used by active API routes
│   ├── api/routes.py                 # POST /verify and POST /extract-text
│   ├── models/schemas.py             # Active Pydantic request/response models
│   ├── services/
│   │   ├── data_loader.py            # Cached JSON readers
│   │   ├── normalization_service.py  # Text drug extraction and name mapping
│   │   ├── patient_service.py        # Age category, current medicines, allergies
│   │   ├── interaction_service.py    # Pair lookup in interaction dataset
│   │   ├── dosage_service.py         # Dose/frequency parsing and range checks
│   │   ├── recommendation_service.py # Dataset alternative lookup/filtering
│   │   └── safety_service.py         # Overall status aggregation
│   └── data/
│       ├── interactions.json
│       ├── dosage_rules.json
│       ├── allergy_map.json
│       └── alternatives.json
├── frontend/app.py                  # Streamlit user interface and API client
├── scripts/
│   ├── run_regression_tests.py       # JSON scenario runner using FastAPI TestClient
│   ├── validate_cases.py             # Supporting case validation utility
│   └── validate_alternatives.py      # Supporting alternative-data validation utility
├── backend/scripts/run_regression_tests.py # Earlier/duplicate runner
├── tests/*.json                      # Scenario inputs and expected output counts/statuses
└── backend/tests/                    # Additional pytest-oriented tests and fixtures
```

`backend.app.main:app` remains the launcher target used by the README and PowerShell script; it imports and re-exports the active app from `backend.main`. `backend/app/models.py` is a legacy set of models. Current route validation and service code use `backend/models/schemas.py` instead.

## 4. Architecture and request sequence

```mermaid
flowchart LR
  U[User] --> UI[Streamlit frontend]
  UI -->|image bytes| OCR[POST /extract-text]
  OCR --> T[Tesseract + OpenCV/Pillow preprocessing]
  T --> UI
  UI -->|patient + prescription text| API[POST /verify]
  API --> X[Extract known drug terms]
  X --> N[Normalize names and merge current medicines]
  N --> I[Interaction rules]
  N --> D[Dosage rules]
  N --> A[Allergy map]
  I --> R[Alternative lookup and interaction filter]
  D --> R
  A --> R
  I --> S[Safety status]
  D --> S
  A --> S
  S --> J[Structured JSON response]
  R --> J
  J --> UI
  DB[(Local JSON datasets)] -. read by .-> N
  DB -. read by .-> I
  DB -. read by .-> D
  DB -. read by .-> A
  DB -. read by .-> R
```

For `POST /verify`, the active sequence is:

1. Pydantic parses `VerifyRequest`: patient age/gender, allergies, current medications, optional conditions, a list of explicit `DrugInput` objects, and optional `prescription_text` or `text_input`.
2. The route chooses `prescription_text` when provided, otherwise `text_input`, and extracts recognized drug terms from that text. Explicit `drugs` and extracted drugs are combined.
3. If the combined prescribed-drug list is empty, a request-level `UnknownItem` is recorded.
4. Prescribed drugs and current medications are normalized. Unrecognized names are excluded from normalized drugs and reported as unknowns.
5. Age is grouped as child (<18), adult (18–65 inclusive), or elderly (>65).
6. The engine checks every distinct normalized drug pair against `interactions.json`.
7. It parses each applicable dose/frequency into mg/day and compares it with the corresponding age-group bounds in `dosage_rules.json`.
8. It checks each supplied allergy against `allergy_map.json` and compares mapped drugs with all normalized prescribed/current drugs.
9. If a drug participated in an interaction or triggered a dose/allergy issue, configured alternatives may be considered. The current validator filters candidates when any candidate–other-drug interaction entry exists.
10. The safety service calculates the status and the route returns all findings and unknowns, de-duplicating identical unknown records.

JSON files are loaded by `data_loader.py` from `backend/data/`. Each loader uses a one-entry `lru_cache`; edits to data files generally require restarting the Python process to ensure fresh content.

## 5. Data and provenance

### What the project stores

| File | Shape and use |
|---|---|
| `backend/data/interactions.json` | Object keyed by a drug pair joined with `|`. Values contain `severity`, `mechanism`, `effect`, `recommendation`, and `source_id`. The active file contains 23 pair entries. |
| `backend/data/dosage_rules.json` | Object keyed by normalized generic drug names, with `adult`, `child`, and/or `elderly` ranges, `min`, `max`, severity settings, optional recommendation, and `source_id`. It also carries `_brand_to_generic` name mappings. There are 18 drug rule entries plus the mapping metadata. |
| `backend/data/allergy_map.json` | Object keyed by allergy labels (currently `penicillin` and `nsaid`), mapping each label to drug names, severity, recommendation, and source ID. |
| `backend/data/alternatives.json` | Object keyed by original drug, containing candidate replacement drugs, explanatory reason strings, and source IDs. |

### Where the data came from

The repository contains no bibliographic references, URLs, licensing notes, import scripts, source database identifier, or per-rule evidence trail establishing where the clinical values were obtained. Current `source_id` values generally point back to the JSON filename itself, not to an external clinical publication. Therefore, the original external provenance of the embedded clinical data cannot be established from this project. Do not represent these data as verified, current, comprehensive, or sourced from a specific authority without independently tracing and documenting every rule.

The scenario data under `tests/` are project test fixtures; they are not clinical source datasets. `clinical_audit_report.md` is an internal repository audit, not a clinical reference. No remote data ingestion occurs at runtime.

### How the data is used

* The dosage dataset's generic names and brand map contribute to the set of terms that can be extracted or normalized.
* The interaction file contributes pairwise alerts only when a listed pair is present. An absent pair currently creates no interaction alert and no unknown item; absence is not evidence that a pair is safe.
* The dosage file contributes numeric ranges, not a patient-specific prescription calculation. The service parses a single dose and frequency and compares total mg/day to the configured bounds.
* The allergy map contributes alerts only for exact lowercased allergy keys and configured drug mappings.
* The alternatives file contributes suggestions for drugs identified as problematic by interaction, dosage, or allergy findings. The candidate is filtered against listed interactions with the other normalized drugs.
* `source_id` fields are returned so the UI/API consumer can trace which local data entry supplied the rule, though current IDs are usually filenames rather than authoritative citations.

## 6. Drug extraction and normalization details

`normalization_service.py` builds known terms from dosage-rule names, alternative keys and candidates, both names in interaction pairs, and drugs in allergy-map values. It cleans names by replacing punctuation with spaces, collapsing whitespace, trimming, and lowercasing.

Normalization order:

1. Apply `_brand_to_generic` mappings from `dosage_rules.json`, plus hardcoded aliases `atorva → atorvastatin` and `clarithro → clarithromycin`.
2. Accept an exact cleaned match against the dataset-derived known-drug set.
3. If RapidFuzz is installed, use WRatio at score ≥82, then partial ratio at ≥88. If not, use `difflib.get_close_matches` at cutoff 0.82, then a unique prefix match for input prefixes at least five characters long.
4. Otherwise return `UNKNOWN` and produce an unknown drug record.

Text extraction sorts known terms longest-first, finds case-insensitive whole-word occurrences, and avoids repeating the same generic drug. If no terms are found in the first pass, it tokenizes text and tries to normalize each token. For each detected name, a window of up to 80 characters after the term is searched for a dose (`number + mg/g`) and a frequency phrase. Grams in this extraction path are converted to milligrams. Parsed prescriptions should be reviewed because free text and OCR may be ambiguous, and this is not a general-purpose medical language parser.

Explicit drug inputs may include `dosage` and `frequency` separately. Current medication names are normalized and included in interaction and allergy checks; when their dose/frequency is missing, dosage checking is skipped for them.

## 7. Rule behavior

### Interactions

The engine creates all unique pairs of normalized names and checks direct, reverse, and alphabetically sorted `drug_a|drug_b` keys. A listed entry becomes an `InteractionAlert` using the data's severity, mechanism, effect, recommendation, and source ID. A listed entry with absent/unknown severity also creates an unknown. A pair absent from the dataset is silently ignored by the current `interaction_service.py` implementation.

### Dosage

`dosage_service.py` supports dose units `mg` and `g`. Frequency multipliers include once/daily/OD, twice/BID, three times/TID/thrice, four times/QID, five/six times daily, and interval forms Q6h/Q8h/Q12h or every 6/8/12 hours. The parsed daily total is dose × administrations per day. If no frequency is parsed, the service assumes once per day. If a required dose cannot be parsed, a dosage unknown is emitted for prescription drugs. Missing drug/age rules or incomplete ranges also produce unknowns. For an elderly patient, adult rules are used as fallback where an elderly range is absent and trace metadata records that fallback.

The stored range values are used literally. The code does not account for route, formulation, body weight, kidney/liver function, indication, duration, titration, labs, or whether a listed dose is clinically appropriate for a particular person.

### Allergies

Allergy labels are stripped and lowercased, then matched exactly in `allergy_map.json`. An unmapped allergy produces an unknown. A configured allergy emits an alert for each mapped drug present in the normalized prescription/current medication set.

### Alternatives

Alternatives are considered only for drugs appearing in interaction alerts, dosage issues, or allergy alerts. Configured candidates are not returned if an interaction pair exists between that candidate and any other current normalized drug. If no pair entry exists, current code accepts the candidate; it does not require explicit evidence that the candidate is safe. The reason and source ID are copied from the alternatives dataset. This implementation detail is important: `validation_status="safe"` means only “no matching interaction entry was found by this limited filter,” not clinically established safety.

### Overall safety status — implementation detail

`safety_service.compute_safety` currently returns `unsafe` if any interaction has severity `high`; returns `caution` if there is a moderate interaction or any dosage issue or allergy alert; otherwise returns `safe`. Although the function accepts `unknowns`, it does not inspect them. Consequently, an API response can contain unknown items while its top-level `safety` is still `safe`. Also, configured high allergy/dose severities do not independently cause `unsafe` in this implementation; any allergy alert or dosage issue results in `caution` unless a high interaction is present. This differs from some broader claims in `PROJECT_WORKFLOW.md`, which describe unknowns driving the overall status. The code is the source of truth for current runtime behavior.

## 8. API contract

### `GET /`

Returns a small service status object and identifies the medical logic as deterministic dataset rules.

### `POST /verify`

Example request:

```json
{
  "patient": {
    "age": 45,
    "gender": "female",
    "allergies": ["nsaid"],
    "current_medications": ["warfarin"],
    "conditions": []
  },
  "drugs": [],
  "prescription_text": "ibuprofen 200mg twice daily"
}
```

`text_input` is accepted as an alternative text field for compatibility with the frontend. `drugs` can contain objects such as `{"name":"paracetamol","dosage":"500mg","frequency":"twice daily"}`.

The response contains:

* `safety`: `safe`, `caution`, `unsafe`, or `unknown` (schema allows `unknown`, though the active safety function does not currently produce it).
* `normalized_drugs`: original and canonical names, dose/frequency text, calculated mg/day, source, and trace data.
* `interactions`, `dosage_issues`, `allergy_alerts`: structured findings with severity and recommendation/source fields.
* `alternatives`: suggested candidate, reason, validation status, source ID.
* `unknowns`: unresolved drug names, missing dose rules, unknown allergy labels, unparsed doses, empty prescriptions, and related gaps.

FastAPI's generated interactive API documentation is available at `/docs` while the backend is running.

### `POST /extract-text`

Accepts multipart form data with an `image_file` upload. It returns `{"success": true, "extracted_text": "..."}` on success, `503` if OCR imports are unavailable, or `500` with an error message if processing fails. OCR produces text only; the caller then submits that text separately to `/verify`.

## 9. OCR implementation

The active API OCR processor opens image bytes with Pillow, converts the image to a NumPy array, converts RGB images to grayscale using OpenCV, applies Otsu binary thresholding and a median blur, and calls `pytesseract.image_to_string` with page segmentation mode 6. It searches for `tesseract` on PATH and falls back to `C:\Program Files\Tesseract-OCR\tesseract.exe` on Windows.

The Streamlit frontend first calls the API OCR endpoint; if that request fails, its local OCR helper is available as fallback. The local helper uses OpenCV denoising, thresholding, and morphology before Tesseract. Tesseract itself must be installed separately; Python package installation alone may not provide its executable. OCR text is editable in the UI before analysis.

## 10. Frontend behavior

`frontend/app.py` creates the SafeDose Streamlit page, gathers age, gender, conditions, allergies, current medication strings, and either manual text or an uploaded image. Comma-separated patient fields are converted to lists; common negative/no-entry values become empty lists. Image upload shows a preview and offers text extraction. Extracted text can be edited, then the Analyze Prescription action sends patient context and text to `http://localhost:8000/verify`.

The results screen displays overall status, extracted/normalized drug names and dose text, dosage findings, allergy alerts, interaction signals, alternatives, unknown data, and an optional raw API response. The client uses fixed localhost URLs, matching the documented local run setup.

## 11. Run locally

The existing virtual environment is expected at `.venv` by the launcher. From PowerShell:

```powershell
.\run-project.ps1
```

This starts Uvicorn on `http://127.0.0.1:8000` and Streamlit on `http://127.0.0.1:8501`. Alternatively start each process in a separate terminal:

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
.\.venv\Scripts\python.exe -m streamlit run frontend\app.py --server.port 8501
```

Python dependencies are listed at the root and in component-specific requirements files. The root file includes FastAPI, Uvicorn, Pydantic, Streamlit, Requests, Pillow, OCR libraries, NumPy, RapidFuzz, and transformer-related packages. The current deterministic rule path does not use Transformers or Torch. OCR additionally requires the system Tesseract executable. CORS is configured for localhost and 127.0.0.1 on port 8501.

## 12. Tests and validation assets

The root regression runner `scripts/run_regression_tests.py` discovers every `tests/*.json`, sends each case through an in-process FastAPI `TestClient`, and checks whichever expected fields are provided (status and counts of interactions, dose issues, allergy alerts, alternatives, and unknowns). Test data covers normalization/unknown drug handling, dose parsing and boundaries, interactions, allergies, brand aliases, current medications, and elderly fallback. The repository also has backend pytest files and a second runner under `backend/scripts/`.

The test JSON files currently contain 27 scenario records across the root `tests/` directory (some cases are duplicated in `interaction_tests.json` / other compatibility files). Fixture expectations describe software behavior, not authoritative medical truth. `scripts/validate_alternatives.py` checks that alternative originals and candidates are known dosage-rule names, candidates are unique per original, and reasons are populated.

To run the root regression suite:

```powershell
.\.venv\Scripts\python.exe scripts\run_regression_tests.py
```

To validate alternative data:

```powershell
.\.venv\Scripts\python.exe scripts\validate_alternatives.py
```

This guide was prepared from source inspection and does not claim that the tests were executed as part of its creation.

## 13. What is implemented

* Local FastAPI backend and Streamlit frontend, with a PowerShell launcher.
* Typed request and response schemas for the active API.
* Text-based known-drug extraction, generic/brand alias mapping, exact and fuzzy matching, and unknown-drug reporting.
* Combination with patient current medications for pairwise interaction and allergy checks.
* Age categories and age-specific configured daily dose bounds, including elderly-to-adult fallback.
* Configurable JSON interaction, dosage, allergy, and alternative datasets.
* OCR endpoint and UI integration with API-first/local fallback strategy.
* Regression fixtures and helper scripts for scenario/data validation.
* Structured response details and local source identifiers for explaining findings.

## 14. Known gaps and constraints

These are observed limits of the current code/data, not future promises:

* Clinical-data provenance and licensing are not recorded in the repository; several source IDs name only the JSON file.
* The datasets are small and incomplete. Unlisted interactions are silently omitted; the system cannot infer that an unlisted combination is safe.
* Overall status ignores `unknowns`, and severity aggregation is narrower than the response schema and some workflow documentation imply.
* Alternative filtering treats missing interaction entries as passing its filter and labels the result `safe`; it does not establish clinical safety.
* Dose parsing assumes a simple single dose and frequency, assumes once daily if no frequency can be parsed, and compares a daily total to static ranges. It does not model route, formulation, duration, indication, weight, organ function, or lab results.
* The parser is a known-name and nearby-regex parser, not a full prescription understanding system. OCR errors can alter drug names, doses, or schedules.
* Patient `conditions` and `gender` are accepted but do not currently influence the rule checks; the schema has no active weight field even though a legacy schema does.
* The frontend/API use fixed localhost endpoints, appropriate for the supplied local setup but not configured for deployment.
* There is no database, authentication, user management, audit log, persistence, or external clinical data synchronization in the active implementation.
* `backend/app/models.py`, transformer dependencies, duplicate runner files, and some older notes belong to legacy/supporting project history and are not part of the active `/verify` clinical pipeline.

## 15. Reproduction checklist

To create a functionally equivalent project from scratch:

1. Create a Python project with `backend`, `frontend`, `scripts`, `tests`, and `backend/data` packages/directories.
2. Add a FastAPI app with CORS for the local Streamlit origin and Pydantic request/response models matching section 8.
3. Implement JSON loaders for four local datasets and cache them for the process lifetime.
4. Construct the recognized-drug vocabulary from dosage rules, alternatives, interaction pairs, and allergy mappings. Implement cleaning, brand aliases, exact match, fuzzy matching with the stated thresholds, and unknown reporting.
5. Implement prescription-text term extraction with longest-match-first and nearby dose/frequency parsing; merge extracted and explicit drugs with current medications.
6. Implement the age categorization, interaction pair lookup, daily dose calculation/range checks, and allergy-key mapping described above.
7. Implement alternative selection for flagged drugs and its current pair-entry filter, then combine findings into the status using the behavior documented in section 7.
8. Return the structured response, including normalization traces and unknown items.
9. Build a Streamlit form with patient fields, text input, image upload/OCR, API calls, and report panels.
10. Add scenario JSON files and a TestClient-based runner that checks expected response fields. Keep test fixtures clearly separate from clinical evidence.
11. Install Python requirements and the external Tesseract executable, then start Uvicorn and Streamlit on ports 8000 and 8501.
12. Before any real clinical use, independently source, review, cite, license, and validate every clinical dataset entry, then revise conservative handling of missing data and the safety-status/alternative semantics.

## 16. Related documentation

* `README.md` — shortest local startup instructions.
* `PROJECT_WORKFLOW.md` — concise account of the deterministic workflow and data files; some claims differ from current code, as called out above.
* `clinical_audit_report.md` — detailed earlier structural and behavior audit; check claims against active source where code has changed.

