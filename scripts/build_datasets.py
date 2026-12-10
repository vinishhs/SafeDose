#!/usr/bin/env python3
"""Deterministically merge locally supplied drug datasets into backend/data."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "backend" / "data"
RAW = ROOT / "raw_datasets"
TOP_100 = [
    drug.strip()
    for category in """
paracetamol,ibuprofen,diclofenac,naproxen,aceclofenac,aspirin,tramadol,celecoxib,mefenamic acid,etoricoxib
amoxicillin,clavulanic acid,azithromycin,clarithromycin,ciprofloxacin,levofloxacin,doxycycline,cefixime,ceftriaxone,metronidazole
amlodipine,telmisartan,losartan,ramipril,enalapril,metoprolol,atenolol,bisoprolol,hydrochlorothiazide,furosemide
metformin,glimepiride,gliclazide,sitagliptin,vildagliptin,dapagliflozin,empagliflozin,pioglitazone,insulin glargine,voglibose
warfarin,apixaban,rivaroxaban,dabigatran,clopidogrel,ticagrelor,enoxaparin,heparin,cilostazol,prasugrel
atorvastatin,rosuvastatin,pravastatin,simvastatin,fenofibrate,ezetimibe,nitroglycerin,digoxin,spironolactone,torsemide
pantoprazole,omeprazole,rabeprazole,esomeprazole,domperidone,ondansetron,ranitidine,famotidine,sucralfate,lactulose
salbutamol,montelukast,cetirizine,levocetirizine,fexofenadine,loratadine,budesonide,fluticasone,theophylline,ambroxol
sertraline,escitalopram,fluoxetine,amitriptyline,alprazolam,clonazepam,gabapentin,pregabalin,levetiracetam,phenytoin
levothyroxine,prednisolone,methylprednisolone,dexamethasone,methotrexate,allopurinol,tamsulosin,sildenafil,hydroxychloroquine,cholecalciferol
""".strip().splitlines()
    for drug in category.split(",")
]
ALIASES = {"acetaminophen": "paracetamol", "albuterol": "salbutamol", "amoxycillin": "amoxicillin"}


def norm(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", value.lower())).strip()


def read_json(name: str) -> dict:
    with (DATA / name).open(encoding="utf-8") as f:
        value = json.load(f)
    if not isinstance(value, dict):
        raise ValueError(f"{name} must contain a JSON object")
    return value


def zip_file(fragment: str) -> Path:
    matches = sorted(RAW.glob(fragment))
    if len(matches) != 1:
        raise FileNotFoundError(f"Expected one archive matching {fragment!r}, found {len(matches)}")
    return matches[0]


def rxnorm_aliases() -> dict[str, str]:
    """Resolve only exact top-generic RxNorm ingredient concepts and their synonyms."""
    path = zip_file("rxnorm/*.zip")
    with zipfile.ZipFile(path) as archive:
        member = next(n for n in archive.namelist() if n.endswith("RXNCONSO.RRF"))
        cuis: dict[str, str] = {}
        with archive.open(member) as stream:
            for line in io.TextIOWrapper(stream, encoding="utf-8"):
                cols = line.rstrip("\r\n|").split("|")
                if len(cols) > 14 and cols[11] == "RXNORM" and cols[12] in {"IN", "PIN"}:
                    key = norm(cols[14])
                    if key in TOP_100:
                        cuis[cols[0]] = key
        terms: dict[str, set[str]] = defaultdict(set)
        with archive.open(member) as stream:
            for line in io.TextIOWrapper(stream, encoding="utf-8"):
                cols = line.rstrip("\r\n|").split("|")
                if len(cols) > 14 and cols[0] in cuis and cols[11] == "RXNORM":
                    terms[norm(cols[14])].add(cuis[cols[0]])
    aliases = {term: next(iter(names)) for term, names in terms.items() if len(names) == 1}
    aliases.update({norm(k): v for k, v in ALIASES.items()})
    aliases.update({drug: drug for drug in TOP_100})
    return aliases


def iter_fda_results(path: Path) -> Iterator[dict]:
    """Incrementally decode objects from the large openFDA `results` array."""
    with zipfile.ZipFile(path) as archive:
        members = [n for n in archive.namelist() if n.lower().endswith(".json")]
        if len(members) != 1:
            raise ValueError(f"Expected one JSON member in {path.name}")
        with archive.open(members[0]) as binary:
            stream = io.TextIOWrapper(binary, encoding="utf-8")
            buffer = ""
            marker = re.compile(r'"results"\s*:\s*\[')
            while True:
                buffer += stream.read(1024 * 1024)
                match = marker.search(buffer)
                if match:
                    buffer = buffer[match.end():]
                    break
                if not buffer:
                    raise ValueError(f"No results array in {path.name}")
                buffer = buffer[-64:]
            decoder = json.JSONDecoder()
            while True:
                buffer = buffer.lstrip()
                while buffer.startswith(","):
                    buffer = buffer[1:].lstrip()
                if buffer.startswith("]"):
                    return
                try:
                    item, end = decoder.raw_decode(buffer)
                except json.JSONDecodeError:
                    more = stream.read(1024 * 1024)
                    if not more:
                        raise ValueError(f"Truncated results array in {path.name}")
                    buffer += more
                    continue
                if isinstance(item, dict):
                    yield item
                buffer = buffer[end:]


def fda_provenance(aliases: dict[str, str]) -> dict[str, set[str]]:
    found: dict[str, set[str]] = defaultdict(set)
    archives = sorted((RAW / "openfda").glob("drug-label-*.json.zip"))
    if len(archives) != 14:
        raise FileNotFoundError(f"Expected 14 openFDA archives, found {len(archives)}")
    for index, path in enumerate(archives, 1):
        count = 0
        for record in iter_fda_results(path):
            count += 1
            section = record.get("openfda") or {}
            names = section.get("generic_name", []) + section.get("substance_name", [])
            for name in names:
                drug = aliases.get(norm(str(name)))
                if drug and record.get("set_id"):
                    found[drug].add(str(record["set_id"]))
        print(f"openFDA {index:02d}/14: {count:,} records")
    return found


def ddi_candidates(aliases: dict[str, str]) -> tuple[dict, int]:
    path = zip_file("ddi/*.zip")
    with zipfile.ZipFile(path) as archive:
        member = next(n for n in archive.namelist() if n.endswith("ddi_pubchem_resolved_qc_with_atc.csv"))
        pairs: dict[str, dict] = {}
        eligible = 0
        mention_terms: dict[str, set[str]] = defaultdict(set)
        for term, generic in aliases.items():
            mention_terms[generic].add(term)
        with archive.open(member) as stream:
            rows = csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig"))
            for row in rows:
                if row.get("drop_reason", "").strip() or row.get("drug1_non_drug_flag", "").upper() == "TRUE" or row.get("drug2_non_drug_flag", "").upper() == "TRUE":
                    continue
                left = aliases.get(norm(row.get("drug1_standardized_name", "")))
                right = aliases.get(norm(row.get("drug2_standardized_name", "")))
                if not left or not right or left == right:
                    continue
                sentence = norm(row.get("sentence", ""))
                # QC resolution alone is insufficient when the sentence describes other drugs.
                if not all(
                    any(re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", sentence) for term in mention_terms[drug])
                    for drug in (left, right)
                ):
                    continue
                eligible += 1
                key = "|".join(sorted((left, right)))
                entry = pairs.setdefault(key, {"labels": set(), "sentences": set(), "sources": set()})
                label = row.get("interaction_label", "").strip().lower()
                source_id = row.get("source_interaction_id", "").strip()
                sentence = row.get("sentence", "").strip()
                if label:
                    entry["labels"].add(label)
                if sentence:
                    entry["sentences"].add(sentence)
                if source_id:
                    entry["sources"].add(source_id)
    return pairs, eligible


def active_brand_map(aliases: dict[str, str]) -> tuple[dict[str, str], dict[str, str], int, set[str], set[str]]:
    path = zip_file("indian_brands/*.zip")
    candidates: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    combination_brands: set[str] = set()
    source_brands: set[str] = set()
    with zipfile.ZipFile(path) as archive:
        member = next(n for n in archive.namelist() if n.endswith("A_Z_medicines_dataset_of_India.csv"))
        with archive.open(member) as stream:
            rows = csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig"))
            active = 0
            for row in rows:
                brand = norm(row.get("name", ""))
                if brand:
                    source_brands.add(brand)
                if row.get("Is_discontinued", "").strip().upper() != "FALSE":
                    continue
                active += 1
                components = []
                for field in ("short_composition1", "short_composition2"):
                    raw = row.get(field, "")
                    text = norm(re.sub(r"\([^)]*\)", " ", raw))
                    if text:
                        components.append(text)
                if brand and (row.get("short_composition2", "").strip() or
                              re.search(r"[+,;/]", row.get("short_composition1", ""))):
                    combination_brands.add(brand)
                if len(components) != 1:
                    continue
                generic = aliases.get(components[0])
                if generic and brand:
                    candidates[brand][generic].add(str(row.get("id", "")).strip())
    mapping, provenance = {}, {}
    for brand, targets in candidates.items():
        if brand in combination_brands or len(targets) != 1:
            continue
        generic, ids = next(iter(targets.items()))
        mapping[brand] = generic
        source_ids = sorted(source_id for source_id in ids if source_id)
        provenance[brand] = "A_Z_medicines_dataset_of_India.csv#" + ",".join(source_ids)
    return mapping, provenance, active, source_brands, combination_brands


def merge_brand_maps(aliases: dict[str, str], indian_map: dict[str, str], indian_sources: dict[str, str],
                     source_brands: set[str], existing: dict[str, str], existing_sources: dict) -> tuple[dict, dict]:
    # Rebuild source-derived aliases so a newly detected combination collision removes old mappings.
    mapping = {key: value for key, value in existing.items() if key not in source_brands}
    provenance = {key: value for key, value in existing_sources.items() if key in mapping}
    for key in mapping:
        provenance.setdefault(key, {"source_id": "legacy:dosage_rules._brand_to_generic"})
    for brand, generic in indian_map.items():
        mapping[brand] = generic
        provenance[brand] = {"source_id": indian_sources[brand]}
    for alias, generic in sorted(aliases.items()):
        if not alias or generic not in TOP_100:
            continue
        current = mapping.get(alias)
        if current and current != generic:
            if alias in TOP_100:
                mapping[alias] = alias
                provenance[alias] = {"source_id": "RxNorm:RXNCONSO.RRF"}
            else:
                mapping.pop(alias, None)
                provenance.pop(alias, None)
            continue
        mapping[alias] = generic
        source_id = "curated_aliases:build_datasets.py" if alias in {norm(k) for k in ALIASES} else "RxNorm:RXNCONSO.RRF"
        provenance[alias] = {"source_id": source_id}
    return mapping, provenance


def build(dry_run: bool) -> None:
    if len(TOP_100) != 100 or len(set(TOP_100)) != 100:
        raise ValueError("TOP_100 must contain 100 distinct generic names")
    names = ("allergy_map.json", "alternatives.json", "dosage_rules.json", "interactions.json")
    baseline = {name: read_json(name) for name in names}
    aliases = rxnorm_aliases()
    # Ensure every requested canonical name is mapped to itself, without fuzzy matching.
    aliases.update({drug: drug for drug in TOP_100})
    print(f"RxNorm exact ingredient aliases: {len(aliases):,}")
    fda = fda_provenance(aliases)
    ddi, eligible_rows = ddi_candidates(aliases)
    brands, brand_sources, active_brands, source_brands, combination_brands = active_brand_map(aliases)

    output = {name: dict(value) for name, value in baseline.items()}
    dosage = output["dosage_rules.json"]
    added_rules = 0
    for drug in TOP_100:
        if drug in dosage:
            continue
        ids = sorted(fda.get(drug, ()))
        source = "openFDA:set_id=" + ",".join(ids[:5]) if ids else "openFDA:no_exact_set_id_match"
        dosage[drug] = {
            age: {"status": "unverified", "source_id": source}
            for age in ("adult", "child", "elderly")
        }
        added_rules += 1
    previous_map = dosage.get("_brand_to_generic", {})
    if not isinstance(previous_map, dict):
        raise ValueError("dosage_rules._brand_to_generic must be an object")
    previous_sources = dosage.get("_brand_provenance", {})
    if not isinstance(previous_sources, dict):
        raise ValueError("dosage_rules._brand_provenance must be an object")
    combined_brands, combined_sources = merge_brand_maps(
        aliases, brands, brand_sources, source_brands, previous_map, previous_sources
    )
    dosage["_brand_to_generic"] = combined_brands
    dosage["_brand_provenance"] = combined_sources

    interactions = output["interactions.json"]
    existing_pairs = {"|".join(sorted(key.split("|"))) for key in interactions if "|" in key}
    added_pairs = 0
    labels_seen: set[str] = set()
    for key, item in sorted(ddi.items()):
        labels = sorted(item["labels"])
        labels_seen.update(labels)
        if key in existing_pairs:
            continue
        # The source provides effect labels, not validated severity grades: fail closed.
        label_severity = {label: "high" for label in labels}
        label_severity.setdefault("", "high")
        selected = labels[0] if labels else "unmapped"
        interactions[key] = {
            "severity": label_severity.get(selected, "high"),
            "mechanism": "DDI source label: " + selected,
            "effect": min(item["sentences"]) if item["sentences"] else selected,
            "recommendation": "Unverified interaction severity; pharmacist review required.",
            "source_id": "DDI_2026:" + ",".join(sorted(item["sources"])),
            "provenance": {"dataset": "DDI_2026_final_data_files", "interaction_labels": labels},
        }
        added_pairs += 1
    # No ATC class match alone is enough to establish a safe substitution or allergy cross-reaction.

    summary = {
        "top_100": len(TOP_100),
        "existing_dosage_rules_preserved": sum(1 for drug in TOP_100 if drug in baseline["dosage_rules.json"]),
        "new_unverified_dosage_rules": added_rules,
        "openfda_drugs_with_set_id_matches": sum(bool(fda.get(drug)) for drug in TOP_100),
        "active_indian_brand_rows": active_brands,
        "unique_unambiguous_brand_mappings": len(brands),
        "brand_mappings_total": len(combined_brands),
        "multi_ingredient_brand_names_excluded": len(combination_brands),
        "brand_provenance_entries": len(combined_sources),
        "ddi_eligible_rows": eligible_rows,
        "ddi_pairs_added": added_pairs,
        "ddi_labels_seen": len(labels_seen),
        "allergy_entries_added": 0,
        "alternative_entries_added": 0,
        "dry_run": dry_run,
    }
    for name, original in baseline.items():
        for key, value in original.items():
            if name == "dosage_rules.json" and key in {"_brand_to_generic", "_brand_provenance"}:
                continue  # These generated indexes are rebuilt from source records each run.
            if output[name].get(key) != value:
                raise ValueError(f"Existing entry changed: {name}:{key}")
    for value in output.values():
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    print("Build summary:")
    print(json.dumps(summary, indent=2, sort_keys=True))
    if dry_run:
        return
    for name, value in output.items():
        if value == baseline[name]:
            continue
        DATA.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=DATA, delete=False) as tmp:
            json.dump(value, tmp, ensure_ascii=False, indent=2, sort_keys=True)
            tmp.write("\n")
            temp_path = Path(tmp.name)
        temp_path.replace(DATA / name)
    print("Wrote four validated JSON datasets.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="build and validate in memory without writing files")
    args = parser.parse_args()
    try:
        build(args.dry_run)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
