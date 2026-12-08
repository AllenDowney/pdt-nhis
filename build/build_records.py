"""Build the NHIS slice's records from NCHS's documentation and CSV files, 2016-2025.

Usage:
    python build/build_records.py          (make build sets PYTHONPATH for pdt)
    RELEASES=2018,2019 python build/build_records.py

Reads build/slice.yaml; for each release, each table's documentation (data/raw/<year>/,
build/nhis_docs.py) and CSV zip. Writes metadata/releases/<year>/<table>/variables.jsonl,
metadata/links.jsonl, metadata/derived/scale_signature.jsonl and build/report.md.

Where each field comes from (STANDARD.md §3):
- label, question text and its number (the Question ID), universe, notes, codes and labels,
  counts (2019 on): the documentation
- storage type, availability n, which codes occur: the CSV file
- measure: build/slice.yaml (hand)
- missing codes: rule nhis_missing_from_labels (NCHS doesn't mark them)
- ranges and implied decimals: rule nhis_dictionary_values
- flag_for: rule nhis_flag_from_sources
- links: across 2019, NCHS's evaluation of the redesign (slice.yaml publisher_links);
  within each era, rule nhis_identical_documentation

A variable is built in a release only when that year's file has it: after 2019, much of
the content rotates (K6 in 2021 and 2024, sleep in 2020, 2022 and 2024, ...).
"""

import collections
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import yaml

import nhis_docs

try:
    from pdt.compare import compare_text, is_change
    from pdt.derived import scale_signatures
    from pdt.readers import read_csv_zip, zip_member
except ImportError:
    sys.path.insert(0, str(Path(os.environ.get("PDT", Path(__file__).resolve().parents[2] / "PublicDataToolkit")) / "lib"))
    from pdt.compare import compare_text, is_change
    from pdt.derived import scale_signatures
    from pdt.readers import read_csv_zip, zip_member

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
INTERIM = ROOT / "data" / "interim"
META = ROOT / "metadata"
DATASET = "nhis"
RULE_VERSION = "0.2"   # 0.2 (2026-11-29): "<x> status unknown" is unknown; plainer notes
LINK_RULE, LINK_RULE_VERSION = "nhis_identical_documentation", "0.2"   # 0.2 (2026-12-08): "SA" read as "Sample Adult"
EVALUATION = "nhis-2019-redesign-evaluation"


def doc_source(release, table):
    return f"nhis-{release}-{table}-doc"


def data_source(release, table):
    return f"nhis-{release}-{table}-csv"


def text_of(pdf):
    """pdftotext -layout, cached in data/interim/."""
    out = INTERIM / pdf.parent.name / (pdf.stem + ".txt")
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["pdftotext", "-layout", str(pdf), str(out)], check=True)
    return out


# ------------------------------------------------------------------ rules

# Rule nhis_missing_from_labels: NCHS doesn't mark missing codes; a code is missing when its
# whole label is one of these. "Unknown ..." labels are typed unknown: NCHS combines refused,
# not ascertained and don't know into one code there, without saying which.
MISSING = [(re.compile(r"^refused$", re.I), ["refused"]),
           (re.compile(r"^not ascertained$", re.I), ["no_answer"]),
           (re.compile(r"^don'?t know$", re.I), ["dk"]),
           (re.compile(r"^unknown\b", re.I), ["unknown"]),
           # A whole status unknown ("Drinking status unknown"); a partial one with a comma
           # ("Smoker, current status unknown") says something and stays an answer.
           (re.compile(r"^\w+ status unknown$", re.I), ["unknown"])]


def missing_types(label):
    for pattern, types in MISSING:
        if pattern.match(label.strip()):
            return types
    return None


RANGE = re.compile(r"^(-?[\d.]+)-(-?[\d.]+)$")


def number(token):
    x = float(token)
    return int(x) if x.is_integer() and "." not in token else x


def places(token):
    return len(token.split(".")[1]) if "." in token else 0


def dictionary_values(entry, source):
    """(values, valid_range, implied decimals) from an entry's code rows (rule nhis_dictionary_values).

    A range row ("01-24  1-24 hours", "18-84  18-84 years") is part of the valid range; its
    label goes in the range's note. Single codes are values, valid unless the missing rule types
    them; a single valid code at the end of a range ("85  85+ years") is a labeled top code. A
    range whose codes have no decimal point but whose label does ("0001-9994  00.01-99.94") has
    implied decimals."""
    values, ranges, implied = [], [], None
    for token, label, n in entry["rows"]:
        m = RANGE.match(token)
        if m:
            lo, hi = number(m.group(1)), number(m.group(2))
            ranges.append((lo, hi, f"{token}: {label}"))
            lm = re.match(r"^(-?[\d.]+)\s*-\s*(-?[\d.]+)", label)
            if lm and not places(m.group(1)) and places(lm.group(1)):
                implied = places(lm.group(1))
            continue
        code = number(token)
        value = {"code": code, "label": label}
        types = missing_types(label)
        if types:
            value.update(kind="missing", missing_types=types,
                         origin={"origin": "rule", "rule": "nhis_missing_from_labels", "rule_version": RULE_VERSION,
                                 "source": source, "note": "NCHS doesn't mark missing codes; kind and type from the label."})
        else:
            value["kind"] = "valid"
        if n is not None:
            value["n"] = n
        values.append(value)
    valid_range = None
    if ranges:
        singles = [v["code"] for v in values if v["kind"] == "valid"]
        lows = [r[0] for r in ranges] + singles
        highs = [r[1] for r in ranges] + singles
        valid_range = {"min": min(lows), "max": max(highs),
                       "note": "; ".join(r[2] for r in ranges) + ". From the documentation's code list."}
    return values, valid_range, implied


VTYPE = {"WTFA_SA": "weight", "WTFA_A": "weight", "PSTRAT": "design", "PPSU": "design"}


# ---------------------------------------------------------------- build

def build_variable(name, table, release, entry, col, measure, spec, fmt):
    dd, dat = doc_source(release, table), data_source(release, table)
    hand = {"origin": "hand", "author": spec["author"], "date": spec["date"]}
    record = {"dataset": DATASET, "release": release, "table": table, "name": name}
    if entry.get("label"):
        record["label"] = entry["label"]
    fields = {"measure": hand}
    question = (entry.get("question") or "").strip()
    if question and measure in ("identifier", "weight"):
        # The 2016-2018 layouts give IDs a "question" that only repeats the label ("Household Number");
        # nobody was asked it.
        if question.lower() != (entry.get("label") or "").strip().lower():
            record["description"] = question
    elif question and question.lower() != "recode":
        q = {"text": question}
        if entry.get("question_id"):
            q["number"] = entry["question_id"]
        record["questions"] = [q]
    present = list(col.dropna())
    text = any(isinstance(x, str) for x in present)  # HHX is text from 2019 on ("H048109")
    numbers = [] if text else [float(x) for x in present]
    if present:
        record["storage_type"] = "string" if text else ("integer" if all(x.is_integer() for x in numbers) else "float")
        fields["storage_type"] = {"origin": "rule", "rule": "storage_type_from_values", "rule_version": RULE_VERSION,
                                  "source": dat, "note": "string if any value is text; else integer if every value is whole, else float."}
    record["measure"] = measure
    vtype = VTYPE.get(name) or ("recode" if entry.get("recode") in (True, "Yes", "yes") else
                                ("response" if "questions" in record else None))
    if vtype:
        record["variable_type"] = vtype
        fields["variable_type"] = {"origin": "rule", "rule": "nhis_variable_type", "rule_version": RULE_VERSION,
                                   "source": dd, "note": "weight and design by name; recode when the documentation says Recode; "
                                                         "response when it gives question text."}
    if entry.get("universe_description"):
        record["universe"] = entry["universe_description"]
    notes = [n for n in [entry.get("notes", "").strip(),
                         f"Universe condition: {entry['universe']}" if entry.get("universe") else "",
                         f"Evaluation report: {entry['evaluation']}" if entry.get("evaluation") else ""] if n]
    if notes:
        record["notes"] = "\n".join(notes)
    values, valid_range, implied = dictionary_values(entry, dd)
    if values:
        record["values"] = values
        fields["values"] = {"origin": "rule", "rule": "nhis_dictionary_values", "rule_version": RULE_VERSION, "source": dd,
                            "note": "Codes and labels from the documentation; a range of values the documentation gives is the valid range"
                                    + ("; n is the codebook's unweighted frequency." if fmt == "codebook" else ".")}
    if valid_range:
        record["valid_range"] = valid_range
        fields["valid_range"] = {"origin": "rule", "rule": "nhis_dictionary_values", "rule_version": RULE_VERSION, "source": dd}
    if implied:
        record["implied_decimals"] = implied
        fields["implied_decimals"] = {"origin": "rule", "rule": "nhis_dictionary_values", "rule_version": RULE_VERSION,
                                      "source": dd, "note": "The code range has no decimal point and its label does."}
    missing = {v["code"] for v in values if v["kind"] == "missing"}
    record["availability"] = [{"wave": release, "n": len(present) if text else sum(1 for x in numbers if x not in missing)}]
    fields["availability"] = {"origin": "data_file", "source": dat, "note": "n counts the values that aren't missing codes."}
    record["source_location"] = {"source": dd, "page": entry["page"], "anchor": name}
    record["provenance"] = {"record": {"origin": "publisher", "source": dd}, "fields": fields}
    return record


def check(record, col):
    """C4: codes in the data the record doesn't cover."""
    out = []
    listed = {v["code"] for v in record.get("values", [])}
    vr = record.get("valid_range")
    if any(isinstance(x, str) for x in col.dropna()):
        return out
    counts = collections.Counter(float(x) for x in col.dropna())
    for code, n in sorted(counts.items()):
        c = int(code) if code.is_integer() else code
        if c not in listed and not (vr and vr["min"] <= c <= vr["max"]):
            if record["measure"] in {"identifier", "weight"} or (not listed and not vr):
                continue
            out.append(f"`{record['release']}/{record['table']}/{record['name']}` code {c}: occurs {n:,} times, not documented")
    return out


ROLE_OF_TYPE = {"weight": "weight", "design": "design", "recode": "recode", "response": "answer"}
ADMINISTRATIVE = {"SRVY_YR"}


def set_role(rec, spec):
    """Rule nhis_role: the record's role (STANDARD §4.1). Identifiers by measure; a variable with flag_for is a
    flag; the survey year is administrative (its "question" is a label); otherwise the variable type gives weight,
    design, recode and answer. A variable the rule can't place takes build/slice.yaml's roles (hand)."""
    name = rec["name"]
    how = "rule"
    if rec.get("measure") == "identifier":
        role = "identifier"
    elif rec.get("flag_for"):
        role = "flag"
    elif name in ADMINISTRATIVE:
        role = "administrative"
    elif rec.get("variable_type") in ROLE_OF_TYPE:
        role = ROLE_OF_TYPE[rec["variable_type"]]
    else:
        role, how = (spec.get("roles") or {}).get(name, {}).get("role"), "hand"
    if role:
        rec["role"] = role
        rec["provenance"]["fields"]["role"] = (
            {"origin": "rule", "rule": "nhis_role", "rule_version": RULE_VERSION,
             "note": "Identifiers by measure; a variable with flag_for is a flag; SRVY_YR is administrative; otherwise "
                     "the variable type gives weight, design, recode and answer."}
            if how == "rule" else
            {"origin": "hand", "author": "Claude (PublicDataToolkit Task 82)", "date": "2026-12-02",
             "note": spec["roles"][name]["note"]})


def set_flags(records, entries, spec, release):
    """Rule nhis_flag_from_sources: a flag imputing X flags the table's variables whose Sources include X."""
    for flag, f in (spec.get("flags") or {}).items():
        for (rel, table, name), rec in records.items():
            if rel != release or name != flag:
                continue
            targets = sorted(n for (r2, t2, n), e in entries.items()
                             if r2 == release and t2 == table and n != flag and f["imputes"] in e.get("sources_text", ""))
            if targets:
                rec["flag_for"] = targets
                rec["provenance"]["fields"]["flag_for"] = {
                    "origin": "rule", "rule": "nhis_flag_from_sources", "rule_version": RULE_VERSION,
                    "source": doc_source(release, table),
                    "note": f"{flag} marks where NCHS imputed family income ({f['imputes']}, not included here); "
                            "it flags the variables whose documented sources include that income."}


# ---------------------------------------------------------------- links

# NCHS abbreviates "Sample Adult" as "SA" in some years' labels (2024: "SA family poverty ratio"; 2025: "Sample
# Adult family poverty ratio"); the rule reads them as the same words.
SA = re.compile(r"\bSA(?='s\b|\b)")


def documentation(rec):
    return {"label": SA.sub("Sample Adult", rec.get("label", "")), "universe": rec.get("universe", ""),
            # 2024's codebook puts "* " before some sentences: a marker, not wording
            "questions": " | ".join(re.sub(r"(^|(?<=\s))\*\s+", "", q["text"]) for q in rec.get("questions", [])),
            "codes": {v["code"]: v["label"] for v in rec.get("values", [])},
            "range": (rec.get("valid_range") or {}).get("min"), "range_max": (rec.get("valid_range") or {}).get("max")}


def rule_link(a, b):
    """Rule nhis_identical_documentation: compare two releases' records of one name, within an era.
    Text differences that pdt.compare calls text_only or reference_only aren't changes, nor is a
    "* " marker before a question's sentences (2024's codebook adds them), nor "SA" for "Sample Adult" (0.2)."""
    da, db = documentation(a), documentation(b)
    relations, notes = [], []
    for field, relation in (("label", "labels_changed"), ("questions", "wording_changed"), ("universe", "universe_changed")):
        how = compare_text(da[field], db[field])
        if is_change(how):
            relations.append(relation)
            notes.append(f"{field}: {da[field]!r} -> {db[field]!r}")
        elif how != "same":
            notes.append(f"{field} differs only in {how.replace('_', ' ')}")
    ca, cb = da["codes"], db["codes"]
    if set(ca) != set(cb) or (da["range"], da["range_max"]) != (db["range"], db["range_max"]):
        relations.append("codes_changed")
        notes.append(f"codes only in {a['release']}: {sorted(set(ca) - set(cb), key=str)}; only in {b['release']}: "
                     f"{sorted(set(cb) - set(ca), key=str)}; ranges {da['range']}-{da['range_max']} vs {db['range']}-{db['range_max']}")
    changed = sorted((c for c in set(ca) & set(cb) if is_change(compare_text(ca[c], cb[c]))), key=str)
    if changed:
        if "labels_changed" not in relations:
            relations.append("labels_changed")
        notes.append(f"value labels changed for codes {changed}")
    return relations or ["same_item"], notes


def ref(rec):
    return {"release": rec["release"], "table": rec["table"], "name": rec["name"]}


def build_links(spec, records):
    links, lines = [], []
    for pl in spec.get("publisher_links", []):
        a = records.get((pl["from"]["release"], pl["from"]["table"], pl["from"]["name"]))
        b = records.get((pl["to"]["release"], pl["to"]["table"], pl["to"]["name"]))
        if not (a and b):
            lines.append(f"- publisher link {pl['from']['name']} -> {pl['to']['name']}: a record is missing")
            continue
        links.append({"from": ref(a), "to": ref(b), "relations": pl["relations"],
                      "origin": {"origin": "publisher", "source": pl.get("source", EVALUATION), "location": pl["location"],
                                 "note": f"Quote: {pl['quote']}"}, "note": " ".join(pl["note"].split())})
        lines.append(f"- `{a['name']}` {a['release']} -> `{b['name']}` {b['release']}: {', '.join(pl['relations'])} (NCHS)")
    stated = {(pl["from"]["release"], pl["from"]["table"], pl["from"]["name"], pl["to"]["release"])
              for pl in spec.get("publisher_links", [])}
    for era in spec["eras"].values():
        for table, t in era["tables"].items():
            for name in t["variables"]:
                present = [r for r in era["releases"] if (r, table, name) in records]
                for ra, rb in zip(present, present[1:]):
                    if (ra, table, name, rb) in stated:   # NCHS states this link (publisher_links)
                        continue
                    a, b = records[(ra, table, name)], records[(rb, table, name)]
                    relations, notes = rule_link(a, b)
                    link = {"from": ref(a), "to": ref(b), "relations": relations,
                            "origin": {"origin": "rule", "rule": LINK_RULE, "rule_version": LINK_RULE_VERSION,
                                       "source": doc_source(rb, table),
                                       "note": f"Same name in the {ra} and {rb} documentation, compared field by field "
                                               "(label, question text, universe, codes and their labels, valid range). "
                                               "NCHS doesn't assert this link."}}
                    # The comparison's details go to the build report, not into a note on the link: the site
                    # shows what changed from the records, and a link note reads as a finding beyond them.
                    links.append(link)
                    if relations != ["same_item"]:
                        lines.append(f"- `{table}/{name}` {ra} -> {rb}: {', '.join(relations)}; {'; '.join(notes)[:300]}")
    return links, lines


# ---------------------------------------------------------------- main

def build_derived(spec, records):
    """Derived variables' records (slice.yaml `derived`; STANDARD.md §5.7), by (release, table). Each has its
    definition's codes plus its input's missing codes, which pass through (pdt.derive). Same shape as pdt-nsfg's."""
    from pdt.derive import inputs
    author = {"origin": "hand", "author": spec["derived_author"], "date": spec["derived_date"]}
    out = {}
    for d in spec.get("derived") or []:
        tab = d["table"]
        for part in d["by_release"]:
            note = " ".join(part["note"].split())
            for rel in part["releases"]:
                src = records.get((rel, tab, inputs(part["recipe"])[0]))
                if src is None:
                    continue
                if part["origin"] == "publisher":
                    orig = {"origin": "publisher", "source": src["provenance"]["record"]["source"], "note": note}
                else:
                    orig = {**author, "note": note}
                missing = [v for v in src.get("values", []) if v.get("kind") != "valid"]
                valid = [{"code": int(c), "label": lab, "kind": "valid"} for c, lab in d["codes"].items()]
                out.setdefault((rel, tab), []).append({
                    "dataset": DATASET, "release": rel, "table": tab, "name": d["name"], "label": d["label"],
                    "storage_type": "integer", "measure": d["measure"], "values": valid + missing,
                    "derived": {"recipe": part["recipe"], "origin": orig, "note": note},
                    "role": "derived",
                    "provenance": {"record": orig, "fields": {"role": {**author,
                                   "note": "Defined by this repository (build/slice.yaml `derived`)."}}}})
    return out


def main():
    spec = yaml.safe_load((ROOT / "build" / "slice.yaml").read_text())
    only = os.environ.get("RELEASES", "").split(",") if os.environ.get("RELEASES") else None
    records, entries, report, summary = {}, {}, [], []
    for era_id, era in spec["eras"].items():
        for release in era["releases"]:
            if only and release not in only:
                continue
            notes = []
            for table, t in era["tables"].items():
                doc = text_of(RAW / release / t["doc"])
                parsed = nhis_docs.layout(doc) if era["format"] == "layout" else nhis_docs.codebook(doc)
                zpath = RAW / release / t["zip"].format(yy=release[2:])
                member = zip_member(zpath, r"\.csv$")
                with zipfile.ZipFile(zpath) as z:
                    header = z.open(member).readline().decode("latin-1").strip().replace('"', "").split(",")
                names = [n for n in t["variables"] if n in header and n in parsed]
                absent = [n for n in t["variables"] if n not in header]
                undocumented = [n for n in t["variables"] if n in header and n not in parsed]
                if undocumented:
                    notes.append(f"`{table}`: in the data but not the documentation: {undocumented}")
                frame = read_csv_zip(zpath, member, names)
                recs = []
                for name in names:
                    entry = dict(parsed[name])
                    entry["sources_text"] = parsed[name].get("sources", "") or ""
                    rec = build_variable(name, table, release, entry, frame[name], t["variables"][name], spec, era["format"])
                    notes += check(rec, frame[name])
                    recs.append(rec)
                    records[(release, table, name)] = rec
                    entries[(release, table, name)] = entry
                write_jsonl(META / "releases" / release / table / "variables.jsonl", recs)
                summary.append(f"| {release} | {table} | {len(recs)} | {len(frame):,} | {', '.join(absent) or '-'} |")
            set_flags(records, entries, spec, release)
            for (rel, _t, _n), rec in records.items():
                if rel == release:
                    set_role(rec, spec)
            for table in era["tables"]:  # rewrite after flags are set
                write_jsonl(META / "releases" / release / table / "variables.jsonl",
                            [r for (rel, t2, n), r in records.items() if rel == release and t2 == table])
            report += [f"### {release}", "", *([f"- {n}" for n in notes] or ["None."]), ""]
    links, link_lines = build_links(spec, records)
    if not only:
        write_jsonl(META / "links.jsonl", links)
        write_jsonl(META / "derived" / "scale_signature.jsonl", scale_signatures(list(records.values())))
        for (rel, table), recs in build_derived(spec, records).items():
            write_jsonl(META / "releases" / rel / table / "derived_variables.jsonl", recs)
    types = collections.Counter(tp for r in records.values() for v in r.get("values", []) if v["kind"] == "missing"
                                for tp in v["missing_types"])
    lines = ["# Build report: NHIS slice", "", "Generated by `build/build_records.py`. Do not edit.", "",
             "| Release | Table | Records | Rows | Not in this year's file |", "|---|---|---|---|---|", *summary, "",
             "## Missing types assigned (nhis_missing_from_labels), by number of codes", "",
             "| Type | Codes |", "|---|---|", *[f"| `{tp}` | {k} |" for tp, k in sorted(types.items())], "",
             "## Values to look at, by release", "", *report,
             "## Links", "", f"- {len(links)} links; {sum(l['relations'] == ['same_item'] for l in links)} same_item.", "",
             *link_lines, ""]
    (ROOT / "build" / "report.md").write_text("\n".join(lines))
    print(f"{len(records)} records, {len(links)} links; see build/report.md")


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
