"""Parse NHIS documentation (pdftotext -layout output) into entries, one per variable.

Two formats, one on each side of the 2019 redesign:

layout(path) -- the 1997-2018 "Variable layout" PDFs (samadult_layout.pdf, personsx_layout.pdf, ...):

    Question ID: HHC.110_00.000    [R03 RECODE]    Instrument Variable Name: SEX
                                                   Final Documentation Name: SEX
    [Are/Is] [you/person] male or female?          the question text, when there is one
    Universe:    HHSTAT NE 'D'
    Description: All non-deleted persons
    Sources: / Recodes: / Keywords: / Notes: / Test:
    Sex                                            the short label
             1        Male                         codes: "01-24  1-24 hours", "97  Refused"
             2        Female

codebook(path) -- the 2019-on "Codebook for Sample Adult file" PDFs (adult-codebook.pdf):

    Variable:                  PHSTAT_A
    Module: / Section: / File(s): / Data Type: / Length:
    Question Text:             Would you say your health in general is ...
    Description:               General health status
    Recode: / Universe: / Universe Description: / Sources:
    Question ID:               HIS.0010.00.1
    Keywords: / Notes: / Evaluation Report:
    Unweighted frequencies:
    PHSTAT_A         General health status
    Code             Description                     Frequency        Percent
    1                Excellent                            7258          22.68

Both return {NAME: entry}, entry = {name, label, question, question_id, universe,
universe_description, notes, recode (bool or text), rows: [(code token, label, n or None)], page}.
Running page headers are dropped; wrapped fields and labels are joined.
"""

import re
from pathlib import Path

PAGE = re.compile(r"^\s*Page \d+( of \d+)?\s*$")


def pages(path):
    """[(page number, line)] with form feeds counted."""
    out = []
    for i, page in enumerate(Path(path).read_text(encoding="utf-8", errors="replace").split("\f"), 1):
        out += [(i, line.rstrip()) for line in page.splitlines()]
    return out


# ----------------------------------------------------------------- 1997-2018 layout

LAYOUT_NOISE = re.compile(r"^\s*(\d{4} NATIONAL HEALTH INTERVIEW SURVEY|Sample Adult|Person|Family|Household|"
                          r"\w+ : .*|PUBLIC USE|Document Version Date:.*|Page \d+ of \d+)\s*$")
QID = re.compile(r"^Question ID:\s*(\S+)\s*(?:(R\d+)\s+RECODE|RECODE)?.*?Instrument Variable Name:\s*(\S*)\s*$")
FINAL = re.compile(r"^\s*Final Documentation Name:\s*(\S+)\s*$")
LFIELD = re.compile(r"^(Universe|Description|Sources|Recodes|Keywords|Notes|Test):\s*(.*)$")
CODE_ROW = re.compile(r"^\s{2,}(-?[\d.]+(?:\s*-\s*-?[\d.]+)?)\s{2,}(\S.*)$")


def layout(path):
    entries, cur, state = {}, None, None
    qid = None
    for page, line in pages(path):
        if LAYOUT_NOISE.match(line):
            continue
        m = QID.match(line.strip())
        if m:
            qid, state = m, "await_name"
            continue
        if state == "await_name":
            f = FINAL.match(line)
            if f:
                name = f.group(1)
                cur = entries[name] = {"name": name, "question_id": qid.group(1), "recode": "RECODE" in qid.group(0),
                                       "question": "", "label": "", "rows": [], "page": page}
                state, field = "question", None
            continue
        if cur is None:
            continue
        s = line.strip()
        f = LFIELD.match(s)
        if f and state in ("question", "fields"):
            field, state = f.group(1).lower(), "fields"
            cur[field] = f.group(2).strip()
            continue
        if state == "question":
            if s:
                cur["question"] = (cur["question"] + " " + s).strip()
            continue
        if state == "fields":
            if not s:
                if field in ("notes", "test"):
                    state = "label"   # after Notes/Test and a blank line comes the short label
                field = None
                continue
            if field and line.startswith(" "):
                cur[field] += " " + s  # a wrapped field
                continue
            if field is None or not line.startswith(" "):
                cur["label"], state = s, "codes"
            continue
        if state == "label":
            if s:
                cur["label"], state = s, "codes"
            continue
        if state == "codes":
            r = CODE_ROW.match(line)
            if r:
                cur["rows"].append([r.group(1).replace(" ", ""), r.group(2).strip(), None])
            elif s and cur["rows"] and line.startswith(" " * 12):
                cur["rows"][-1][1] += " " + s  # a wrapped code label
    for e in entries.values():
        for k in ("universe", "description", "notes", "keywords", "sources", "recodes"):
            if k in e and e[k] in ("None",):
                e[k] = ""
        e["universe_description"] = e.pop("description", "")
    return entries


# ----------------------------------------------------------------- 2019-on codebook

CB_NOISE = re.compile(r"^\s*(\d{4} NATIONAL HEALTH INTERVIEW SURVEY.*|Codebook for .*|PUBLIC USE|Page \d+)\s*$")
CFIELD = re.compile(r"^\s*(Variable|Module|Section|File\(s\)|Data Type|Length|Question Text|Description|Recode|"
                    r"Universe|Universe Description|Sources|Question ID|Keywords|Notes|Evaluation Report):\s*(.*)$")
FREQ_HEAD = re.compile(r"^Code\s+Description\s+Frequency\s+Percent\s*$")
FREQ_ROW = re.compile(r"^(-?[\d.]+(?:\s*-\s*-?[\d.]+)?|\.)\s{2,}(.*?)\s{2,}([\d,]+)\s+([\d.]+)\s*$")


def codebook(path):
    entries, cur, field, in_freq = {}, None, None, False
    for page, line in pages(path):
        if CB_NOISE.match(line):
            continue
        f = CFIELD.match(line)
        if f:
            key = f.group(1).lower().replace(" ", "_").replace("(s)", "s")
            if key == "variable":
                name = f.group(2).strip()
                cur = entries[name] = {"name": name, "rows": [], "page": page}
                in_freq = False
            elif cur is not None:
                cur[key] = f.group(2).strip()
            field = key
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("Unweighted frequencies"):
            in_freq, field = True, None
            continue
        if in_freq:
            if FREQ_HEAD.match(s) or s.startswith(cur["name"] + " ") or s == cur["name"]:
                continue
            if s.startswith("Frequency Missing"):
                in_freq = False
                continue
            r = FREQ_ROW.match(s)
            if r:
                cur["rows"].append([r.group(1).replace(" ", ""), r.group(2).strip(), int(r.group(3).replace(",", ""))])
            elif s and cur["rows"] and line.startswith(" "):
                cur["rows"][-1][1] += " " + s
            continue
        if field and s and line.startswith(" " * 20):
            cur[field] += " " + s  # a wrapped field
        elif not s:
            field = None if field not in ("question_text", "notes", "keywords") else field
    out = {}
    for name, e in entries.items():
        out[name] = {"name": name, "label": e.get("description", ""), "question": e.get("question_text", ""),
                     "question_id": e.get("question_id", ""), "universe": e.get("universe", ""),
                     "universe_description": e.get("universe_description", ""), "notes": e.get("notes", ""),
                     "recode": e.get("recode", ""), "evaluation": e.get("evaluation_report", ""),
                     "section": e.get("section", ""), "sources": e.get("sources", ""), "rows": e["rows"], "page": e["page"]}
    return out
