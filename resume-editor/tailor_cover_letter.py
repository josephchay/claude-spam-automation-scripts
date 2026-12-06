#!/usr/bin/env python3
"""Tailor the warehouse cover letter (LaTeX) to a job description.   Version 2

THE CALCULATION   (k = a skill, s = a section of the advert)

    w_k  = sum over s of alpha_s * n_ks   n_ks: sentences in section s naming skill k
    v_k  = ln(1 + w_k)                    each repeat counts for less than the last
    d_k  = v_k / (sum of all v)           demand share; the shares add up to 1
    p_k  = d_k * e_k                      priority; e_k is your evidence, 0 to 1
    M    = 100 * (sum of all p_k)         match score, 0 to 100
    DCG  = sum over positions i = 1, 2, ... of p_i / log2(i + 1)
    nDCG = DCG / best possible DCG        how well an order of duties fits the advert

alpha: job title 3, requirements 2, duties 1.5, other text 1, optional 0.5.
A sentence saying "an advantage", "preferred", "desirable" and so on counts as
optional wherever it appears; "essential" or "must" counts as a requirement.

WHAT CHANGES IN THE LETTER
    * job title, company name and company description come from the advert
    * your duties and strengths are re-ordered by p_k, highest first
    * one sentence names up to two of your duties that the advert asks for
    * British spelling is used when the advert uses it
    * a skill you have not claimed is reported as a gap and is not written in

USAGE
    python tailor_cover_letter.py job.txt --explain
    python tailor_cover_letter.py job.txt --standalone -o letter.tex
    python tailor_cover_letter.py job.txt --have teamwork,housekeeping
    python tailor_cover_letter.py job.txt --title "Storekeeper" --company "Acme"

--have means "this is true of me": the skill counts towards the score and, where
the script has wording for it, a sentence is added when the advert asks for it
(at most MAX_EXTRA_SENTENCES, the most asked-for first).

Python 3, standard library only.
"""

import argparse
import math
import re
import sys
import textwrap
from pathlib import Path

# ---------------------------------------------------------------------------
# 1. YOUR PROFILE. Edit this: it is the only source of claims about you.
# ---------------------------------------------------------------------------
EMPLOYER = "Crane & Jenkins"
YEARS_OF_EXPERIENCE = None   # e.g. 1.5   (None = do not compare)
I_HAVE = []                  # true every time, e.g. ["teamwork", "reliability"]
MAX_DUTIES = 5
MAX_EXTRA_SENTENCES = 3

# evidence : 1.0 = you have done it, 0.5 = something close, 0.0 = not claimed
# duty     : wording for "my responsibilities included ..." (work done at EMPLOYER only)
# focus    : wording for "the role involves ..."
# strength : wording for "strengthened my ..."
# offer    : ready-made sentence, used ONLY when you confirm it (--have or I_HAVE)
# sentence : your own full sentence; replaces "offer" and needs evidence above 0
# patterns : regular expressions that detect the skill in an advert
SKILLS = {
    # --- duties, listed in the order your original letter uses ---
    "receiving": dict(
        label="receiving and dispatch", evidence=1.0,
        duty="receiving and dispatching products", focus="receiving and dispatch",
        patterns=[
            r"\breceiving\b", r"\breceipt of\b",
            r"\breceiv(e|es|ed)\b,? (\w+,? ){0,3}(goods|products|deliver(y|ies)|shipments?|stocks?|materials|items|parcels)\b",
            r"\bincoming (\w+ ){0,3}(stocks?|goods|deliver(y|ies)|materials|shipments?)\b",
            r"\bgoods[- ](inwards|received|receiving|issue)\b", r"\bgoods-(in|out)\b",
            r"\bgoods[- ]in\b,? ?(and |/ ?)?goods[- ]out\b",
            r"\bgoods (are )?checked (in|into)\b", r"\bbook(s|ed|ing)? (in|out)\b",
            r"\b(inbound|outbound)\b", r"\b(dispatch|despatch)\w*",
            r"\bshipping\b", r"\bshipments?\b", r"\bunload\w*", r"\bloading\b",
            r"\bload/unload\b", r"\bdeliveries\b", r"\bquantity and (condition|quality)\b",
            r"\bissu(e|es|ed|ing) (\w+ ){0,2}(stocks?|goods|materials|parts)\b",
        ]),
    "orders": dict(
        label="order preparation", evidence=1.0,
        duty="preparing customer orders", focus="order preparation",
        patterns=[
            r"(?<!level order )\bpick(s|ing|er|ers)\b(?! up)", r"\bpack(ing|er|ers)\b", r"\bfulfil+ment\b",
            r"\bpick(ing)?,? ?(and|&|/)? ?pack\w*", r"\b(customers?'?|sales) orders?\b",
            r"\border (picking|preparation|processing|packing|assembly)\b",
            r"\b(pick|pack|prepar|assembl|fulfil|process)\w* (\w+ ){0,3}(?<!purchase )orders?\b",
        ]),
    "inventory": dict(
        label="inventory organization", evidence=1.0,
        duty="sorting and organizing inventory", focus="inventory organization",
        patterns=[
            r"\binventory\b", r"\bsort(s|ed|ing)?\b(?! (\w+ )?orders\b)", r"\bput[- ]?away\b",
            r"\breplenish\w*", r"\b(shelving|shelves|racking)\b", r"\bstocking\b",
            r"\bstor(e|ing) and rotat\w+", r"\brotating stock\b", r"\bmoving stock\b",
            r"\bstocks? (rotation|handling|management|organi[sz]ation|levels?|movements?|storage)\b",
            r"\bstore ?keep\w*", r"\bstorage (space|area|location)s?\b",
            r"\bstocked (safely|securely|neatly|in)\b",
            r"\b(correct|allocated) (storage )?(locations?|areas?)\b",
            r"\b(organi[sz](e|ing)|stor(e|ing)|arrang\w+|label\w*|stack\w*) (\w+ ){0,3}(stocks?|goods|products|materials|items)\b",
        ]),
    "stock_checks": dict(
        label="stock checks", evidence=1.0,
        duty="conducting stock checks", focus="stock checks",
        patterns=[
            r"\bstock[- ]?(check|take|taking|count|control|audit|accuracy|reconcil)\w*",
            r"\bcycle[- ]?count\w*", r"\bdiscrepanc\w+", r"\bvariances?\b",
            r"\b(inventory|inventories|annual|periodic) (check|count|audit|control|accuracy|reconcil)\w*",
            r"\b(physical|warehouse) (audits?|inventories)\b",
            r"\b(count|check)(s|ing)? (?!incoming)(\w+ ){0,2}(stocks?|inventory)\b",
        ]),
    "safety": dict(
        label="workplace safety", evidence=1.0,
        duty="maintaining workplace safety standards",
        # no "focus" wording: safety already has its own paragraph
        patterns=[
            r"\bsafety\b", r"\bsafely\b", r"\bstay safe\b", r"\bhazard\w*", r"\bPPE\b",
            r"\bsafe (\w+ )?(work\w*|manner|practi[cs]es|handling|environment|areas?|culture|operation)\b",
            r"\brisk (assessments?|mitigation)\b", r"\b(OSHA|DOSH)\b",
        ]),
    # --- strengths ---
    "organisation": dict(
        label="organizational skills", evidence=1.0, strength="organizational skills",
        patterns=[
            r"(?<!clean and )(?<!clean, )(?<!tidy and )\borgani[sz]ed\b",
            r"\borgani[sz]ational\b", r"\borgani[sz]ation skills\b",
            r"\btime[- ]management\b", r"\bmulti[- ]?task\w*", r"\bprioriti[sz]\w+",
            r"\b(multiple|changing) priorities\b", r"\bdeadlines?\b",
            r"\bability to organi[sz]e\b",
        ]),
    "detail": dict(
        label="attention to detail", evidence=1.0, strength="attention to detail",
        patterns=[
            r"\battention to detail\b", r"\beye for detail\b",
            r"\bdetail[- ]?(oriented|orientated|focus\w*|conscious|minded)\b",
            r"\baccura(te|tely|cy)\b", r"\bmeticulous\w*", r"\bmethodical\w*",
        ]),
    # --- often requested, not claimed in your letter ---
    "housekeeping": dict(
        label="housekeeping/cleanliness", evidence=0.0, sentence="",
        offer="I make a habit of keeping work areas clean, tidy and organized.",
        patterns=[r"\bhouse[- ]?keeping\b", r"\b5S\b", r"\bclean(liness|ing)\b",
                  r"\btid(y|iness)\b",
                  r"\b(keep\w*|maintain\w*|ensur\w+)\b.{0,50}\bclean\b"]),
    "records": dict(
        label="records/paperwork", evidence=0.0, sentence="",
        offer="I can keep stock records and paperwork up to date.",
        patterns=[r"(?<!criminal )\brecord(s|ing|ed)?\b", r"\bdocument(s|ation)?\b",
                  r"\bpaperwork\b", r"\bdata entry\b", r"\bdelivery orders?\b",
                  r"(?-i:\bGRNs?\b)", r"\bmanifest\b", r"\baudit trails?\b"]),
    "quality": dict(
        label="quality/damage checks", evidence=0.0, sentence="",
        offer="I take care to check goods for damage and to report any problems.",
        patterns=[r"\bquality (service )?(control|check\w*|inspection|assurance|standards|compliance|of)\b",
                  r"\binspect\w*", r"\bdamage[ds]?\b", r"\bdefective\b"]),
    "returns": dict(
        label="returns handling", evidence=0.0, sentence="",
        offer="I also have experience of handling returned goods.",
        patterns=[r"\breturns\b", r"\breturned (goods|items|stocks?)\b"]),
    "forklift": dict(
        label="forklift/handling equipment", evidence=0.0, sentence="",
        patterns=[r"\bfork[- ]?lift\w*", r"\bFLT\b", r"\breach[- ]?truck\w*",
                  r"\bcounterbalance\b", r"\bpallet (truck|jack)s?\b", r"\bstacker\b",
                  r"\bmechanical handling equipment\b", r"\bMHE\b",
                  r"\bwarehouse vehicles\b", r"\bbendi\b", r"(?-i:\bHLOP\b|\bVNA\b)",
                  r"\bPPT(/| (training|licen[cs]e))", r"\bpowered pallet truck", r"\bhigh[- ]level order picker\b"]),
    "systems": dict(
        label="warehouse/computer systems", evidence=0.0, sentence="",
        patterns=[r"\bWMS\b", r"\bwarehouse management (system|software)\w*",
                  r"\b(SAP|ERP)\b", r"(?-i:\b(SAGE|Sage)\b)", r"\bscann(er|ers|ing)\b",
                  r"\bRF (device|gun|scanner)s?\b", r"\bhand[- ]?held\b", r"(?-i:\bExcel\b)",
                  r"\bMicrosoft (Word|Office|Excel)\b", r"\bcomputer\w*",
                  r"(?-i:\bIT\b) skills\b", r"\b(inventory|bespoke) systems?\b",
                  r"\bin the system\b", r"\bsystem updates?\b", r"\bupdate the system\b"]),
    "product": dict(
        label="product knowledge", evidence=0.0, sentence="",
        patterns=[r"\bproducts? (knowledge|information)\b", r"\brecommending products\b",
                  r"\bknowledge of (the )?(\w+ )?products?\b",
                  r"\b(plumbing|heating) (products|knowledge|experience|industry)\b"]),
    "driving": dict(
        label="driving", evidence=0.0, sentence="",
        patterns=[r"\bdriv(ing|er'?s?'?) licen[cs]e\b", r"\bdelivery driv\w+",
                  r"\bcum driver\b", r"\bdriv(e|ing) (a |the )?(van|lorry|truck|vehicle)s?\b",
                  r"(?-i:\bGDL\b)", r"\bvalid (class )?(B2|DA?|E)\b"]),
    "lifting": dict(
        label="manual handling/physical", evidence=0.0, sentence="",
        offer="I am physically fit and comfortable with manual handling.",
        patterns=[r"\blifting\b", r"\bmanual handling\b", r"\blift and (move|carry)\b",
                  r"\blift\b(\W*up)?(\W*to)? \d+ ?(kg|kgs|lbs?|pounds)\b",
                  r"\bheavy (items|goods|loads)\b", r"\bphysically (fit|able|demanding)\b",
                  r"\bphysical (fitness|stamina|work|demands)\b",
                  r"\bstand(ing)? for (long|extended)\b", r"\bbend(ing)?\b",
                  r"\bmanual (role|work|job|labou?r)\b"]),
    "teamwork": dict(
        label="teamwork", evidence=0.0, sentence="",
        offer="I work well as part of a team.",
        patterns=[r"\bteam[- ]?(work\w*|player)\b", r"\bcollaborat\w+", r"\bco-?operat\w+",
                  r"\b(as part of|within|in|with) (a |the )?(small |busy |wider )?team\b"]),
    "independent": dict(
        label="working independently", evidence=0.0, sentence="",
        offer="I am confident working independently.",
        patterns=[r"\bindependently\b", r"\bunsupervised\b", r"\binitiative\b",
                  r"\bself[- ]?(motivated|starter)\b", r"\bproactive\w*"]),
    "communication": dict(
        label="communication", evidence=0.0, sentence="",
        offer="I communicate clearly with colleagues.",
        patterns=[r"\bcommunicat\w+", r"\bliais\w+", r"\binterpersonal\b"]),
    "customer": dict(
        label="customer service/sales", evidence=0.0, sentence="",
        offer="I am comfortable dealing with customers.",
        patterns=[r"\bcustomer (service|care|facing|support|relationships?|queries|enquiries)\b",
                  r"\btrade counter\b", r"\b(serv|assist|help|greet)\w* (\w+ )?customers\b",
                  r"\blevels? of (customer )?service\b", r"\bcomplaints\b",
                  r"\brelationships with customers\b", r"\b(driv|maximi[sz])\w+ (\w+ )?sales\b",
                  r"\bsales (experience|opportunit\w+|and customer)\b", r"\bup[- ]?sell\w*",
                  r"\bcustomer[- ]focus\w*"]),
    "flexibility": dict(
        label="shifts/overtime", evidence=0.0, sentence="",
        offer="I am available for shift work and overtime.",
        patterns=[r"\bshift[- ](work|pattern|rota|basis)\w*", r"\bwork(ing)? (in )?shifts?\b",
                  r"\b(rotating|night|day|morning|evening) shifts?\b", r"\bweekends?\b",
                  r"\bovertime\b", r"\bflexib(le|ility)\b"]),
    "reliability": dict(
        label="reliability/work ethic", evidence=0.0, sentence="",
        offer="I am reliable and punctual.",
        patterns=[r"\breliab(le|ility)\b(?! transport)", r"\bpunctual\w*", r"\bwork ethic\b",
                  r"\bhard[- ]?working\b", r"\btrustworthy\b", r"\bresponsible,"]),
}

# Number of adverts, out of SURVEY_SIZE read on 5 December 2026, that mention
# each skill as detected by these patterns. Sources: job_ad_survey.csv
SURVEY_SIZE = 16
SURVEY = {"receiving": 14, "orders": 13, "inventory": 14, "stock_checks": 8,
          "safety": 12, "organisation": 10, "detail": 12, "housekeeping": 10,
          "records": 10, "quality": 8, "returns": 4, "forklift": 7,
          "systems": 10, "product": 2, "driving": 2, "lifting": 6,
          "teamwork": 5, "independent": 6, "communication": 10, "customer": 4,
          "flexibility": 1, "reliability": 2}

# ---------------------------------------------------------------------------
# 2. YOUR TEMPLATE. <<name>> marks the parts that the script fills in.
# ---------------------------------------------------------------------------
TEMPLATE = r"""
I am writing to express my interest in the <<title>> position at <<company>><<about>>. With previous experience in warehouse operations, I am confident in my ability to contribute effectively to your team's daily operations.

\vspace{6mm}

During my previous employment at <<employer>>, my responsibilities included <<duties>>. These responsibilities strengthened my <<strengths>>.<<additions>>

\vspace{6mm}

I also place considerable importance on workplace safety and responsible working practices. This is a value I take seriously both professionally and personally<<family>>.

\vspace{6mm}

I would welcome the opportunity to contribute my experience and dedication to <<company>>. Thank you for your time and consideration. I look forward to the opportunity to discuss my application further.
"""
ENVIRONMENT_STRENGTH = "ability to work efficiently within a warehouse environment"
FAMILY_NOTE = ", shaped in part by my family's experience with a warehouse-related accident"

DOCUMENT = r"""\documentclass[11pt,a4paper]{article}
\usepackage[T1]{fontenc}
\usepackage[utf8]{inputenc}
\usepackage{lmodern}
\usepackage[margin=25mm]{geometry}
\setlength{\parindent}{0pt}
\pagestyle{empty}
\begin{document}
%s\end{document}
"""

# ---------------------------------------------------------------------------
# 3. READING THE ADVERT
# ---------------------------------------------------------------------------
SECTION_WEIGHTS = {          # alpha_s
    "title": 3.0, "required": 2.0, "duties": 1.5,
    "general": 1.0, "desirable": 0.5, "ignored": 0.0,
}
_PRE = (r"((key|job|main|your|the|minimum|essential|required|basic|primary|general"
        r"|additional|core|principal|physical|other) )*")
_JOIN = r"( *(,|and|&|/) *)?"
_REQ = (r"(requirements?|qualifications?|skills?|experience|knowledge|abilities|attributes"
        r"|competenc(y|ies)|criteria|certificat\w+|licen[cs]es|registrations)")
_DUTY = r"(responsibilities|responsibility|duties|tasks|accountabilities|activities)"
HEADINGS = [                 # checked in this order; the whole heading must match
    ("desirable",
     r"(desirable|preferred|nice[- ]to[- ]haves?|bonus( points)?|advantageous)"
     r"( skills| qualifications| criteria| requirements| experience)?"
     r"|(it )?would be (great|good|nice|a bonus|ideal) if you (have|had|can).*"),
    ("ignored",
     r"benefits|perks|what we (can )?offer( you)?|what's in it for you|why (join|work for) .+"
     r"|(pay|salary)( (and|&) (benefits|perks))?|rewards|about us|about the company"
     r"|(career )?progression( opportunities)?|career (development|path)( opportunities)?"
     r"|company (overview|profile)|(how )?to apply|equal opportunit\w+( employer)?|similar jobs.*"),
    ("required",
     _PRE + "(" + _REQ + _JOIN + r")+( required)?"
     r"|essential|what you('ll| will)? (need|bring)|about you|who you are"
     r"|(who|what) we('re| are) looking for|candidate profile|person specification"
     r"|the ideal candidate|(syarat|kelayakan).*"),
    ("duties",
     _PRE + "(" + _DUTY + _JOIN + r")+( will (involve|include))?"
     r"|the role( we're recruiting for)?|about the (role|job)( .*)?"
     r"|what you('ll| will)( be)? do(ing)?|(job|role) (description|overview|purpose)"
     r"|purpose of the role|you will be responsible for|tugas.*"),
]
FIELDS = {
    "title": r"(job title|title|position|role|vacancy)",
    "company": r"(company|company name|employer)",
    "about": r"about",
}
NOT_ASKED = re.compile(      # sentences that mention a skill without asking for it
    r"\bnot (required|needed|necessary|essential)\b"
    r"|\bno ([\w']+[ -]){0,4}(is |are )?(required|needed|necessary)\b"
    r"|\btraining\b[^.]{0,40}?\b(provided|given|offered)\b"
    r"|\breceiv(e|es|ing) (full |on[- ]the[- ]job )?training\b", re.I)
OPTIONAL = re.compile(
    r"\b(advantage(ous)?|preferred|preferably|desirable|a (big |distinct )?plus|a bonus"
    r"|ideally|nice to have|would be (great|good|nice|beneficial))\b(?!\s+(of|over)\b)", re.I)
REQUIRED = re.compile(r"\b(essential|must|mandatory|is required|are required)\b", re.I)
YEARS = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:\+|(?:-|to)\s*\d+)?\s*(?:or more )?years?'?(?:\s*(?:&|and|or) above)?\s+"
    r"(?:of\s+)?(?:[\w-]+\s+){0,3}?experience", re.I)
NO_EXPERIENCE = re.compile(
    r"\bno (previous |prior )?experience (is )?(needed|required|necessary)\b"
    r"|noexperienceneeded|\bfresh(er|ers| graduates?)\b", re.I)
CHECKS = [                   # things to confirm yourself; never written in the letter
    ("Education", r"\b(SPM|STPM|PMR|PT3|SKM|diploma|GCSEs?|GED|high school"
                  r"|level of education|certificate in|degree in)\b"),
    ("Languages/maths", r"\b(English|Bahasa( Malaysia| Melayu)?|Malay|Mandarin|Tamil"
                        r"|Chinese|maths|numeracy)\b"),
    ("Licence or permit", r"\b(driving licen[cs]e|driver'?s licen[cs]e|permit"
                          r"|forklift (licen[cs]e|certificat\w+)|GDL|valid B2)\b"),
    ("Own transport", r"\b(own (transport(ation)?|vehicle)|reliable transport(ation)?)\b"),
    ("Background check", r"\b(criminal record|background check|police clearance"
                         r"|drug (test|screen\w*))\b"),
]
BRITISH = re.compile(r"\b(organis|prioritis|maximis|minimis|utilis|optimis|palletis"
                     r"|despatch|labell|labour|colour|centre|licence)", re.I)
AMERICAN = re.compile(r"\b(organiz|prioritiz|maximiz|minimiz|utiliz|optimiz|palletiz"
                      r"|labeling|labeled|labor\b|color|center|licenses?\b)", re.I)


def parse_job(text):
    """Return (header fields, list of (section, sentence))."""
    fields, units, section = {}, [], "general"
    text = text.replace("\u2019", "'").replace("\u2013", "-").replace("\u2014", " - ")
    for raw in text.splitlines():
        line = raw.replace("**", "").strip().lstrip("-*\u2022\u00b7\u25aa\u25cf# ").strip()
        if not line:
            continue
        head, colon, rest = line.partition(":")
        head, rest = head.strip(" ;").lower(), rest.strip()
        if colon and rest and len(rest) <= 120:
            key = next((k for k, p in FIELDS.items() if re.fullmatch(p, head)), None)
            if key == "title" and len(rest.split()) > 8:   # a description, not a title
                key = None
            if key and key not in fields:
                fields[key] = rest
                continue
        found = next((s for s, p in HEADINGS if re.fullmatch(p, head)), None)
        if found:
            if found == "ignored" and rest:    # e.g. "Salary: RM 2,000" is one line only
                continue
            section, line = found, rest
        for sentence in re.split(r"(?<=[.!?])\s+|;\s*"
                                 r"|,?\s+but\s+(?!(?:an? )?(?:advantage|preferred|desirable))", line):
            if sentence:
                units.append((section, sentence))
    return fields, units


def classify(section, sentence):
    """The section a sentence really counts in, or None if it asks for nothing."""
    if section == "title":
        return section
    if section == "ignored":
        return None
    optional = OPTIONAL.search(sentence)
    if optional:
        return "desirable"
    if NOT_ASKED.search(sentence):
        return None
    return "required" if REQUIRED.search(sentence) else section


def usable_units(units):
    return [(c, t) for c, t in ((classify(s, t), t) for s, t in units) if c]


def prefers_british(text):
    return len(BRITISH.findall(text)) > len(AMERICAN.findall(text))


# ---------------------------------------------------------------------------
# 4. THE MATHS
# ---------------------------------------------------------------------------
def evidence(key, have=frozenset()):
    return 1.0 if key in have else SKILLS[key]["evidence"]


def analyse(units, have=frozenset()):
    """Return ({skill: numbers}, match score M)."""
    usable = usable_units(units)
    rows = {}
    for key, skill in SKILLS.items():
        hits = [(section, sentence) for section, sentence in usable
                if any(re.search(p, sentence, re.I) for p in skill["patterns"])]
        weight = sum(SECTION_WEIGHTS[section] for section, _ in hits)     # w_k
        rows[key] = {"hits": hits, "weight": weight, "v": math.log1p(weight)}
    total = sum(r["v"] for r in rows.values())
    for key, r in rows.items():
        r["demand"] = r["v"] / total if total else 0.0                    # d_k
        r["priority"] = r["demand"] * evidence(key, have)                 # p_k
    return rows, 100 * sum(r["priority"] for r in rows.values())          # M


def level(hits):
    sections = {section for section, _ in hits}
    if sections & {"required", "title"}:
        return "required"
    if sections == {"desirable"}:
        return "optional"
    return "duty" if "duties" in sections else "mentioned"


def claimable(kind):
    """Skills that have this kind of wording and that you have evidence for."""
    return [k for k, s in SKILLS.items() if s.get(kind) and s["evidence"] > 0]


def ranked(kind, rows):
    """Highest priority first. Ties keep the order of your original letter."""
    return sorted(claimable(kind), key=lambda k: -rows[k]["priority"])


def dcg(values):
    return sum(v / math.log2(i + 1) for i, v in enumerate(values, start=1))


def ndcg(order, rows, n=MAX_DUTIES):
    values = [rows[k]["priority"] for k in order]
    best = dcg(sorted(values, reverse=True)[:n])
    return dcg(values[:n]) / best if best else None


# ---------------------------------------------------------------------------
# 5. WRITING THE LETTER
# ---------------------------------------------------------------------------
def tex_escape(text):
    table = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$",
             "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}",
             "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
    return "".join(table.get(ch, ch) for ch in text)


def join(items):
    if len(items) < 3:
        return " and ".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


def extra_sentences(rows, have, spell):
    """Confirmed or self-written sentences for skills this advert asks for."""
    wanted = [k for k, s in SKILLS.items()
              if rows[k]["demand"] > 0 and evidence(k, have) > 0
              and (s.get("sentence") or (k in have and s.get("offer")))]
    wanted = sorted(wanted, key=lambda k: -rows[k]["demand"])[:MAX_EXTRA_SENTENCES]
    text = {k: SKILLS[k].get("sentence") or spell(SKILLS[k]["offer"]) for k in wanted}
    pair = ["teamwork", "independent"]
    if all(k in text and not SKILLS[k].get("sentence") for k in pair):
        first, second = sorted(pair, key=wanted.index)
        text[first] = "I work well both as part of a team and independently."
        del text[second]
    return [tex_escape(text[k]) for k in wanted if k in text]


def build_letter(rows, title, company, about="", family_note=True,
                 have=frozenset(), british=False):
    def spell(text):
        return text.replace("rganiz", "rganis") if british else text

    duties = ranked("duty", rows)[:MAX_DUTIES]
    strengths = [SKILLS[k]["strength"] for k in ranked("strength", rows)]

    additions = []
    focus = [spell(SKILLS[k]["focus"]) for k in ranked("focus", rows)
             if k in duties and rows[k]["demand"] > 0 and SKILLS[k]["evidence"] >= 1][:2]
    if focus:
        which = "both of which" if len(focus) == 2 else "which"
        additions.append(
            f"I was pleased to see that the role involves {' as well as '.join(focus)}, "
            f"{which} I handled in my previous role.")
    additions += extra_sentences(rows, have, spell)

    values = {
        "title": tex_escape(title),
        "company": tex_escape(company),
        "about": ", " + tex_escape(about) if about else "",
        "employer": tex_escape(EMPLOYER),
        "duties": spell(join([SKILLS[k]["duty"] for k in duties])),
        "strengths": spell(join(strengths + [ENVIRONMENT_STRENGTH])),
        "additions": "".join(" " + s for s in additions),
        "family": FAMILY_NOTE if family_note else "",
    }
    text = re.sub(r"<<(\w+)>>", lambda m: values[m.group(1)], TEMPLATE.strip())
    text = re.sub(r"(?<!\.)\.\.(?!\.)", ".", text)       # "Sdn. Bhd.." -> "Sdn. Bhd."
    paragraphs = [p if p.startswith("\\vspace") else
                  textwrap.fill(p, 64, break_long_words=False, break_on_hyphens=False)
                  for p in text.split("\n\n")]
    return "\n\n".join(paragraphs) + "\n", duties


# ---------------------------------------------------------------------------
# 6. COMMAND LINE
# ---------------------------------------------------------------------------
def short(text, width=88):
    return text if len(text) <= width else text[:width - 3] + "..."


def report(rows, score, units, tailored, have, explain):
    asked = sorted((k for k in rows if rows[k]["hits"]), key=lambda k: -rows[k]["demand"])
    print(f"{'skill':<28}{'n':>3}{'w':>6}{'demand d':>10}{'e':>5}{'priority p':>12}  asked as")
    for k in asked:
        r = rows[k]
        print(f"{SKILLS[k]['label']:<28}{len(r['hits']):>3}{r['weight']:>6.1f}"
              f"{r['demand']:>10.1%}{evidence(k, have):>5.1f}{r['priority']:>12.3f}"
              f"  {level(r['hits'])}")
        if explain:
            for section, sentence in r["hits"]:
                print(f"      [{section}] {sentence}")

    print(f"\nMatch score M = {score:.1f} / 100  (counts only skills this script knows)")
    musts = [k for k in asked if level(rows[k]["hits"]) == "required"]
    if musts:
        met = sum(evidence(k, have) > 0 for k in musts)
        print(f"Required skills you can back up: {met} of {len(musts)}")
    before = ndcg(claimable("duty"), rows)
    if before is not None:
        print(f"Duty order fit (nDCG): original {before:.3f} -> tailored "
              f"{ndcg(tailored, rows):.3f}")

    gaps = [k for k in asked if evidence(k, have) == 0]
    if gaps:
        print("\nAsked for, but not claimed in your letter (NOT added):")
        for k in gaps:
            seen = (f"in {SURVEY.get(k, 0)} of {SURVEY_SIZE} adverts surveyed"
                    if SURVEY_SIZE else "")
            print(f"  {SKILLS[k]['label']:<29}{level(rows[k]['hits']):<11}{seen}")
        easy = [k for k in gaps if SKILLS[k].get("offer")]
        own = [k for k in gaps if not SKILLS[k].get("offer")]
        if easy:
            print(f"If some are true of you, add only those: --have {','.join(easy)}")
        if own:
            print(f"For {', '.join(own)}: set evidence and write your own "
                  "'sentence' in SKILLS.")
    silent = [k for k in asked if k in have and not any(
              SKILLS[k].get(kind) for kind in ("duty", "strength", "offer", "sentence"))]
    if silent:
        print(f"Counted but not written (no 'sentence' yet): {', '.join(silent)}")

    usable = [(s, t) for s, t in usable_units(units) if s != "title"]
    checks = []
    years = [float(m) for _, sentence in usable for m in YEARS.findall(sentence)]
    if years:
        need = max(years)
        if YEARS_OF_EXPERIENCE is None:
            verdict = "compare with your own"
        else:
            diff = YEARS_OF_EXPERIENCE - need
            verdict = "you meet it" if diff >= 0 else f"you are {-diff:g} year(s) short"
        checks.append(f"Experience: {need:g} year(s) mentioned ({verdict})")
    if any(NO_EXPERIENCE.search(sentence) for _, sentence in units):
        checks.append("The advert says applicants without experience are welcome")
    for name, pattern in CHECKS:
        found = [t for _, t in usable if re.search(pattern, t, re.I)]
        checks += [f"{name}: {short(t, 70)}" for t in found[:1]]
    if checks:
        print("\nCheck before applying:")
        for item in checks:
            print(f"  - {item}")

    understood = {t for r in rows.values() for _, t in r["hits"]}
    missed = [t for _, t in usable
              if t not in understood and len(t.split()) >= 4 and not YEARS.search(t)
              and not any(re.search(p, t, re.I) for _, p in CHECKS)]
    if missed:
        print("\nLines the script did not understand (read these yourself):")
        for t in missed[:8]:
            print(f"  - {short(t)}")
        if len(missed) > 8:
            print(f"  ... and {len(missed) - 8} more")

    if not any(rows[k]["hits"] for k in claimable("duty")):
        print("\nWARNING: the advert names none of your duties. "
              "This warehouse letter may not suit the role.")
    if len(asked) < 3:
        print(f"\nWARNING: only {len(asked)} skill(s) recognised, "
              "so the score is not reliable.")


def main():
    parser = argparse.ArgumentParser(
        description="Tailor the cover letter to a job description.")
    parser.add_argument("job", help="text file holding the job description, or - for stdin")
    parser.add_argument("-o", "--output", help="output .tex file")
    parser.add_argument("--title", help="job title (overrides the advert)")
    parser.add_argument("--company", help="company name (overrides the advert)")
    parser.add_argument("--about", help='e.g. "a leading supplier of plumbing supplies"')
    parser.add_argument("--have", default="",
                        help="skills that are TRUE of you, e.g. teamwork,housekeeping")
    parser.add_argument("--spelling", choices=["auto", "british", "american"],
                        default="auto", help="auto = follow the advert")
    parser.add_argument("--no-family-note", action="store_true",
                        help="leave out the sentence ending about your family's accident")
    parser.add_argument("--standalone", action="store_true",
                        help="write a complete LaTeX document instead of the body only")
    parser.add_argument("--explain", action="store_true",
                        help="show which advert sentences matched each skill")
    args = parser.parse_args()

    have = set(I_HAVE) | {k.strip() for k in args.have.split(",") if k.strip()}
    unknown = have - set(SKILLS)
    if unknown:
        sys.exit(f"Unknown skill(s): {', '.join(sorted(unknown))}. "
                 f"Choose from: {', '.join(SKILLS)}")
    if args.job == "-":
        text = sys.stdin.read()
    else:
        try:
            text = Path(args.job).read_text(encoding="utf-8-sig", errors="replace")
        except OSError as error:
            sys.exit(f"Cannot read {args.job}: {error.strerror}")

    fields, units = parse_job(text)
    title = args.title or fields.get("title", "")
    title = re.sub(r"\s+(position|role|job|vacancy)$", "", title.strip(" ."), flags=re.I)
    company = (args.company or fields.get("company", "")).strip()
    about = (args.about or fields.get("about", "")).strip(" .")
    if not title or not company:
        sys.exit("Job title or company not found. Add 'Title: ...' and 'Company: ...' "
                 "lines to the job file, or use --title and --company.")
    if about and not re.match(r"(a|an|the|one of)\b", about, re.I):
        print("Note: 'About' skipped. Write it like 'a leading supplier of ...'.\n")
        about = ""
    about = about[:1].lower() + about[1:]

    units.append(("title", title))
    british = args.spelling == "british" or (args.spelling == "auto"
                                             and prefers_british(text))
    rows, score = analyse(units, have)
    letter, tailored = build_letter(rows, title, company, about,
                                    not args.no_family_note, have, british)

    slug = re.sub(r"[^A-Za-z0-9]+", "_", company).strip("_") or "tailored"
    output = Path(args.output or f"cover_letter_{slug}.tex")
    if args.job != "-" and output.resolve() == Path(args.job).resolve():
        sys.exit("The output file must differ from the job file.")
    output.write_text(DOCUMENT % letter if args.standalone else letter, encoding="utf-8")

    print(f"Role    : {title}\nCompany : {company}")
    print(f"Spelling: {'British' if british else 'as in your original'}\n")
    report(rows, score, units, tailored, have, args.explain)
    if not about:
        print("\nNote: no company description, so that phrase was left out.")
    print(f"\nWrote {output}")


if __name__ == "__main__":
    main()
