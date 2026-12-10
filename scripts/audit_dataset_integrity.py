#!/usr/bin/env python3
"""Static dataset and end-to-end safety edge-case audit (read-only)."""

from __future__ import annotations

import json
import sys
import csv
import io
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from build_datasets import (active_brand_map, merge_brand_maps, norm, rxnorm_aliases,
                            zip_file)  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services.normalization_service import normalize_drug  # noqa: E402

DATA = ROOT / "backend" / "data"
BACKUP = ROOT / ".venv" / ".dataset_backup_20261209_1"
FILES = ("allergy_map.json", "alternatives.json", "dosage_rules.json", "interactions.json")
failures: list[str] = []
checks = 0


def check(label: str, passed: bool, detail: str = "") -> None:
    global checks
    checks += 1
    print(f"[{ 'PASS' if passed else 'FAIL' }] {label}" + (f" — {detail}" if detail else ""))
    if not passed:
        failures.append(label)


def load(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must be a JSON object")
    return value


def one_brand(brand_map: dict[str, str], generic: str) -> str | None:
    names = sorted((brand for brand, target in brand_map.items() if target == generic), key=lambda x: (len(x), x))
    return names[0] if names else None


def verify(client: TestClient, drugs: list[str], age: int = 30, allergies: list[str] | None = None,
           dosage: tuple[str, str] | None = None) -> dict:
    inputs = [{"name": drug, **({"dosage": dosage[0], "frequency": dosage[1]} if dosage else {})} for drug in drugs]
    response = client.post("/verify", json={
        "prescription_text": "",
        "drugs": inputs,
        "patient": {"age": age, "gender": "unknown", "allergies": allergies or [], "current_medications": []},
    })
    response.raise_for_status()
    return response.json()


def main() -> int:
    print("Dataset Integrity & Safety Edge-Case Audit")
    print("Static checks")
    try:
        current = {name: load(DATA / name) for name in FILES}
        original = {name: load(BACKUP / name) for name in FILES}
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[FAIL] Cannot load datasets or required backup: {exc}")
        return 2

    expected_counts = {"allergy_map.json": 2, "alternatives.json": 4, "dosage_rules.json": 17, "interactions.json": 24}
    for name in FILES:
        old, new = original[name], current[name]
        preserved = all(new.get(key) == value for key, value in old.items())
        check(f"Golden baseline {name}", len(old) == expected_counts[name] and preserved,
              f"{sum(new.get(k) == v for k, v in old.items())}/{len(old)} original entries preserved")

    allergies = current["allergy_map.json"]
    alternatives = current["alternatives.json"]
    dosage = current["dosage_rules.json"]
    interactions = current["interactions.json"]
    bad_interactions = [key for key, entry in interactions.items()
                        if not isinstance(entry, dict) or not str(entry.get("source_id", "")).strip()]
    check("Interaction entries have object shape and provenance", not bad_interactions,
          f"invalid={bad_interactions[:5]}")
    bad_dosage = [drug for drug, rule in dosage.items() if drug != "_brand_to_generic" and
                  (not isinstance(rule, dict) or not rule or any(not isinstance(v, dict) or
                   not str(v.get("source_id", "")).strip() for v in rule.values()))]
    check("Dosage entries have bracket shape and provenance", not bad_dosage, f"invalid={bad_dosage[:5]}")
    bad_allergies = [key for key, entry in allergies.items()
                     if not isinstance(entry, dict) or not str(entry.get("source_id", "")).strip()]
    check("Allergy entries have object shape and provenance", not bad_allergies, f"invalid={bad_allergies[:5]}")
    for drug, entries in alternatives.items():
        if not isinstance(entries, list):
            check(f"Alternative list/provenance {drug}", False, "value is not a list")
        else:
            bad = [index for index, entry in enumerate(entries)
                   if not isinstance(entry, dict) or not str(entry.get("source_id", "")).strip()]
            check(f"Alternative list/provenance {drug}", not bad, f"invalid_entries={bad}")

    pairs = list(interactions)
    noncanonical = [key for key in pairs if len(key.split("|")) != 2 or key != "|".join(sorted(key.split("|"))) or
                    any(part != part.strip() or part != part.lower() or not part for part in key.split("|")) or
                    (len(key.split("|")) == 2 and key.split("|")[0] == key.split("|")[1])]
    canonical_pairs = ["|".join(sorted(key.split("|"))) for key in pairs if len(key.split("|")) == 2]
    duplicates = sorted({pair for pair in canonical_pairs if canonical_pairs.count(pair) > 1})
    legacy_noncanonical = {key for key in original["interactions.json"] if key in noncanonical}
    new_noncanonical = sorted(key for key in noncanonical if key not in original["interactions.json"])
    check("New interaction keys canonical; only preserved legacy exceptions remain",
          len(legacy_noncanonical) == 3 and not new_noncanonical and not duplicates,
          f"legacy_exemptions={sorted(legacy_noncanonical)}; new_noncanonical={new_noncanonical}; duplicate_pairs={duplicates}")

    old_dosage = original["dosage_rules.json"]
    new_drugs = sorted(key for key in dosage if not key.startswith("_") and key not in old_dosage)
    unverified_ok = len(new_drugs) == 84 and all(
        all(isinstance(dosage[drug].get(age), dict) and dosage[drug][age].get("status") == "unverified" and
            not any(isinstance(dosage[drug][age].get(bound), (int, float)) for bound in ("min", "max"))
            for age in ("adult", "child", "elderly")) for drug in new_drugs
    )
    check("84 new dosage entries are unverified with no numeric bounds", unverified_ok,
          f"new={len(new_drugs)}; verified status/bounds checked across all three age groups")

    old_interactions = original["interactions.json"]
    new_pairs = sorted(set(interactions) - set(old_interactions))
    ddi_ok = len(new_pairs) == 96 and all(
        isinstance(interactions[key], dict) and interactions[key].get("severity") == "high" and
        bool(str(interactions[key].get("effect", "")).strip()) and
        bool(str(interactions[key].get("source_id", "")).strip())
        for key in new_pairs
    )
    check("96 new DDI pairs conservatively severe and traceable", ddi_ok, f"new={len(new_pairs)}")

    brand_map = dosage.get("_brand_to_generic", {})
    no_empty = isinstance(brand_map, dict) and all(isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
                                                    for k, v in brand_map.items())
    check("Indian brand map has no empty keys or targets", no_empty, f"mappings={len(brand_map) if isinstance(brand_map, dict) else 0}")
    check("Brand targets are canonical dosage-rule keys", isinstance(brand_map, dict) and all(v in dosage for v in brand_map.values()))
    brand_provenance = dosage.get("_brand_provenance", {})
    has_brand_sources = isinstance(brand_provenance, dict) and all(
        isinstance(brand_provenance.get(brand), dict) and bool(str(brand_provenance[brand].get("source_id", "")).strip())
        for brand in brand_map
    )
    check("Every brand mapping has source-record provenance", has_brand_sources,
          f"provenance={len(brand_provenance) if isinstance(brand_provenance, dict) else 0}/{len(brand_map)}")
    try:
        aliases = rxnorm_aliases()
        active_map, active_sources, active_count, source_brands, _ = active_brand_map(aliases)
        expected_brand_map, expected_provenance = merge_brand_maps(
            aliases, active_map, active_sources, source_brands,
            old_dosage.get("_brand_to_generic", {}), old_dosage.get("_brand_provenance", {})
        )
        brand_sources_ok = brand_map == expected_brand_map and brand_provenance == expected_provenance
        check("Brand mappings derive only from active, single-ingredient source rows", brand_sources_ok,
              f"active_rows={active_count}; mapped={len(brand_map)}")
    except (OSError, ValueError, StopIteration) as exc:
        check("Brand source-row audit", False, str(exc))

    try:
        import build_datasets
        combo_names: set[str] = set()
        with zipfile.ZipFile(build_datasets.zip_file("indian_brands/*.zip")) as archive:
            member = next(n for n in archive.namelist() if n.endswith("A_Z_medicines_dataset_of_India.csv"))
            with archive.open(member) as stream:
                rows = csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig"))
                for row in rows:
                    if row.get("Is_discontinued", "").strip().upper() != "FALSE":
                        continue
                    first, second = (norm(row.get(field, "")) for field in ("short_composition1", "short_composition2"))
                    if row.get("short_composition2", "").strip() or re.search(r"[+,;/]", row.get("short_composition1", "")):
                        combo_names.add(norm(row.get("name", "")))
        combo_overlap = sorted(combo_names & set(brand_map))
        known_combo = norm("Augmentin 625 Duo Tablet")
        check("Multi-ingredient active products are not single-drug aliases",
              not combo_overlap and known_combo not in brand_map,
              f"combo_rows={len(combo_names)}; mapped_combinations={combo_overlap[:5]}")
    except (OSError, ValueError, StopIteration) as exc:
        check("Multi-ingredient brand source audit", False, str(exc))
    check("Canonical US/IN names resolve to stored generic keys",
          normalize_drug("acetaminophen") == "paracetamol" and normalize_drug("albuterol") == "salbutamol",
          f"acetaminophen->{normalize_drug('acetaminophen')}; albuterol->{normalize_drug('albuterol')}")

    print("Behavioral edge cases")
    client = TestClient(app)
    probe = next((drug for drug in new_drugs if drug in {"aceclofenac", "diclofenac", "celecoxib"}),
                 new_drugs[0] if new_drugs else "aceclofenac")
    for age, group in ((30, "adult"), (12, "child"), (70, "elderly")):
        result = verify(client, [probe], age, dosage=("100mg", "daily"))
        has_unverified = any(item.get("type") == "dosage_range" for item in result.get("unknowns", []))
        check(f"Unverified dose fail-closed ({probe}, {group})", has_unverified and result.get("safety") != "safe",
              f"safety={result.get('safety')}; dosage_range_unknown={has_unverified}")

    candidates = next(((a, b) for pair in new_pairs for a, b in [pair.split("|")]
                       if one_brand(brand_map, a) and one_brand(brand_map, b)), None)
    if candidates:
        a, b = candidates
        names = (one_brand(brand_map, a), one_brand(brand_map, b))
        for order in (names, names[::-1]):
            result = verify(client, list(order))
            alert = next((x for x in result.get("interactions", []) if {x.get("drug_a"), x.get("drug_b")} == {a, b}), None)
            check(f"New DDI symmetry via Indian brands ({a}|{b}, {order[0]} first)", bool(alert and alert.get("severity") == "high"),
                  f"alert={alert.get('severity') if alert else 'missing'}")
    else:
        check("New DDI pair has brand mappings for both ingredients", False)

    for generic, allergen in (("amoxicillin", "penicillin"), ("diclofenac", "nsaid")):
        brand = one_brand(brand_map, generic)
        result = verify(client, [brand or generic], allergies=[allergen])
        alert = next((x for x in result.get("allergy_alerts", []) if x.get("drug") == generic), None)
        check(f"Indian brand allergy mapping ({generic}/{allergen})", bool(brand and alert and alert.get("severity") == "high"),
              f"brand={brand}; alert={alert.get('severity') if alert else 'missing'}")

    combo = "Augmentin 625 Duo Tablet"
    combo_result = verify(client, [combo])
    combo_unknown = bool(combo_result.get("unknowns")) and not combo_result.get("normalized_drugs")
    check("Combination brand is unresolved rather than collapsed", combo_unknown and combo_result.get("safety") != "safe",
          f"safety={combo_result.get('safety')}; normalized={combo_result.get('normalized_drugs')}; unknowns={len(combo_result.get('unknowns', []))}")
    unknown_result = verify(client, ["unmappedxyzdrug"])
    check("Unmapped drug does not silently pass safe", bool(unknown_result.get("unknowns")) and unknown_result.get("safety") != "safe",
          f"safety={unknown_result.get('safety')}; unknowns={len(unknown_result.get('unknowns', []))}")

    noisy = verify(client, ["  DOLO 650MG TABLET  "])
    noisy_generic = next((x.get("normalized_name") for x in noisy.get("normalized_drugs", [])), None)
    check("Case/whitespace/strength brand normalization", noisy_generic == "paracetamol",
          f"normalized={noisy_generic or 'UNKNOWN'}")

    print(f"Audit summary: {checks - len(failures)} passed, {len(failures)} failed, {checks} total")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
