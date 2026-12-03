"""scotus.py -- a pending Supreme Court case: its docket, filings and the decision below, as one
PDF for the tablet plus Obsidian notes, and the authorities the parties fight over.

    tribonian scotus fetch 25-579
        The Court's docket (supremecourt.gov/RSS/Cases/JSON/25-579.json, Proceedings and
        Orders) -> cases/scotus/25-579.json, and every filed PDF it links (proofs of service
        and word-count certificates skipped) -> cases/scotus/25-579/, with pdftotext -layout
        beside each. Not CourtListener: no API limit. Rerun any time; only new filings download.

    tribonian scotus build 25-579 [--amici] [--appendix] [--depth N]
        One PDF, pdf/Pending SCOTUS/<slug>.pdf, in parts: the Clerk's question presented, the
        decision below (from the local database), the cert-stage filings, the merits filings.
        Notes: md-cases/Pending SCOTUS/<slug>.md (the docket) and one per filing.
        Authorities: each filing's reporter citations, resolved to CourtListener clusters
        through the local database, and which filings share them (bibliographic coupling).
        --amici   include amicus briefs (default: the parties' filings only)
        --appendix  keep appendices (the petition's appendix repeats the decision below)
        --depth N  also write case notes for the decision below and every authority the
                   filings cite (depth 1), and what those cite (depth 2, ...), the same way
                   casemap.py map does: full text for the first --text steps (default 1),
                   stubs beyond. Then tribonian build builds their PDFs.

    tribonian scotus recent [--json] [--days 365]
        What the Court did in the last year, from its public pages -> cases/scotus/_recent.json:
        opinions (opinions/slipopinion/<term>), cases granted review (orders/<term>grantednotedlist.pdf)
        and the orders lists (orders/ordersofthecourt/<term>: grants, summary dispositions, denials,
        orders in pending cases). Order PDFs are kept in cases/scotus/_recent/. There is no public
        list of all pending petitions for certiorari; a petition appears only once the Court acts.

No language model anywhere: regular expressions, text layout, set arithmetic.
"""
import argparse, json, re, sqlite3, subprocess, sys, time, urllib.parse
from difflib import SequenceMatcher
from collections import Counter, OrderedDict
from datetime import date, datetime
from pathlib import Path

from tribonian import case2md as c
from tribonian import extract
from tribonian import lawcites

SCOTUS = c.CASES / "scotus"
FEED = "https://www.supremecourt.gov/RSS/Cases/JSON/%s.json"
SITE = "https://www.supremecourt.gov/"
UA = "Mozilla/5.0 (X11; Linux x86_64) case2md/0.3"
FOLDER = "Pending SCOTUS"
SKIP_LINK = re.compile(r"proof of service|certificate|affidavit", re.I)


def norm_number(s):
    """'25-579', '25-00579', 'No. 25-579 ' -> '25-579'; an application, '26A476' or '26a00476' -> '26A476'
    (its own docket: '26-476' is a different case)."""
    m = re.search(r"(\d{2})([-Aa])0*(\d+)", s or "")
    if not m:
        sys.exit("cannot read %r as a docket number like 25-579 or an application like 26A476" % s)
    return "%s%s%s" % (m.group(1), "-" if m.group(2) == "-" else "A", m.group(3))


def below_ref(feed):
    """The case below as (CourtListener court id or None, its case number): federal courts of appeals only,
    which the feed names ("United States Court of Appeals for the Fourth Circuit")."""
    num = (feed.get("LowerCourtCaseNumbers") or "").strip("() ").split(",")[0].strip()
    m = re.search(r"for the (.+?) Circuit", feed.get("LowerCourt") or "", re.I)
    return (CIRCUITS.get(m.group(1).lower()) if m else None), num


def below_cmd(args):
    """Fetch the docket of the case below from RECAP (tribonian case recap fetch --court --number)."""
    num = norm_number(args.number)
    if not case_file(num).exists():
        sys.exit("No. %s isn't fetched: run tribonian scotus fetch %s first" % (num, num))
    feed = json.loads(case_file(num).read_text(encoding="utf-8"))["feed"]
    court, below = below_ref(feed)
    if not below:
        sys.exit("No. %s: the Court's docket names no case number below" % num)
    if not court:
        sys.exit("No. %s: the case below is in %s, No. %s; only federal courts of appeals are in RECAP"
                 % (num, feed.get("LowerCourt") or "a court the feed doesn't name", below))
    print("No. %s: below is %s No. %s" % (num, court, below))
    c.recap_fetch(argparse.Namespace(docket=None, court=court, number=below, docs=None, all=False))


def get(url, out=None):
    """curl, because supremecourt.gov's front end refuses some clients. -> bytes, or None on failure."""
    cmd = ["curl", "-sSfL", "--retry", "2", "-m", "180", "-A", UA] + (["-o", str(out)] if out else [])
    r = subprocess.run(cmd + ["--", url], capture_output=True)   # -- : a feed URL is never read as a flag; -o must come before it
    if r.returncode:
        print("  ! %s: %s" % (url, r.stderr.decode(errors="replace").strip()[:200]))
        return None
    return out.read_bytes() if out else r.stdout


def when(s):
    """'Nov 14 2025' -> '2025-11-14'; '' when unparsed (callers treat '' as unknown, never compare it to a date)."""
    for fmt in ("%b %d %Y", "%B %d, %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime((s or "").strip(), fmt).date().isoformat()
        except ValueError:
            pass
    if s and s not in _undated:
        _undated.add(s)
        print("  ! unparsed date %r" % s)
    return ""


_undated = set()


# ---------------------------------------------------------------- what each docket entry is

def classify(text):
    """Docket text -> (kind, side, filer). side: 'petitioner' | 'respondent' | 'neither' | ''."""
    t = " ".join((text or "").split())
    side = ""
    m = re.search(r"\b(?:in support of|supporting)\s+(?:the\s+)?(petitioners?|respondents?|neither party)", t, re.I)
    if m:
        side = "neither" if m.group(1).lower().startswith("neither") else m.group(1).lower().rstrip("s")
    m = re.match(r"(?i)brief amic(?:us|i) curiae of (.+?)(?:\s+(?:in support of|supporting)\b.*)?\s+filed", t) or \
        re.match(r"(?i)amic(?:us|i) (?:curiae )?brief of (.+?),?\s+(?:submitted|filed)", t)     # an application's
    if m:
        return "amicus", side, m.group(1).strip(" ,.")
    # an application (26A476): the application, the response, the reply
    if re.match(r"(?i)^application \(\d+A\d+\) for .+?\b(?:submitted|filed)\b", t):
        return "application", "petitioner", ""
    m = re.match(r"(?i)^response to application from respondents? (.+?)\s+filed", t)
    if m:
        return "app-response", "respondent", m.group(1).strip(" ,.")
    m = re.match(r"(?i)^reply of applicants? (.+?)\s+filed", t)
    if m:
        return "app-reply", "petitioner", m.group(1).strip(" ,.")
    rules = [
        (r"(?i)^petition for a writ of certiorari", "petition", "petitioner"),
        (r"(?i)^brief of respondents?\b.*\bin opposition", "opposition", "respondent"),
        (r"(?i)^reply of petitioners?", "reply", "petitioner"),
        (r"(?i)^(?:reply )?brief of petitioners?\b.*\b(?:reply|in reply)", "reply", "petitioner"),
        (r"(?i)^reply brief of petitioners?", "reply", "petitioner"),
        (r"(?i)^brief of petitioners?\b", "brief", "petitioner"),
        (r"(?i)^brief of respondents?\b", "brief", "respondent"),
        (r"(?i)^joint appendix", "joint-appendix", ""),
        (r"(?i)^supplemental brief of petitioners?", "supplemental", "petitioner"),
        (r"(?i)^supplemental brief of respondents?", "supplemental", "respondent"),
        (r"(?i)^(?:letter|motion|application|waiver|record|response|consent|blanket|notice)", "other", ""),
    ]
    for pat, kind, s in rules:
        if re.match(pat, t):
            m = re.match(r"(?i)^(?:reply |supplemental )?(?:brief )?(?:of )?(?:petitioners?|respondents?)\s+(.+?)\s+(?:in opposition\s+)?filed", t)
            return kind, s or side, (m.group(1).strip(" ,.") if m else "")
    return "other", side, ""


def stage_dates(entries):
    """-> (date cert granted, date argued), ISO, or ''."""
    grant = next((e["date"] for e in entries if re.search(r"(?i)\bpetition granted\b", e["text"])), "")
    argued = next((e["date"] for e in entries if re.match(r"(?i)^argued\b", e["text"])), "")
    return grant, argued


def stage_of(day, grant, argued):
    if not day:   # unparsed date (when() already warned): nothing to compare, take the default
        return "cert"
    if argued and day >= argued:
        return "after argument"
    if grant and day > grant:
        return "merits"
    return "cert"


# ---------------------------------------------------------------- fetch

def case_file(num):
    return SCOTUS / ("%s.json" % num)


def brief_text(link):
    """A filing's text: extract.py's (<docket>/extracted/<name>.txt) when it is there, else the text fetch
    wrote beside the PDF before extract.py (a docket not extracted yet)."""
    if link.get("pdf"):
        txt, _ = extract.out_paths(c.ROOT / link["pdf"])
        if txt.exists():
            return txt.read_text(encoding="utf-8", errors="replace")
    p = link.get("txt")
    return (c.ROOT / p).read_text(encoding="utf-8", errors="replace") if p and (c.ROOT / p).exists() else ""


def fetch(args):
    num = norm_number(args.number)
    SCOTUS.mkdir(parents=True, exist_ok=True)
    raw = get(FEED % num)
    if not raw:
        sys.exit("could not read the docket for %s" % num)
    feed = json.loads(raw.decode("utf-8-sig"))
    folder = SCOTUS / num
    folder.mkdir(exist_ok=True)
    old = json.loads(case_file(num).read_text(encoding="utf-8")) if case_file(num).exists() else {}
    have = {l["url"]: l for e in old.get("entries", []) for l in e.get("links", [])}

    entries = []
    for i, p in enumerate(feed.get("ProceedingsandOrder") or []):
        e = {"n": i + 1, "date": when(p.get("Date")), "text": " ".join((p.get("Text") or "").split()), "links": []}
        e["kind"], e["side"], e["filer"] = classify(e["text"])
        for l in p.get("Links") or []:
            url = l.get("DocumentUrl") or ""
            ent = dict(have.get(url) or {})
            ent.update({"desc": (l.get("Description") or "").strip(), "file": l.get("File") or "", "url": url})
            e["links"].append(ent)
        entries.append(e)
    grant, argued = stage_dates(entries)
    for e in entries:
        e["stage"] = "application" if "A" in num else stage_of(e["date"], grant, argued)

    qp = feed.get("QPLink") or ""
    qp_url = urllib.parse.urljoin(SITE + "docket/DocketFiles/HTML/Public/", qp) if qp else ""   # relative to the docket page
    data = {"number": num, "feed": {k: v for k, v in feed.items() if k != "ProceedingsandOrder"},
            "source": FEED % num, "retrieved": date.today().isoformat(), "granted": grant, "argued": argued,
            "qp": {"url": qp_url, **({k: v for k, v in old.get("qp", {}).items() if k != "url"})} if qp_url else {},
            "entries": entries}

    def save():
        case_file(num).write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")

    def pull(link, name):
        out = folder / name
        if not out.exists() or out.stat().st_size == 0:
            if get(link["url"], out) is None:
                return "!"
            new = True
        else:
            new = False
        txt, _ = extract.out_paths(out)          # the text and its footnotes, from the PDF (extract.py)
        if extract.stale(out):
            try:
                extract.extract(out)
            except Exception as e:
                print("  extract failed: %s: %s" % (out.name, e))
                return "!"
        link["pdf"], link["txt"] = str(out.relative_to(c.ROOT)), str(txt.relative_to(c.ROOT))
        link["chars"] = len(extract.plain(txt.read_text(encoding="utf-8", errors="replace")).strip())
        save()
        return "+" if new else "="

    print("%s v. %s, No. %s" % (data["feed"].get("PetitionerTitle", "?").replace(", Petitioners", ""),
                                data["feed"].get("RespondentTitle", "?"), num))
    fd = data["feed"]
    print("  below: %s %s%s; %s" % (fd.get("LowerCourt", ""), fd.get("LowerCourtCaseNumbers", ""),
                                    ", decided %s" % fd["LowerCourtDecision"] if fd.get("LowerCourtDecision") else "",
                                    "application (no petition for certiorari)" if "A" in num else
                                    "cert granted %s; argued %s" % (grant or "-", argued or "-")))
    save()
    if qp_url:
        mark = pull(data["qp"], "question-presented.pdf")
        print("  %s question presented" % mark)
    for e in entries:
        marks = []
        for l in e["links"]:
            if SKIP_LINK.search(l["desc"]) or not l["url"]:
                continue
            name = Path(urllib.parse.unquote(urllib.parse.urlparse(l["url"]).path)).name
            marks.append(pull(l, re.sub(r"[^\w.\-]+", "_", name)))
        if marks or e["kind"] != "other":
            print("  %s %s  %-13s %-10s %s" % ("".join(marks) or " ", e["date"], e["kind"], e["side"] or "", e["text"][:80]))
    print("  (+ downloaded, = already here, ! failed)")
    print("saved %s" % case_file(num).relative_to(c.ROOT))
    warn = []
    data_ = json.loads(case_file(num).read_text(encoding="utf-8"))
    ensure_below(data_, c.local_db(), warn)        # the decision below too: its case file and note
    for w in warn:
        print("  note:", w)
    print("next:  tribonian scotus build %s" % num)



# ================================================================ reading a brief
# Briefs are typeset booklets: page numbers alone at the head or foot ("12", "viii", "(I)",
# "3a"), a cover, front matter in roman pages, the body from page 1, appendices in "a" pages.
# The structure is given by the brief's own table of contents: each entry is found again in the
# body (on the page the table names, or next to it), and its indent and label (I., A., 1., a.)
# give the nesting. Between headings the RECAP layout reader does paragraphs, quotations and
# footnotes, so the text reaches the same renderer as every other document.

LABEL_RE = re.compile(r"^\s*\(?([ivxlcdm]{1,7}|[IVXLCDM]{1,7}|\d{1,3}a?)\)?\s*$")
TOC_PAGE_RE = re.compile(r"^\s*(?:(\(?[ivxlcdmIVXLCDM]+\)?|\d+a?)(?:\s*[-–,]\s*\d+a?)*|passim)\s*$")
TOC_LEAD_RE = re.compile(r"^(.*?)(?:\s*\.(?:\s{0,3}\.){2,}\s*|\s{3,})((?:\(?[ivxlcdmIVXLCDM]+\)?|\d+a?)(?:\s*[-–,]\s*\d+a?)*)\s*$")
ENTRY_LABEL_RE = re.compile(r"^([IVX]{1,5}|[A-Z]|[a-z]|\d{1,2})\.\s+(.*)$")
QP_RE = re.compile(r"^\s*QUESTIONS?\s+PRESENTED\b", re.I)
RANK = {"roman": 0, "upper": 1, "digit": 2, "lower": 3}


def page_label(lines):
    """Remove the page number at the head or foot of a page. -> (label or '', lines)."""
    from tribonian.extract import NOTES_START
    stop = next((i for i, l in enumerate(lines) if l == NOTES_START), len(lines))   # extract.py's notes block
    idx = [i for i, l in enumerate(lines[:stop]) if l.strip()]
    for i in (idx[:1] + idx[-1:]) if idx else []:
        m = LABEL_RE.match(lines[i])
        if m:
            return m.group(1).lower(), lines[:i] + [""] + lines[i + 1:]
    return "", lines


def norm(t):
    return re.sub(r"[^0-9a-z]", "", (t or "").lower())


def words_of(*texts):
    """Word counts (lower case) of the texts: the vocabulary despace splits headings into."""
    return Counter(w for t in texts for w in re.findall(r"[a-z]+(?:[’'][a-z]+)?", t.lower()))


def word_score(w, vocab):
    """log of the word's share of the vocabulary, or None if it is not a word: seen fewer than three times
    (fragments of letter-spaced text, "sary", "pri", are rare), or a single letter other than a and i."""
    import math
    n = vocab.get(w.lower(), 0)
    if n < 3 or (len(w) == 1 and w.lower() not in "ai"):
        return None
    return math.log(n / vocab["__total__"]) if "__total__" in vocab else math.log(n / sum(vocab.values()))


def split_words(s, vocab):
    """'AMICICATHOLICFAMILIES' -> 'AMICI CATHOLIC FAMILIES': the likeliest split into vocab words
    (the product of their frequencies). A stretch no word fits (a name) stays, at a cost per letter."""
    import math
    unknown = math.log(1 / vocab["__total__"]) - 2           # per letter: worse than any word
    best = [(0.0, [])] + [None] * len(s)
    for i in range(1, len(s) + 1):
        for j in range(max(0, i - 30), i):
            if best[j] is None:
                continue
            sc = word_score(s[j:i], vocab)
            sc = sc if sc is not None else unknown * (i - j)
            if best[i] is None or best[j][0] + sc > best[i][0]:
                best[i] = (best[j][0] + sc, best[j][1] + [s[j:i]])
    return " ".join(best[-1][1]) if best[-1] else None


def despace(text, vocab):
    """Letter-spaced capitals from pdftotext ("A M I C I C A T H O L I C FA M I L I E S", "H A S") -> words again.
    vocab: words_of the docket's filings. Two steps:
    1. where three or more tokens of one or two letters (or a lone ’) run together, the whole stretch of
       letter tokens around them is joined and split again into the likeliest vocab words (the spacing
       gives no word breaks)
    2. two to four capital tokens are joined when together they are a word much commoner than the rarest
       of them ("PRI MARY", "NECES SARY", "PRES CHO OLS"), so "IN TO" stays two words"""
    if not vocab:
        return " ".join(text.split())
    vocab = Counter(vocab)
    vocab["__total__"] = sum(vocab.values())
    toks, out, k = text.split(), [], 0
    caps = lambda t: re.fullmatch(r"[A-Z’']+", t)
    word = lambda t: re.fullmatch(r"[A-Za-z’']+", t)           # "Religious E x e mp t i o n s" is spaced too
    short = lambda t: word(t) and len(re.sub(r"[’']", "", t)) <= 2
    while k < len(toks):
        j = k
        while j < len(toks) and short(toks[j]):
            j += 1
        if j - k >= 3:                         # letter-spaced: the whole stretch of capitals around it, split again
            while k > 0 and out and word(out[-1]):
                k -= 1
                out.pop()
            while j < len(toks) and word(toks[j]):
                j += 1
            out += split_words("".join(toks[k:j]), vocab).split()
            k = j
        else:
            out.append(toks[k])
            k += 1
    count = lambda t: vocab.get(t.lower(), 0)
    i = 0
    while i < len(out):
        for n in (4, 3, 2):
            part = out[i:i + n]
            whole = "".join(part)
            if len(part) == n and all(caps(t) for t in part) and word_score(whole, vocab) is not None and \
                    min(count(t) for t in part) < count(whole) / 10:
                out[i:i + n] = [whole]
                break
        i += 1
    return " ".join(out)


def label_type(lab, stack):
    if re.fullmatch(r"\d+", lab):
        return "digit"
    if lab.islower():
        return "lower"
    prev = next((s for s in reversed(stack) if s[0] == "upper"), None)
    if len(lab) == 1 and prev and ord(lab) == ord(prev[1]) + 1:
        return "upper"                       # "C." after "B.", "I." after "H."
    if c.is_roman(lab):
        return "roman"
    return "upper"


def read_toc(pages):
    """pages: [(label, [lines])] of the front matter -> entries {label, text, page, level}."""
    rows, on = [], False
    for lab, lines in pages:
        for l in lines:
            t = l.strip()
            if re.match(r"(?i)^table of contents$", t):
                on = True
                continue
            if not on:
                continue
            if re.match(r"(?i)^table of (authorities|cited authorities)$", t) or re.match(r"(?i)^table of authorities", t) and not TOC_LEAD_RE.match(t):
                on = False
                break
            if not t or re.fullmatch(r"(?i)page\(?s?\)?", t):
                continue
            # a contents page that runs over: "TABLE OF CONTENTS—Continued" heads the next page
            cont = re.match(r"(?i)^table of contents\s*[-–—(]*\s*continued\)?\s*", t)
            if cont:
                t = t[cont.end():]
                if not t or re.fullmatch(r"(?i)page\(?s?\)?", t):
                    continue
                l = " " * (len(l) - len(l.lstrip())) + t
            rows.append(l.rstrip())
        if rows and not on:
            break
    entries, cur = [], None
    for l in rows:
        ind = len(l) - len(l.lstrip())
        if cur is None:
            cur = {"ind": ind, "text": ""}
        m = TOC_LEAD_RE.match(l.strip())
        body = m.group(1) if m else l.strip()
        cur["text"] = c.join_lines([cur["text"], body]) if cur["text"] else body
        if m or l.rstrip().endswith(":"):
            cur["page"] = m.group(2).strip("()").lower() if m else ""
            entries.append(cur)
            cur = None
    out, stack = [], []
    for e in entries:
        text = e["text"].strip().rstrip(":").strip()
        m = ENTRY_LABEL_RE.match(text)
        if m:
            typ = label_type(m.group(1), stack)
            while stack and RANK[stack[-1][0]] >= RANK[typ]:
                stack.pop()
            stack.append((typ, m.group(1)))
            out.append({"label": m.group(1), "text": m.group(2).strip(), "page": e["page"], "level": 1 + len(stack)})
        else:
            stack = []
            out.append({"label": "", "text": text, "page": e["page"], "level": 1})
    return out


def find_heading(lines, labels, pos, e):
    """Index range (i, j) of the body lines that hold TOC entry e, searching from pos, or None."""
    want = norm((e["label"] + " " if e["label"] else "") + e["text"])
    bare = norm(e["text"])
    if not bare:
        return None
    page = e["page"]
    ok_pages = {page}
    if page.isdigit():
        ok_pages |= {str(int(page) - 1), str(int(page) + 1)}
    for i in range(pos, len(lines) if page else min(len(lines), pos + 400)):
        if page and labels[lines[i].pi] not in ok_pages:
            if labels[lines[i].pi].isdigit() and page.isdigit() and int(labels[lines[i].pi]) > int(page) + 1:
                return None
            continue
        s, j = "", i
        while j < len(lines) and len(s) < len(want) + 4 and j - i < 8:
            s += norm(lines[j].text)
            j += 1
            for w in (want, bare):
                if s[:len(w)] == w or (len(s) >= len(w) and SequenceMatcher(None, s[:len(w)], w).ratio() >= 0.92):
                    if len(s) - len(w) <= 6:           # the heading fills its lines (a footnote mark at most)
                        return i, j
    return None


def classify_side(cover):
    sq = re.sub(r"[^A-Z]", "", cover.upper())
    for pat, side in (("NEITHERPARTY", "neither"), ("SUPPORTINGPETITIONER", "petitioner"), ("SUPPORTOFPETITIONER", "petitioner"),
                      ("SUPPORTINGRESPONDENT", "respondent"), ("SUPPORTOFRESPONDENT", "respondent"),
                      ("SUPPORTINGREVERSAL", "petitioner"), ("SUPPORTINGAFFIRMANCE", "respondent")):
        if pat in sq:
            return side
    return ""


def fill_labels(labs):
    """A page whose number pdftotext lost (a heading page, a page ending in footnotes) takes it
    from its neighbours: '', '2' -> '1', '2'; 'ii', '' -> 'ii', 'iii'. The cover stays ''."""
    labs = list(labs)
    def step(lab, d):
        if re.fullmatch(r"\d+", lab):
            return str(int(lab) + d) if int(lab) + d > 0 else ""
        m = re.fullmatch(r"(\d+)a", lab)
        if m:
            return "%da" % (int(m.group(1)) + d) if int(m.group(1)) + d > 0 else ""
        if c.is_roman(lab.upper()):
            n = c.from_roman(lab.upper()) + d
            return c.to_roman(n).lower() if n > 0 else ""
        return ""
    for _ in range(3):                         # the next page first: '' between 'xvii' and '2' is '1'
        for k in range(1, len(labs)):
            if not labs[k]:
                if k + 1 < len(labs) and labs[k + 1]:
                    labs[k] = step(labs[k + 1], -1)
                elif labs[k - 1]:
                    labs[k] = step(labs[k - 1], 1)
    return labs


def appendix_cover(ls):
    """A separately captioned appendix bound after the brief: a cover page ("Nos. 26A476 & 26A477 ... IN THE
    Supreme Court ...") whose title is "APPENDIX TO OPPOSITION ..." or "SUPPLEMENTAL APPENDIX"."""
    top = [x.strip() for x in ls if x.strip()][:25]
    return bool(top) and bool(re.match(r"(?i)nos?\.\s*\d", top[0]) or top[0].upper() == "IN THE") and \
        any(re.fullmatch(r"(?:SUPPLEMENTAL\s+)?APPENDIX\b[A-Z0-9 ,.'’()&-]*", x) for x in top)


# "APPENDIX A —", "Appendix B:", "APPENDIX: LIST OF AMICI" (one appendix, no letter); not "APPENDIX TO PETITION"
APP_TITLE_RE = re.compile(r"(?i)^\s*app(?:endix|\.)(?:\s+([A-Z]|\d+)(?=\s*(?:[—–:.\-]|$)))?(?=\s*(?:[—–:.\-]|$))")
APP_HEAD_RE = re.compile(r"\s*App(?:endix|\.)\s+[A-Z]{1,2}\s*")                  # a page's running head: "Appendix C"
APP_TOC_RE = re.compile(r"(?i)^\s*(?:appendix\s+)?(?:table of (?:contents|appendices)|contents|index to appendi(?:x|ces))\s*$")


def appendix_contents(pages):
    """The appendix's own contents page(s) [(label, lines)] -> its appendices, [{label, text, page, level}]: an entry
    is the lines up to a page number after dot leaders, and a line starting "Appendix X" always starts one (a title
    with no page of its own above the items it holds takes the next entry's page). Only the "Appendix X" entries are
    kept: they are the headings; the items under them (statutes, orders) are not."""
    from tribonian.extract import NOTES_START, drop_marks
    entries, cur, on = [], None, False
    for lab, ls in pages:
        for l in ls:
            if l == NOTES_START:
                break
            t = drop_marks(l).strip()
            if APP_TOC_RE.match(t):
                on = True
                continue
            if not on or not t or re.fullmatch(r"(?i)page\(?s?\)?", t):
                continue
            ind = len(l) - len(l.lstrip())
            if cur and cur["text"] and (APP_TITLE_RE.match(t) or (cur["title"] and ind <= cur["ind"])):
                entries.append(cur)                # a new appendix; or a title's own line done (what wraps from it
                cur = None                         # is indented under it; an item it holds starts at its margin)
            if re.fullmatch(r"\d+a", t) and cur:  # the entry's page number on a line of its own
                cur["page"] = t
                entries.append(cur)
                cur = None
                continue
            cur = cur or {"text": "", "page": "", "ind": ind, "title": bool(APP_TITLE_RE.match(t))}
            m = TOC_LEAD_RE.match(t)
            body = m.group(1) if m else t
            if re.search(r"[A-Z]-$", cur["text"]) and body[:1].isupper():
                cur["text"] = cur["text"][:-1] + body      # "PRO-" + "VISIONS": capitals broken at a line's end
            else:
                cur["text"] = c.join_lines([cur["text"], body]) if cur["text"] else body
            if m:
                cur["page"] = m.group(2).strip("()").lower()
                entries.append(cur)
                cur = None
    if cur and cur["text"]:
        entries.append(cur)
    for i, e in enumerate(entries):
        if not e["page"]:
            e["page"] = next((x["page"] for x in entries[i + 1:] if x["page"]), "")
    return appendix_heads(entries)


def appendix_heads(entries):
    """Contents entries [{text, page}] -> the appendix's headings: its "Appendix X" titles ("APPENDIX A — ORDER OF ..."
    -> label "Appendix A", title "ORDER OF ..."), or, when it lists none (one appendix of provisions or documents),
    every entry on an appendix page ("U.S. Const. Art. VI, cl. 2 ... 1a")."""
    on = [e for e in entries if re.fullmatch(r"\d+a", e.get("page") or "")]
    titled = [(e, APP_TITLE_RE.match(e["text"])) for e in on if APP_TITLE_RE.match(e["text"])]
    if titled:
        return [{"label": ("Appendix " + m.group(1).upper()) if m.group(1) else "Appendix",
                 "text": e["text"][m.end():].strip(" :—–-.") or e["text"], "page": e["page"], "level": 2} for e, m in titled]
    return [{"label": "", "text": e["text"], "page": e["page"], "level": 2} for e in on[:60]]


def split_brief(text, appendix=False):
    """-> dict(cover, front [(label, lines)], body [(label, lines)], qp [(label, lines)], toc)."""
    pages = [page_label(p.replace("\r", "").split("\n")) for p in text.split("\f")]
    pages = [(lab, ls) for lab, ls in pages if any(x.strip() for x in ls) or lab]
    labs = fill_labels([lab for lab, ls in pages])
    pages = [(labs[k], ls) for k, (lab, ls) in enumerate(pages)]
    start = next((k for k, (lab, ls) in enumerate(pages) if lab == "1" and k > 0), None)   # a "1" on the cover is not page 1
    if start is None:                         # no page numbers: everything after the cover
        start = 1 if len(pages) > 1 else 0
    end = len(pages)
    for k in range(start + 1, len(pages)):
        lab, ls = pages[k]
        first = next((x.strip() for x in ls if x.strip()), "")
        if re.fullmatch(r"\d+a", lab) or re.fullmatch(r"APPENDIX(?:\s+[A-Z])?", first) or appendix_cover(ls):
            end = k
            break
    for k in range(end, len(pages)):          # an appendix page's running head ("Appendix C"): not text
        lab, ls = pages[k]
        i = next((i for i, x in enumerate(ls) if x.strip()), None)
        if i is not None and APP_HEAD_RE.fullmatch(ls[i]):
            pages[k] = (lab, ls[:i] + [""] + ls[i + 1:])
    front = pages[1:start] if start > 0 else []
    qp = [p for p in front if QP_RE.match(next((x for x in p[1] if x.strip()), ""))]
    return {"cover": "\n".join(pages[0][1]) if pages else "", "front": front, "qp": qp,
            "body": pages[start:end] + (pages[end:] if appendix else []), "toc": read_toc(front),
            "appendix_pages": len(pages) - end, "main": end - start}


def segment_blocks(lines, labels, prev_pi, demote=True):
    """recap_blocks on one stretch between headings, with a page marker if it starts a new page.
    demote: the table of contents gives the headings, so a heading the layout reader guessed
    becomes a bold line ("A." + its title) instead of an outline entry."""
    if not lines:
        return []
    blocks = c.recap_blocks(lines, labels)
    if demote:
        out, lab = [], None
        for b in blocks:
            if b["kind"] == "h":
                lab = b["label"]
                continue
            if lab is not None:
                if b["kind"] == "title":
                    b = dict(b, kind="head", pieces=[(lab + ". ", b["pieces"][0][1])] + b["pieces"])
                else:
                    out.append({"kind": "head", "pieces": [(lab + ".", 0)]})
                lab = None
            out.append(b)
        blocks = out
    if blocks and lines[0].pi != prev_pi:
        blocks[0]["pieces"].insert(0, c.El("page-number", {"label": labels[lines[0].pi]}))
    return blocks


def read_brief(text, f, oi, warn, appendix=False, vocab=None):
    """One brief -> the opinion dict render_md / render_tex print. vocab: words_of every filing in the docket
    (a word letter-spaced in one brief's headings is usually written plainly in another); default its own."""
    sp = split_brief(text, appendix)
    vocab = vocab or words_of(text)
    for e in sp["toc"]:
        e["text"] = despace(e["text"], vocab)
    keep = sp["qp"] + sp["body"]
    mylabels = [lab or str(k + 1) for k, (lab, ls) in enumerate(keep)]
    lines, footnotes, _ = c.layout_pages("\f".join("\n".join(ls) for lab, ls in keep))
    labels = mylabels
    nqp = len(sp["qp"])
    # headings: "Questions Presented" first, then the table of contents, found in order
    heads = []                                  # (i, j, entry)
    if nqp:
        k = next((k for k, l in enumerate(lines) if l.pi < nqp and QP_RE.match(l.text)), None)
        if k is not None:
            heads.append((k, k + 1, {"label": "", "text": "Questions Presented", "level": 1, "page": ""}))
    pos = next((k for k, l in enumerate(lines) if l.pi >= nqp), len(lines))
    missed = []
    for e in sp["toc"]:
        if e["page"] and not re.fullmatch(r"\d+", e["page"]):
            continue                            # front matter (roman pages) and appendices; "Statement:" (no page) is looked for
        r = find_heading(lines, labels, pos, e)
        if r is None:
            missed.append(e)
            continue
        heads.append((r[0], r[1], e))
        pos = r[1]
    for e in missed:
        warn("heading not found in the text: %s%s (p. %s)" % (e["label"] + ". " if e["label"] else "", e["text"][:60], e["page"]))
    # --appendix: the appendix gets its own heading (an outline and contents entry under the filing)
    main_ = nqp + sp["main"]
    k = next((k for k, l in enumerate(lines) if l.pi >= main_), None) if appendix else None
    if k is not None and (not heads or k >= heads[-1][1]):
        first = lines[k].text.strip()
        heads.append((k, k + 1 if re.fullmatch(r"(?i)appendix(\s+[a-z])?", first) else k,
                      {"label": "", "text": "Appendix", "level": 1, "page": labels[lines[k].pi]}))
        # the appendix's own table of contents ("APPENDIX A: ... 1a"): its entries are headings under Appendix, found
        # in the text as the brief's are
        # its contents page(s) (the page, and the pages after it that still list entries)
        at_toc = next((n for n in range(main_, min(main_ + 4, len(keep))) if any(APP_TOC_RE.match(l) for l in keep[n][1])), None)
        toc = []
        if at_toc is not None:
            toc.append(keep[at_toc])
            for pg in keep[at_toc + 1:at_toc + 6]:
                if sum(1 for l in pg[1] if TOC_LEAD_RE.match(l.strip())) < 2:
                    break
                toc.append(pg)
        apos = heads[-1][1]
        ents = appendix_contents(toc) or appendix_heads(sp["toc"])   # else the brief's own contents: its "1a" entries
        for e in ents:
            e["text"] = despace(e["text"], vocab)
            r = find_heading(lines, labels, apos, e)
            if r is None:                       # a title the text garbles: the start of its page
                i = next((i for i in range(apos, len(lines)) if labels[lines[i].pi] == e["page"]), None)
                if i is None:
                    warn("appendix heading not found in the text: %s (p. %s)" % (e["text"][:60], e["page"]))
                    continue
                r = (i, i)
            heads.append((r[0], r[1], e))
            apos = r[1]
    o = {"oi": oi, "kind": "", "author": "", "byline": [], "flat": [], "footnotes": {}, "api": f,
         "start": labels[lines[0].pi] if lines else "1", "title": f["title"], "who": f["who"]}
    blocks, levels, at, prev_pi = [], [], 0, None
    heading_marks = []                          # (index of the first block after a heading, footnote label)
    path = []
    for i, j, e in heads:
        blocks += segment_blocks(lines[at:i], labels, prev_pi)
        if at < i:
            prev_pi = lines[i - 1].pi
        lab = e["label"] or c.titlecase(e["text"])
        path = path[:e["level"] - 1]
        short = e["label"] or " ".join(c.titlecase(e["text"]).split()[:3]).rstrip(",;:")   # "Summary of Argument"
        path += [""] * (e["level"] - 1 - len(path)) + [short]
        blocks.append({"kind": "h", "label": lab, "pieces": [], "level": e["level"], "path": "-".join(p for p in path if p)})
        tail = re.search(r"(?:\s|(?<=[A-Za-z’'”]))(\d{1,2})\s*$", extract.marks_to_digits(lines[j - 1].text)) if j > i else None   # "CURIAE 1", "CURIAE1"
        if tail and any(f[0] == tail.group(1) for f in footnotes) and not norm(e["text"]).endswith(tail.group(1)):
            heading_marks.append((len(blocks), tail.group(1)))
        if lines[i].pi != prev_pi:              # the page turns before the heading: mark it at the end of what precedes
            prev = next((b for b in reversed(blocks[:-1]) if b["kind"] in ("p", "q", "head", "title")), None)
            if prev is not None:
                prev["pieces"].append(c.El("page-number", {"label": labels[lines[i].pi]}))
            else:
                blocks[-1]["page"] = labels[lines[i].pi]
        prev_pi = lines[max(i, j - 1)].pi            # j == i: a heading with no line of its own (the appendix)
        if e["label"]:
            blocks.append({"kind": "title", "pieces": [(c.titlecase(e["text"]), lines[i].pi)]})
        at = j
    blocks += segment_blocks(lines[at:], labels, prev_pi)
    taken = set()
    for k, lab in heading_marks:                # a heading's own footnote: mark it at the start of the text below
        b = next((b for b in blocks[k:] if b["kind"] in ("p", "q")), None)
        if b is not None:
            mark = c.El("footnotemark")
            mark.kids.append(lab)
            at_ = next((n for n, p in enumerate(b["pieces"]) if isinstance(p, tuple)), 0)
            b["pieces"].insert(at_, mark)
            taken.add(lab)
    c.place_marks(blocks, [f for f in footnotes if f[0] not in taken], warn, spaced=True)   # "Overview. 2 Affected"
    fill = []
    if not heads:                               # no table of contents: the layout reader's own headings
        blocks = segment_blocks(lines, labels, None, demote=False)
        guessed = c.assign_levels([b["label"] for b in blocks if b["kind"] == "h"])
        for b, (lv, pth) in zip([b for b in blocks if b["kind"] == "h"], guessed):
            b["level"], b["path"] = lv, pth
    for b in blocks:
        if b["kind"] == "h":
            levels.append((b["level"], b["path"]))
            if b.get("page"):                   # the heading starts a page: keep the page marker
                fill.append({"kind": "p0", "page": b["page"]})
        fill.append(b)
    pending_page = None
    for b in fill:
        if b["kind"] == "p0":
            pending_page = b["page"]
            continue
        if pending_page and b["kind"] not in ("h",):
            b["pieces"].insert(0, c.El("page-number", {"label": pending_page}))
            pending_page = None
    c.fill_opinion(o, [b for b in fill if b["kind"] != "p0"], footnotes)
    o["levels"] = levels
    o["sections"] = len(heads)
    o["side_cover"] = classify_side(sp["cover"])
    o["appendix_pages"] = sp["appendix_pages"]
    o["body_text"] = extract.drop_marks("\n".join(l.text for l in lines) + "\n" + "\n".join(
        c.join_lines(p) for _, _, paras in footnotes for p in paras))
    # what the filing itself cites: not its appendix (the lower courts' opinions, the record), even when --appendix prints it
    main = nqp + sp["main"]
    o["cite_text"] = extract.drop_marks("\n".join(l.text for l in lines if l.pi < main) + "\n" + "\n".join(
        c.join_lines(p) for _, pi, paras in footnotes if pi < main for p in paras))
    return o



# ================================================================ the decision below from the petition's appendix
APP_ENTRY_RE = re.compile(r"^(.*?)\s*\.{3,}\s*(?:App\.\s*)?(\d+)a\s*$")


def appendix_toc(text):
    """The petition's list of its appendix: [(title, first page number)] in order, from the first "APPENDIX"
    heading followed by entries ending in a dotted leader and a page ("Opinion, ... (10th Cir. 2025) .... 1a")."""
    lines = text.replace("\f", "\n").split("\n")
    for i, l in enumerate(lines):
        if not re.fullmatch(r"\s*(?:APPENDIX TABLE OF CONTENTS|(?:TABLE OF )?APPENDI(?:X|CES)(?: CONTENTS)?)\s*", l):
            continue
        out, cur = [], []
        for l2 in lines[i + 1:i + 400]:
            t = l2.strip()
            if not t or re.fullmatch(r"[ivxlc]+|\d+a?", t) or re.fullmatch(r"(?i)appendix table of contents", t):
                continue
            m = APP_ENTRY_RE.match(t)
            if m:
                out.append((" ".join(cur + [m.group(1)]).strip(), int(m.group(2))))
                cur = []
            elif len(cur) > 6:
                break
            else:
                cur.append(t)
        if len(out) >= 2 and out[0][1] == 1:
            return out
    return []


def below_from_appendix(fs, data, con, warn):
    """CourtListener has no copy of the decision below: the petition reproduces it in its appendix (Rule 14.1(i)).
    The appendix entry that names the opinion and the lower court's docket number, to the next entry's page.
    -> (opinion dict for the PDF, its citations Counter, "Pet. App. 1a–48a") or None."""
    pet = next((f for f in fs if f["kind"] == "petition"), None)
    if pet is None:
        return None
    toc = appendix_toc(extract.plain(pet["brief"]))
    num = (data["feed"].get("LowerCourtCaseNumbers") or "").strip("() ").split(",")[0].strip()
    pick = next((k for k, (t, p) in enumerate(toc) if num and num in t and re.search(r"(?i)\bopinion\b", t)), None)
    if pick is None:
        pick = next((k for k, (t, p) in enumerate(toc) if re.search(r"(?i)\bopinion\b", t)), None)
    if pick is None:
        return None
    first = toc[pick][1]
    last = next((p - 1 for t, p in toc[pick + 1:] if p > first), None)
    sp = split_brief(pet["brief"], appendix=True)
    keep = [(lab, ls) for lab, ls in sp["body"]
            if re.fullmatch(r"\d+a", lab) and first <= int(lab[:-1]) <= (last or 10 ** 6)]
    if not keep:
        return None
    labels = [lab for lab, _ in keep]
    lines, footnotes, _ = c.layout_pages("\f".join("\n".join(ls) for lab, ls in keep))
    blocks = segment_blocks(lines, labels, None, demote=False)
    guessed = c.assign_levels([b["label"] for b in blocks if b["kind"] == "h"])
    for b, (lv, pth) in zip([b for b in blocks if b["kind"] == "h"], guessed):
        b["level"], b["path"] = lv, pth
    c.place_marks(blocks, footnotes, warn, spaced=True)
    court = re.sub(r"(?i)^united states ", "", data["feed"].get("LowerCourt") or "the court of appeals")
    where = "Pet. App. %da–%sa" % (first, last if last else labels[-1][:-1])
    o = {"oi": 0, "kind": "", "author": "", "byline": [], "flat": [], "footnotes": {}, "api": {},
         "start": labels[0], "title": "Opinion", "who": court}
    c.fill_opinion(o, blocks, footnotes)
    o["levels"] = [(b["level"], b["path"]) for b in blocks if b["kind"] == "h"]
    o["cite_text"] = "\n".join(l.text for l in lines) + "\n" + "\n".join(
        c.join_lines(p) for _, _, paras in footnotes for p in paras)
    o["ctx"] = c.Ctx("Pet. App.", court, 0)
    o["kindname"] = "Opinion · %s (as reproduced in %s)" % (c.long_date(when(data["feed"].get("LowerCourtDecision"))), where)
    o["byline"], o["byline_md"] = [], ""
    o["byline_tex"] = c.esc("CourtListener has no copy of this decision; the text is the petition appendix's.", "tex")
    o["tree"] = c.tree_of(o, o["levels"])
    cites, _ = authorities(con, o["cite_text"])
    return o, cites, where


# ================================================================ authorities (citations in the filings)
# Reporter citations, found with regular expressions and resolved to CourtListener clusters
# through the local database's citations table. "605 U.S. at 181" counts for the case cited in
# full earlier in the same filing; a parallel citation next to its main one is the same mention.

# The reporter list and the cite pattern live in citefind.py (made from reporters-db; cite_engine picks the engine).
# CITE_RE keeps its groups: 1 volume, 2 reporter, 3 "at" (a pin cite), 4 page.
from tribonian import citefind as _cf
CITE_RE = _cf.CITE_RE


def canon(rep):
    """A reporter spelling -> CourtListener's form ("U. S." -> "U.S.")."""
    return _cf.editions(rep)[0]


def find_cites(text):
    """-> (text, [Cite]) in order: full and pin cites, Id. and supra, by the configured cite engine (citefind.py)."""
    t = " ".join(text.split())
    return t, _cf.find(t)


# between a cite and an Id.: a statute or regulation cited, so the Id. is that law's, not the case's
LAW_BETWEEN_RE = re.compile(r"U\.\s?S\.\s?C|§|C\.\s?F\.\s?R|\bStat\.|Fed\.\s?Reg|Const\.")


def parallel_page(con, vol, rep, page):
    """An early case cited by its volume in one series and its page in the other ("Jones v. Commonwealth, 5 Va. 555":
    5 Va. is 1 Call, and 555 is 1 Call's page; CourtListener has it as 5 Va. 482 and 1 Call 555): the case with a cite
    in that volume and, in another reporter, one at that page. Cases before 1880 only, so a modern reporter's
    parallel cites never stand in."""
    rows = con.execute("SELECT DISTINCT c.id, c.case_name, c.citation_count FROM cites a JOIN cites b ON b.cluster_id = a.cluster_id "
                       "JOIN clusters c ON c.id = a.cluster_id WHERE a.volume=? AND a.reporter=? AND b.page=? AND b.reporter != ? "
                       "AND c.date_filed < '1880'", (vol, rep, page, rep)).fetchall()
    return rows


# ---------------------------------------------------------------- by name, when the citation is not in the data
# CourtListener has the case but no reporter citation for most decisions since 2018 (its citations come largely
# from the Caselaw Access Project scans, which stop there), so "761 F. App'x 732" finds nothing although Schwarz v.
# Meinberg is in the database. The fallback: the case name just before the cite, the court and date in the
# parenthetical after it ("(9th Cir. 2019)", "(E.D. Cal. May 28, 2010)"), looked up by date (casedb DATE_INDEX).
# Each case found this way is a candidate, scored like the others (score_full).

NAME_STOP = {"see", "also", "accord", "compare", "with", "but", "the", "and", "inc", "corp", "company", "united", "states",
             "america", "state", "people", "county", "city", "dept", "department", "unknown", "llc", "ltd", "rel"}
SCOTUS_REPS = {"U.S.", "S. Ct.", "L. Ed.", "L. Ed. 2d"}
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
PAREN_RE = re.compile(r"^[^()]{0,40}?\(([^()]*?)\s*(?:((?:Jan|Feb|Mar|Apr|May|June?|July?|Aug|Sept?|Oct|Nov|Dec)\.?)\s+"
                      r"(\d{1,2}),\s+)?((?:1[789]|20)\d\d)\)")
_COURTS = {}


def _ascii(s):
    import unicodedata
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()


# Cites found by name or docket number this run: (volume, reporter, page) -> cluster id, or ("docket", id). A later
# short form of the same cite ("Martinez, 2019 WL 5432052, at *9"; "Schwarz, 761 F. App'x at 735") reuses it.
FOUND = {}


def found_near(vol, rep, page):
    """A pin page's case found earlier this run: (cluster id, its first page as cited) for the nearest cite in the same
    volume starting at most 300 pages before, or None."""
    near = [(int(p), v) for (vv, r, p), v in FOUND.items() if vv == vol and r == rep and p.isdigit() and page.isdigit()
            and 0 <= int(page) - int(p) < 300]
    return (max(near)[1], str(max(near)[0])) if near else None


def found_again(vol, rep, page, pin=False):
    """A cite resolved earlier by name or docket number: the same one, or (pin) one in the same volume starting at most
    300 pages before."""
    if not pin:
        return FOUND.get((vol, rep, page))
    near = [(int(p), v) for (vv, r, p), v in FOUND.items() if vv == vol and r == rep and p.isdigit() and page.isdigit()
            and 0 <= int(page) - int(p) < 300]
    return max(near)[1] if near else None


def unpage(text):
    """Whitespace collapsed and star-page markers taken out: '(N.D. Cal. [*15] Mar. 23, 2009)' -> '(N.D. Cal. Mar. 23, 2009)'."""
    return " ".join(re.sub(r"\[\*\d+a?\]", " ", text).split())


# A first party's words after its first word: a number ("Robson 200"), and a corporate suffix after a comma (", LLC");
# a second party may end in one too ("Erica P. John Fund, Inc.").
CORP = r"(?:LLC|L\.L\.C\.|Inc\.|Ltd\.|L\.P\.|P\.A\.|Co\.|Corp\.|N\.A\.)"      # a corporate suffix after a comma
PARTY_MORE = r"(?:\s+(?:of|the|and|for|&|de|la|ex|rel\.|[A-Z0-9$][\w.'’&$-]*)|,\s+" + CORP + ")"
LEAD_RE = re.compile(r"\b(?:[A-Za-z]{4,}|[A-Z]{2,})\.\s+|\b(?:See|Cf\.|Compare|Accord|But|E\.g\.,|Applying|Following|Citing|Under)\s+")


def first_party(text):
    """The first party alone: a sentence end or a signal before it is not part of the name ('… a DUI. See United
    States' -> 'United States'; 'Applying United States' -> 'United States'; '… in Carlson. Martinez' -> 'Martinez')."""
    return LEAD_RE.split(text)[-1]


def name_words(before):
    """The words of the case name that ends just before a cite: 'See Schwarz v. Meinberg, ' -> ['schwarz', 'meinberg'];
    a short form 'Iqbal, ' -> ['iqbal']. None when there is no name next to the cite."""
    b = _ascii(" ".join(before.split()))
    last = None
    for m in re.finditer(r"([A-Z][\w.'&-]*%s{0,5})\s+v\.\s+([A-Z$0-9][^,;()]{1,80}?)," % PARTY_MORE, b):
        last = m
    short = re.search(r"([A-Z][\w'-]{2,}),\s*$", b)
    if last and short and re.search(r"[.;]\s+(?:See\s+|see\s+|Cf\.\s+|But\s+|Accord\s+|E\.g\.,\s+)?[A-Z(]", b[last.end():]):
        last = None                                  # "Brown v. Bd., 347 U.S. 483 (1954). Smith, 494 U.S. at 890": Smith's
    if last and len(b) - last.end() <= (360 if history(b) else 80):   # room for a docket number or a parallel cite
        # a sentence ends inside the first party ("… in Carlson. Martinez v. …"): keep what follows it
        text = first_party(last.group(1)) + " " + last.group(2)
    else:
        m = re.search(r"([A-Z][\w'-]{2,}),\s*$", b)     # a short form: "Iqbal, 556 U.S. at 676"
        if not m:
            return None
        text = m.group(1)
    words = [w for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in NAME_STOP]
    return words or None


def has_index(con, name):
    try:
        return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone())
    except sqlite3.Error:
        return False


def has_date_index(con):
    return has_index(con, "clusters_by_date")


# A docket number just before a cite: "No. C 07-02299 JF (PR)", "Case No.: 2:20-cv-00914-JAD-VCF",
# "No. 1:09–cv– 00957–DLB (PC)", "No. 22-16017" -> (year, type or '', number)
# Subsequent history ("…, report and recommendation adopted, 2023 WL 2188692 (C.D. Cal. …)"): the case name and
# docket number are those of the cite before it, further back than usual.
HISTORY_RE = re.compile(r"(?:recommendation adopted|adopted|aff[’']?d|rev[’']?d|vacated|modified)(?: in part)?,?\s*(?:by\s*)?$")


def history(before):
    return bool(HISTORY_RE.search(" ".join(before.split())))


CITE_DOCKET_RE = re.compile(r"\bNo(?:s)?\.?:?\s*(?:[A-Z]{1,3}\s+){0,2}(?:\d:)?(\d{2})\s*[-–]\s*(?:([A-Za-z]{2,3})\s*[-–]\s*)?(\d{3,6})\b")
DOCKET_TYPES = ("cv", "cr", "mj", "mc", "pc", "hc", "ap", "bk")
_DOCKETS = {}


def resolve_docket(con, before, after):
    """A cite by docket number (Westlaw cites of district court orders, which CourtListener has as RECAP dockets but
    not as opinions) -> (docket id, case name) or None. The court comes from the parenthetical after the cite."""
    b = " ".join(before.split())[-(400 if history(before) else 140):]
    ms = list(CITE_DOCKET_RE.finditer(b))
    p = PAREN_RE.match(unpage(after))
    if not ms or not p or not p.group(1).strip() or not has_index(con, "dockets_by_number"):
        return None
    m = ms[-1]
    yy, kind, num = m.group(1), (m.group(2) or "").lower(), m.group(3)
    courts = court_ids(con, p.group(1))
    key = (tuple(sorted(courts)), yy, kind, num)
    if key in _DOCKETS:
        return _DOCKETS[key]
    want = []
    for k in ([kind] if kind else DOCKET_TYPES):
        n5 = num.zfill(5)
        want += ["%s%s-%s-%s" % (o, yy, k, n5) for o in [""] + ["%d:" % i for i in range(10)]]
    want.append("%s-%s" % (yy, num))                         # courts of appeals: "22-16017"
    rows = []
    for ct in courts:
        rows += con.execute("SELECT id, case_name FROM dockets WHERE court_id=? AND docket_number IN (%s)" % ",".join("?" * len(want)),
                            [ct] + want).fetchall()
    words = name_words(b[:m.start()] + ", ") or []
    if len(rows) > 1 and words:                               # several (2:20-mj-00914 and 2:20-cv-00914): the name decides
        named = [r for r in rows if any(w in _ascii(r[1]).lower() for w in words)]
        rows = named or rows
    names = {re.sub(r"[^a-z]", "", _ascii(r[1]).lower()) for r in rows}
    _DOCKETS[key] = rows[0] if rows and len(names) == 1 else None
    return _DOCKETS[key]


# A case cited by docket number alone, its parenthetical right after: "Miller v. Civil Rts. Dep't, No. 25-233 (petition
# for cert. filed Aug. 26, 2025)", "Pennsylvania v. President, No. 25-2575 (3d Cir. appeal filed … 2025)", "Klein v.
# Oregon Bureau of Lab. & Indus., No. A159899 (Or. Ct. App. argued Jan. 30, 2024)". A reporter or Westlaw cite after
# the number is resolve_docket's (through the reporter cite), not this.
# number shapes: "25-2575", "1:22-cv-00057", "A159899", and trial courts' "8617-FEL-84" (D.C. Superior Court), "2012-CF1-1234";
# "etc." after it: several dockets tried together ("Crim. No. 8617-FEL-84 etc. (Aug. 6, 2012)")
ONLY_DOCKET_RE = re.compile(r"\bNo\.\s?((?:\d:)?\d{2}[-–][\w-]*\d|[A-Z]\d{4,8}|\d{3,6}(?:[-–][A-Z0-9]{1,6}){1,3})"
                            r"(?=(?:,?\s+etc\.)?,?\s*\()")
COURT_LEAD_RE = re.compile(r"^\s*\(((?:[A-Z0-9][\w.'&]*\.?\s?){1,6}?)(?=\s+[a-z]|\s*\d{4}\)|\s*\)|\s*(?:Jan|Feb|Mar|Apr|May|June?|July?|Aug|Sept?|Oct|Nov|Dec)\b)")
# (the court alone is enough: "Capen v. Campbell, No. 24-1061 (1st Cir.)")


def docket_only(con, number, after, scotus_dir):
    """-> (ok, why, tint) for a case cited by docket number alone. ok: a fetched Supreme Court docket, or a docket
    in the local database. tint "orange" for a state court's docket (CourtListener has no state dockets)."""
    paren = unpage(after)
    head = paren[:paren.find(")") + 1] if ")" in paren else paren
    if re.search(r"(?i)\bcert\.|certiorari|\bU\.\s?S\.|\bS\.\s?Ct\.|Supreme Court of the United States", head) \
            and re.fullmatch(r"\d{2}[-–]\d{1,5}|\d{2}A\d{1,5}", number):
        no = re.sub(r"[-–]0*", "-", number)
        if (scotus_dir / ("%s.json" % no)).exists():
            return True, "", ""
        return False, "a Supreme Court docket not fetched (tribonian scotus fetch %s)" % no, ""
    paren = re.sub(r"^,?\s+etc\.", "", paren)
    m = COURT_LEAD_RE.match(paren)
    label = (m.group(1) if m else "").strip()
    if not label or re.match(r"(?:Jan|Feb|Mar|Apr|May|June?|July?|Aug|Sept?|Oct|Nov|Dec)\b", label):
        # "(Aug. 6, 2012)": no court in the cite itself, so nothing to look it up in
        return False, "a docket number with no court named in its parenthetical: not looked up", "orange"
    federal = re.search(r"\bCir\.|\bD\.\s?[A-Z]|Fed\.\s?Cl|Bankr|B\.A\.P|J\.P\.M\.L|Ct\.\s?Int", label) and \
        not re.search(r"Super|D\.\s?C\.\s?(?:Ct\.\s?)?App", label)      # D.C.'s own courts are local, not federal
    if not federal:
        return False, "a state court's docket: CourtListener has no state dockets", "orange"
    d = resolve_docket(con, "No. %s" % number, "(%s %s)" % (label, (re.findall(r"(?:1[789]|20)\d\d", head) or ["2000"])[-1]))
    if d:
        return True, "", ""
    return False, "no %s docket No. %s in the local database (newer than the bulk data, or not in RECAP)" % (label, number), ""


def court_key(label):
    """A court abbreviation reduced for matching: spaces and periods out, state names to their Bluebook form
    (CourtListener writes 'M.D. Penn.' and 'D. Maryland' where a cite has 'M.D. Pa.' and 'D. Md.')."""
    from tribonian import statecites
    t = label or ""
    for name, abbr in sorted(statecites.STATES.values(), key=lambda v: -len(v[0])):
        t = re.sub(r"\b%s\b" % re.escape(name), abbr, t)
    t = re.sub(r"\bPenn\b\.?", "Pa.", t)
    return re.sub(r"[\s.]", "", t).lower()


def court_ids(con, label):
    """'9th Cir.' -> {'ca9'}, 'M.D. Pa.' -> {'pamd'} through the courts table's citation strings."""
    if not _COURTS:
        for cid, cs in con.execute("SELECT id, citation_string FROM courts"):
            for k in {re.sub(r"[\s.]", "", cs or "").lower(), court_key(cs)}:
                _COURTS.setdefault(k, set()).add(cid)
    k = court_key(label)
    return _COURTS.get(k) or _COURTS.get(re.sub(r"^(2|3)d(?=cir)", lambda m: m.group(1) + ("nd" if m.group(1) == "2" else "rd"), k), set())


# ---------------------------------------------------------------- what the text says about a cite
# The name written before it (each party's words, matched loosely: initialisms, abbreviations, scanning errors).
NAMED_CITE_RE = re.compile(r"(?:([A-Z][\w.'’&-]*" + PARTY_MORE + r"{0,7})\s+v\.\s+((?:(?!\sv\.\s)[^,;()]){1,80}(?:,\s+" + CORP + r")?)"
                           r"|\b(?:In re|Ex parte|In the Matter of|Matter of)\s+([^,;()]{1,80})),\s*"
                           r"(?:\d{1,4}\s+[^,;()]{1,25}?\s+\d{1,7}(?:,\s*\d{1,6}(?:[-–]\d+)?)?,\s*)?$")
_STARTS = {}


def written_name(before):
    """The case name written right before a cite ("Employment Div. v. Smith, " or with one parallel cite between),
    as the words of each party: [[first party's], [second party's]] ("In re X": one); None when the cite has no name of
    its own (a string cite, a parallel cite)."""
    m = NAMED_CITE_RE.search(_ascii(" ".join(before.split()))[-260:])
    if not m:
        return None
    sides = [m.group(3)] if m.group(3) else [first_party(m.group(1)), m.group(2)]
    words = [[w for w in re.findall(r"[a-z]{3,}", t.lower()) if w not in NAME_STOP] for t in sides]
    words = [ws for ws in words if ws]
    return words or None


GOV_RE = re.compile(r"(?:the\s+)?(?:united\s+states(?:\s+of\s+america)?|u\.\s?s\.|state|people|commonwealth)", re.I)
GOV_WORDS = ["united", "state", "people", "commonwealth"]


def written_gov(before):
    """Is the first party written right before a cite the government ("State v. Chandler, ", "United States v. Morgan,
    ")? Its words are left out of the name (NAME_STOP), but it is still a party: it says which side the other is on."""
    m = NAMED_CITE_RE.search(_ascii(" ".join(before.split()))[-260:])
    return bool(m and m.group(1) and GOV_RE.fullmatch(first_party(m.group(1)).strip()))


ACRO_SKIP = {"of", "the", "and", "for", "on", "in", "to"}
_ACROS = {}


def _acronyms(names):
    """Every initialism of a run of 2-6 words in names ('internal revenue service' -> 'irs'; 'department of justice'
    -> 'doj' and 'dj'), so a name written as 'IRS', 'NLRB' or 'EPA' matches the case's spelled-out name."""
    if names not in _ACROS:
        toks, out = re.findall(r"[a-z]+", names), set()
        for i in range(len(toks)):
            full = skip = whole = ""
            for t in toks[i:i + 8]:
                full += t[0]
                if t not in ACRO_SKIP:
                    skip += t[0]
                    whole += t if len(t) <= 3 else t[0]     # a short word kept whole: "national tps alliance" -> "ntpsa"
                for a in (full, skip, whole):
                    if 2 <= len(a) <= 6:
                        out.add(a)
        _ACROS[names] = out
    return _ACROS[names]


def party_has(word, names):
    """Is a word of a written party name in the case's names: spelled out, as an initialism ('irs'), or, for a word of
    five letters or more, near enough to be a scanning error ('bichman' for Eichman, 'zawillo' for Zavilla)? The
    caption may be the abbreviated one: 'national' fits CourtListener's "Nat'l", 'association' its "Ass'n"."""
    short = ()
    if "'" in names or "’" in names or "." in names:   # the caption's own abbreviations: "nat'l", "ass'n", "corp."
        short = [a + b for a, b in re.findall(r"\b([a-z]+)['’]([a-z]+)\b", names)] + re.findall(r"\b([a-z]{3,5})\.", names)
        names = names.replace("'", "").replace("’", "")
    if word in names or (2 <= len(word) <= 6 and word in _acronyms(names)):
        return True
    if 2 <= len(word) <= 5 and any(_abbrev(word, t) for t in re.findall(r"[a-z]{4,}", names)):
        return True
    if len(word) >= 5 and any(_abbrev(t, word) for t in short):
        return True
    if 3 <= len(word) <= 6:                      # a caption cut short ("Serrano v. U.S. Customs and Border" for CBP):
        toks = [t for t in re.findall(r"[a-z]+", names) if t not in ACRO_SKIP]   # its last words' initials, one short
        if any(word[:-1] == "".join(t[0] for t in toks[-k:]) for k in range(2, min(len(word), len(toks) + 1))):
            return True
    return len(word) >= 5 and any(abs(len(t) - len(word)) <= 2 and SequenceMatcher(None, word, t).ratio() >= 0.7
                                  for t in re.findall(r"[a-z]{4,}", names))


def _abbrev(w, t):
    """A Bluebook-style abbreviation of t: its letters in order, the first one first ('trs' trustees, 'bd' board,
    'cnty' county, 'assn' association, 'servs' services)."""
    if t[0] != w[0] or len(t) < len(w) + 2:
        return False
    it = iter(t)
    return all(c in it for c in w)


def _edits(a, b):
    """Levenshtein distance."""
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (ca != cb))
    return row[-1]


# ---------------------------------------------------------------- by points (citescore): every candidate, its evidence
# A cite's candidates come in two stages. First the cheap ones: the cases at the citation itself (or at the same page in
# a parallel series, or found for the same cite earlier in this build). When none of those settles it, the costly ones
# too: by name, court and year; at a citation one keystroke away; by docket number; the decision below. Then every
# candidate gets the lines that apply to it (name, year, court, pin page, a placeholder name, its cite elsewhere), and
# citescore.decide picks.
_CINFO = {}


def _info(con, cid):
    """cluster id -> (name, names (lowercase, every caption), citation count, year filed, court id)."""
    if cid not in _CINFO:
        try:
            r = con.execute("SELECT c.case_name, c.case_name_short, c.case_name_full, c.citation_count, c.date_filed, d.court_id "
                            "FROM clusters c LEFT JOIN dockets d ON d.id = c.docket_id WHERE c.id=?", (cid,)).fetchone()
        except sqlite3.Error:
            r = None
        _CINFO[cid] = ((r[0] or r[2] or "", _ascii(" ".join(x or "" for x in r[:3])).lower(), r[3] or 0,
                        (r[4] or "")[:4], r[5] or "") if r else ("", "", 0, "", ""))
    return _CINFO[cid]


def _oriented(con, cid, words):
    """Do the two written parties fit the two sides of one of the case's captions, in either order?"""
    r = con.execute("SELECT case_name, case_name_full FROM clusters WHERE id=?", (cid,)).fetchone() or ()
    for cap in r:
        parts = re.split(r"\s+v\.?\s+", _ascii(cap or "").lower(), maxsplit=1)
        if len(parts) != 2:
            continue
        fits = lambda side, part: any(party_has(w, part) for w in side)
        if (fits(words[0], parts[0]) and fits(words[1], parts[1])) or (fits(words[0], parts[1]) and fits(words[1], parts[0])):
            return True
    return not any(len(re.split(r"\s+v\.?\s+", _ascii(cap or ""), maxsplit=1)) == 2 for cap in r)   # no sides to check


_VOLDATES = {}


def _volume_dates(con, vol, rep):
    """The dates a reporter volume's cases were filed, as (earliest, latest) of the middle 90%, widened by 60 days;
    None for a volume with fewer than 10 cases, or a Westlaw or LEXIS "volume" (a year)."""
    k = (vol, rep)
    if k not in _VOLDATES:
        _VOLDATES[k] = None
        if "WL" not in rep and "LEXIS" not in rep:
            days = sorted(d for (d,) in con.execute("SELECT c.date_filed FROM cites t JOIN clusters c ON c.id = t.cluster_id "
                                                    "WHERE t.volume=? AND t.reporter=?", k) if d)
            if len(days) >= 10:
                lo, hi = days[len(days) // 20], days[-1 - len(days) // 20]
                widen = lambda d, n: date.fromordinal(date.fromisoformat(d[:10]).toordinal() + n).isoformat()
                _VOLDATES[k] = (widen(lo, -60), widen(hi, 60))
    return _VOLDATES[k]


def _cand(con, cands, cid):
    from tribonian import citescore
    if cid not in cands:
        name, _, cites, _, _ = _info(con, cid)
        cands[cid] = citescore.Cand(cid, name, cites)
    return cands[cid]


def _written(before, after, rep, con):
    """What the text says about the cite: (name words by party, year, court ids or None, pin page)."""
    m = PAREN_RE.match(unpage(after))
    year = m.group(4) if m else ""
    courts = None
    if m and m.group(1).strip():
        courts = court_ids(con, m.group(1)) or False     # False: a court written that we cannot name
    elif rep in SCOTUS_REPS:
        courts = {"scotus"}
    pin = re.match(r",\s*(\d{1,5})(?:[-–]\d+)?(?!\d)(?!\s+[A-Z])", after)
    words, every = written_name(before), False
    tail = re.split(r"\sv\.\s", " ".join(before.split()))[-1]
    if words is None and not re.search(r"(?:\b[a-z]{2,}|\))[.;]\s+[A-Z(]|;\s", tail):   # a name further back, with a docket number or blank
        words, every = ([name_words(before)] if name_words(before) else None), True   # reporter cites between, in the
                                                                                      # same sentence: every word must fit
    return words, year, courts, pin.group(1) if pin else "", every, written_gov(before)


def _evidence(con, c, vol, rep, page, written):
    """The lines every candidate gets, from what the text says about the cite."""
    words, year, courts, pin, every, gov = written
    if not isinstance(c.target, int):
        return
    name, names, _, filed, court = _info(con, c.target)
    if words and names:
        fit = [party_has(w, names) for w in words[0]] if every else [any(party_has(w, names) for w in side) for side in words]
        if all(fit) and not every and len(words) == 2 and not _oriented(con, c.target, words):
            c.add("name_one")                    # both found, but not one on each side ("Jackson v. Jackson")
        elif all(fit) and not every and len(words) == 1 and gov and not _oriented(con, c.target, [GOV_WORDS, words[0]]):
            c.add("name_one")                    # "State v. Chandler": Chandler v. Spear has no government party
        elif all(fit):
            c.add("name_both" if len(words) > 1 and not every else "name_all")
        elif any(fit):
            c.add("name_one")
        else:
            c.add("name_none", name)
    if year and filed.isdigit():
        d = abs(int(year) - int(filed))
        if d == 0:
            c.add("year", year)
        else:
            c.add("year_near" if d == 1 else "year_off", year, filed)
    if courts and court:
        c.add("court") if court in courts else c.add("court_off", court)
    elif court and (court == "scotus") != (rep in SCOTUS_REPS) and "WL" not in rep and "LEXIS" not in rep:
        c.add("reporter_off", rep)               # a Supreme Court case in N.E.3d, a court of appeals' in U.S.
    if not name.strip() or re.match(r"Nos?\.\s", name):
        c.add("placeholder")
    if not (c.has("exact") or c.has("linked") or c.has("parallel")):
        span = _volume_dates(con, vol, rep)
        day = (con.execute("SELECT date_filed FROM clusters WHERE id=?", (c.target,)).fetchone() or ("",))[0] or ""
        if span and day and not (span[0] <= day <= span[1]):
            c.add("volume_off", day, vol, rep, span[0], span[1])
    own = _own(con, c.target, rep)
    if own and (vol, page) not in own and not c.has("exact") and not c.has("no_at") \
            and "WL" not in rep and "LEXIS" not in rep:     # (a Westlaw or LEXIS number is no page: a case has several)
        near = [(v, p) for v, p in own if _edits("%s %s" % (vol, page), "%s %s" % (v, p)) <= 1]
        same = [(v, p) for v, p in own if p == page]
        inside = [p for v, p in own if v == vol and p.isdigit() and page.isdigit() and int(p) < int(page)
                  and not pin_outside(con, c.target, vol, rep, page, start=p)]
        if same and filed.isdigit() and int(filed) < 1880:   # "7 Va. 44" is CourtListener's "3 Va. 44" (3 Call)
            c.add("parallel", "%s %s %s" % (same[0][0], rep, page))
        elif inside:                             # "554 U.S. 634": a page of Heller (554 U.S. 570), written without "at"
            c.add("no_at", "%s %s %s" % (vol, rep, inside[0]))
            c.fix = "%s %s at %s" % (vol, rep, page)
        elif near:
            c.add("keystroke", "%s %s %s" % (near[0][0], rep, near[0][1]))
        elif not c.has("parallel"):
            c.add("elsewhere", "; ".join("%s %s %s" % (v, rep, p) for v, p in own))
    if pin and own and not c.has("parallel") and not c.has("no_at"):        # a parallel series' pages are not this reporter's
        at = [p for v, p in own if v == vol and p.isdigit()]
        if at:
            _pin_line(con, c, vol, rep, pin, page if (vol, page) in own else None)


def _by_name(con, cands, rep, written):
    """Cases whose names fit every written word, filed in the year written, in the court written (a Supreme Court
    reporter: the Supreme Court)."""
    words, year, courts = written[:3]
    flat = [w for side in (words or []) for w in side]
    if not flat or not year or courts is False or not has_date_index(con):
        return                                   # (a court we cannot name: no case found by name is accepted)
    key = (tuple(flat), year, tuple(sorted(courts or ())))
    if key not in _BYNAME:
        rows = {}
        for w in sorted(set(flat), key=lambda w: (-len(w), w))[:2]:   # the two longest words: one may be abbreviated
            for r in con.execute("SELECT c.id, c.case_name, c.citation_count, d.court_id FROM clusters c LEFT JOIN dockets d "
                                 "ON d.id = c.docket_id WHERE c.date_filed BETWEEN ? AND ? AND c.case_name LIKE ?",
                                 (year + "-01-01", year + "-12-31", "%" + w + "%")):   # ("Servs." is in no "Services")
                if (not courts or r[3] in courts) and all(party_has(x, _ascii(r[1]).lower()) for x in flat):
                    rows[r[0]] = r
        _BYNAME[key] = list(rows.values())
    rows = _BYNAME[key]
    for r in rows[:12]:
        _cand(con, cands, r[0]).add("by_name")
    # one case's decision among its own orders (Little Sisters, 2020; June Medical v. Russo and Russo v. June Medical):
    # the most cited, when it dwarfs the rest
    g = sorted(rows, key=lambda r: -(r[2] or 0))
    if len(g) > 1 and g[0][0] in cands:
        words = lambda r: [w for w in re.findall(r"[a-z]{3,}", _ascii(r[1]).lower()) if w not in NAME_STOP]
        kin = [r for r in g[1:] if all(party_has(w, _ascii(g[0][1]).lower()) for w in words(r))]   # its own orders
        if kin and (g[0][2] or 0) >= 20 and (g[0][2] or 0) >= 10 * max(kin[0][2] or 0, 1):
            cands[g[0][0]].add("most_cited", g[0][2] or 0, kin[0][2] or 0)


def _keystroke(con, cands, vol, rep, page, written):
    """Cases at a citation one keystroke away whose names fit each party's longest written word."""
    words = written[0]
    if not words or not (vol.isdigit() and page.isdigit()):
        return
    def variants(x):
        out = {x[:i] + d + x[i + 1:] for i in range(len(x)) for d in "0123456789"}
        out |= {x[:i] + x[i + 1:] for i in range(len(x))}
        out |= {x[:i] + d + x[i:] for i in range(len(x) + 1) for d in "0123456789"}
        return {v for v in out if v and v[0] != "0" and v != x}
    for v, p in [(v, page) for v in variants(vol)] + [(vol, p) for p in variants(page)]:
        for (cid,) in con.execute("SELECT cluster_id FROM cites WHERE volume=? AND reporter=? AND page=?", (v, rep, p)):
            if all(party_has(max(side, key=len), _info(con, cid)[1]) for side in words):
                _cand(con, cands, cid).add("keystroke", "%s %s %s" % (v, rep, p))


def _own(con, cid, rep=None):
    """A cluster's cites, as (volume, reporter, page), every reporter or one (cached)."""
    if cid not in _OWN:
        _OWN[cid] = con.execute("SELECT volume, reporter, page FROM cites WHERE cluster_id=?", (cid,)).fetchall()
    return [(v, p) for v, r, p in _OWN[cid] if r == rep] if rep else _OWN[cid]


_OWN = {}
_BYNAME = {}


def _same_case(con):
    """Two candidates that are one case (CourtListener keeps two digitizations of many, or an opinion and its revised
    copy): not in different courts, and the same name; or one's name words all in the other's names, and the same
    filing date or a reporter cite in common. A placeholder-named copy filed the same day is one too."""
    def same(a, b):
        if not (isinstance(a.target, int) and isinstance(b.target, int)):
            return False
        ia, ib = _info(con, a.target), _info(con, b.target)
        if ia[4] and ib[4] and ia[4] != ib[4]:
            return False
        filed = lambda t: (con.execute("SELECT date_filed FROM clusters WHERE id=?", (t,)).fetchone() or ("",))[0]
        day = filed(a.target) == filed(b.target)
        if a.has("placeholder") or b.has("placeholder"):
            return day
        key = lambda n: re.sub(r"[^a-z]", "", _ascii(n).lower())
        if key(ia[0]) == key(ib[0]):
            return True                          # the same name in the same court: the opinion and a revised copy
        wa, wb = ([w for w in re.findall(r"[a-z]{3,}", _ascii(i[0]).lower()) if w not in NAME_STOP] for i in (ia, ib))
        short, other = (wa, ib[1]) if len(wa) <= len(wb) else (wb, ia[1])
        if not (short and all(party_has(w, other) for w in short)):    # "Yskamp v. DEA", "Yskamp v. Drug Enf't Admin."
            return False
        common = {x for x in _own(con, a.target) if "WL" not in x[1] and "LEXIS" not in x[1]} & set(_own(con, b.target))
        return day or bool(common)
    return same


def _typo(rep):
    def fix(c):
        if c.has("exact") or c.has("parallel") or c.has("earlier") or not c.has("keystroke"):
            return ""
        return c.line("keystroke").split(": ", 1)[-1]
    return fix


# ---------------------------------------------------------------- online: citations the local data lacks
# The bulk data has gaps (Riley v. California, 573 U.S. 373, is not in it) and ends at the quarterly dump. A PDF's
# cites with no case at their citation locally are looked up on CourtListener's citation-lookup API, all of them in
# one request per build (up to 250), before the PDF is marked (prefetch_online). Results are kept in
# cases/api/citations/: a citation found, for good; one not found, for 30 days. Offline mode, no token, or no API
# requests left today, or the hour's used up (it would mean sleeping): nothing is asked, and what is cached still counts.
ONLINE_TTL = 30 * 86400
_ONLINE = {}                     # (volume, reporter, page) -> [cluster dict], [] when looked up and not found


def _online_path(key):
    from tribonian import case2md
    return case2md.CASES / "api" / "citations" / ("%s.json" % re.sub(r"[^A-Za-z0-9]+", "_", " ".join(key)).strip("_"))


def _online_cached(key):
    """The cached lookup for a citation (a list, maybe empty), or None when there is none or it has expired."""
    if key in _ONLINE:
        return _ONLINE[key]
    p = _online_path(key)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not d.get("clusters") and time.time() - d.get("stamp", 0) > ONLINE_TTL:
        return None
    _ONLINE[key] = d.get("clusters") or []
    return _ONLINE[key]


def prefetch_online(con, text):
    """Look up on CourtListener, in one request, every full cite in text that has no case at its citation locally
    and is not cached. -> how many were asked."""
    from tribonian import case2md, citefind, keystore, tconfig
    want, seen = [], set()
    for c in citefind.find(text):
        key = (c.vol, c.rep, c.page)
        if c.kind != "full" or key in seen or "WL" in c.rep or "LEXIS" in c.rep:
            continue
        seen.add(key)
        if any(con.execute("SELECT 1 FROM cites WHERE volume=? AND reporter=? AND page=?", (c.vol, r, c.page)).fetchone()
               for r in c.reps) or _online_cached(key) is not None:
            continue
        want.append(key)
    tok = keystore.lookup()[0] if tconfig.online() else ""
    if not want or not tok or case2md.budget_left() < 1:
        return 0
    want = want[:250]                            # the endpoint looks up at most 250 citations a request
    text, starts = "", []
    for key in want:
        starts.append(len(text))
        text += " ".join(key) + "; "
    hits = case2md.call(case2md.API + "/citation-lookup/", tok, {"text": text}, soft=(400, 403, 404), max_wait=90)
    if hits is case2md.SKIPPED:                           # the hour's (or day's) requests are used: build without it, cache nothing,
        return 0                                 # so a later build asks again; a batch build must not sleep for an hour
    hits = hits or []
    found = {}
    for h in hits:
        at = h.get("start_index")
        i = max((n for n, s in enumerate(starts) if at is not None and s <= at), default=None)
        if i is not None and h.get("status") in (200, 300):
            found.setdefault(i, []).extend(
                {k: cl.get(k) for k in ("id", "case_name", "case_name_short", "case_name_full", "date_filed",
                                        "citation_count", "citations", "absolute_url")} for cl in h.get("clusters") or [])
    for i, key in enumerate(want):
        _ONLINE[key] = found.get(i, [])
        p = _online_path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"stamp": time.time(), "clusters": _ONLINE[key]}, ensure_ascii=False), encoding="utf-8")
    return len(want)


def _online_cands(con, cands, vol, rep, page):
    """The cases CourtListener has online at this citation (prefetch_online), as candidates. Their names, dates and
    cites come from the lookup, since the local data does not have them."""
    for cl in _online_cached((vol, rep, page)) or []:
        cid = cl.get("id")
        if not isinstance(cid, int):
            continue
        if not _info(con, cid)[0]:
            names = " ".join(cl.get(k) or "" for k in ("case_name", "case_name_short", "case_name_full"))
            _CINFO[cid] = (cl.get("case_name") or cl.get("case_name_full") or "", _ascii(names).lower(),
                           cl.get("citation_count") or 0, (cl.get("date_filed") or "")[:4], "")
            _OWN[cid] = [(str(x.get("volume")), x.get("reporter"), str(x.get("page"))) for x in cl.get("citations") or []]
        _cand(con, cands, cid).add("online", "%s %s %s" % (vol, rep, page))


def score_full(con, vol, reps, page, before, after, found=None, in_doc=None):
    """A full case cite ("494 U.S. 872") -> citescore.Verdict. reps: the reporter as written and its spellings.
    in_doc: (cluster id, first page) of the case this document cited in full in this volume, for a page written
    without "at" ("554 U.S. 634" after Heller, 554 U.S. 570)."""
    from tribonian import citescore
    rep = next((r for r in reps if con.execute("SELECT 1 FROM cites WHERE volume=? AND reporter=? AND page=?", (vol, r, page)).fetchone()), reps[0])
    written = _written(before, after, rep, con)
    cands = {}
    for (cid,) in con.execute("SELECT DISTINCT cluster_id FROM cites WHERE volume=? AND reporter=? AND page=?", (vol, rep, page)):
        _cand(con, cands, cid).add("exact", "%s %s %s" % (vol, rep, page))
    if not cands:
        for r in parallel_page(con, vol, rep, page):
            other = con.execute("SELECT volume, reporter, page FROM cites WHERE cluster_id=? AND page=? AND reporter != ?",
                                (r[0], page, rep)).fetchone()
            _cand(con, cands, r[0]).add("parallel", " ".join(other) if other else page)
    if not cands:                                # not in the local data: CourtListener online (prefetch_online)
        _online_cands(con, cands, vol, rep, page)
    if not cands and in_doc and isinstance(in_doc[0], int) and str(in_doc[1]).isdigit() and page.isdigit() \
            and int(in_doc[1]) < int(page) and in_doc[0] != found:      # inside the case cited in full: a missing "at"
        c = _cand(con, cands, in_doc[0]).add("in_doc").add("no_at", "%s %s %s" % (vol, rep, in_doc[1]))
        c.fix = "%s %s at %s" % (vol, rep, page)
        _pin_line(con, c, vol, rep, page, in_doc[1])
    if isinstance(found, int):
        _cand(con, cands, found).add("earlier")
    elif found:                                  # a RECAP docket found for it earlier: ("docket", id)
        from tribonian import citescore
        cands[found] = citescore.Cand(found, "RECAP docket %s" % found[1]).add("earlier")
    for c in list(cands.values()):
        _evidence(con, c, vol, rep, page, written)
    merged = citescore.merge(list(cands.values()), _same_case(con))
    v = citescore.decide(merged, _typo(rep))
    if (v.status == "ok" and not v.winner.has("name_one")) or (v.target and v.status == "red" and v.winner.has("exact")):
        return v                                 # (one party fitting: is a case named by both elsewhere?)
    seen = set(cands)
    _by_name(con, cands, rep, written)
    _keystroke(con, cands, vol, rep, page, written)
    _docket(con, cands, before, after)
    taken = [cands[k] for k in seen if isinstance(k, int) and cands[k].has("exact")]
    for cid, c in cands.items():
        if cid not in seen and isinstance(cid, int):
            if taken and not _own(con, cid, rep):    # the citation is another case's, and this one has none here
                c.add("no_cite", rep)
            if not c.has("keystroke") and con.execute("SELECT 1 FROM cites WHERE cluster_id=? AND page=? AND reporter NOT LIKE '%WL%' "
                                                     "AND reporter NOT LIKE '%LEXIS%' AND reporter != ?", (cid, page, rep)).fetchone():
                c.add("parallel", "page %s" % page)
            _evidence(con, c, vol, rep, page, written)
    for t in taken:                              # a case named by both parties has its own cite in this reporter
        other = [c for k, c in cands.items() if k not in seen and c.has("name_both") and c.has("elsewhere")]
        if other and not t.has("name_both"):
            t.add("named_elsewhere", other[0].name, other[0].line("elsewhere").rsplit(" is ", 1)[-1])
    merged = citescore.merge(list(cands.values()), _same_case(con))
    return citescore.decide(merged, _typo(rep))


def _docket(con, cands, before, after):
    """A docket number written with the cite (Westlaw cites of district court orders): the candidate on that docket gets
    the line; when none is, the RECAP docket itself is a candidate. Else the decision below, when the text says so."""
    d = resolve_docket(con, before, after)
    if d:
        dw = [w for w in re.findall(r"[a-z]{3,}", _ascii(d[1] or "").lower()) if w not in NAME_STOP]
        on = [c for c in cands.values() if isinstance(c.target, int) and
              ((con.execute("SELECT docket_id FROM clusters WHERE id=?", (c.target,)).fetchone() or (None,))[0] == d[0]
               or (dw and all(party_has(w, _info(con, c.target)[1]) for w in dw)))]   # the docket's own decision
        for c in on:
            c.add("docket")
        if not on:
            from tribonian import citescore
            cands[("docket", d[0])] = citescore.Cand(("docket", d[0]), d[1]).add("docket")
        return
    below = below_for(before) if not cands else None
    if below:
        from tribonian import citescore
        cands[below] = citescore.Cand(below, "the decision below").add("below")


def score_link(con, cid, vol, rep, page, before, after):
    """A cite CourtListener linked to cluster cid -> citescore.Verdict. CourtListener links by the citation alone, so
    the name written is checked; when it fits neither party, the other cases at that page and the case the name
    finds compete with it."""
    from tribonian import citescore
    written = _written(before, after, rep, con)
    cands = {}
    c = _cand(con, cands, cid).add("linked")
    _evidence(con, c, vol, rep, page, written)
    if not c.has("name_none"):
        return citescore.decide([c])
    for (other,) in con.execute("SELECT DISTINCT cluster_id FROM cites WHERE volume=? AND reporter=? AND page=?", (vol, rep, page)):
        if other != cid:
            _evidence(con, _cand(con, cands, other).add("exact", "%s %s %s" % (vol, rep, page)), vol, rep, page, written)
    seen = set(cands)
    _by_name(con, cands, rep, written)
    _keystroke(con, cands, vol, rep, page, written)
    for k, x in cands.items():
        if k not in seen:
            _evidence(con, x, vol, rep, page, written)
    return citescore.decide(citescore.merge(list(cands.values()), _same_case(con)), _typo(rep))


def score_pin(con, vol, rep, page, before, found=None, in_doc=None):
    """A pin cite ("494 U.S. at 890") -> citescore.Verdict, or None when nothing names the case (left unmarked).
    Candidates: the case of that name in this volume; the one found for it earlier; the one cited in full in this
    document in this volume, when it starts at or before the pin."""
    from tribonian import citescore
    cands = {}
    named = resolve_pin(con, vol, rep, page, before)
    if named:
        _cand(con, cands, named).add("named_vol")
    starts = {}
    if found and isinstance(found[0], int):
        _cand(con, cands, found[0]).add("earlier")
        starts[found[0]] = found[1]
    start = None
    if not cands and in_doc and str(in_doc[1]).isdigit() and page.isdigit() and int(page) >= int(in_doc[1]) and isinstance(in_doc[0], int):
        _cand(con, cands, in_doc[0]).add("in_doc")
        start = in_doc[1]
    if not cands:
        return None
    for c in cands.values():
        _pin_line(con, c, vol, rep, page, start if c.has("in_doc") else starts.get(c.target))
    return citescore.decide(citescore.merge(list(cands.values()), _same_case(con)))


def _starts(con, vol, rep):
    """Every case's first page in one volume of a reporter, with its name, sorted (cached). A cite that its case also
    has at the same page of another volume is left out: one of the two is wrong (Commonwealth v. Lopez at both 160 and
    161 A.3d 171), and it is no evidence that a case ends there."""
    k = (vol, rep)
    if k not in _STARTS:
        _STARTS[k] = sorted({(int(p), name or "") for p, name in con.execute(
            "SELECT t.page, c.case_name FROM cites t JOIN clusters c ON c.id = t.cluster_id WHERE t.volume=? AND t.reporter=? "
            "AND NOT EXISTS (SELECT 1 FROM cites u WHERE u.cluster_id = t.cluster_id AND u.reporter = t.reporter "
            "AND u.page = t.page AND u.volume != t.volume)", k) if (p or "").isdigit()})
    return _STARTS[k]


def other_copy(con, cid, vol, rep, start):
    """Another copy of the case, by its name, at another first page of the same volume -> that page, else None.
    CourtListener has some volumes in two page numberings (20 N.C.: State v. Manuel at 144, and again at 20 among
    cases at 144, 146, 150 ...), and some cases twice (The Slavers (Sarah) at 69 U.S. 366 and 369): either way the
    other cases' first pages do not say where this one ends."""
    name = _info(con, cid)[0]
    key = lambda n: re.sub(r"[^a-z]", "", _ascii(n).lower())
    return next((p for p, n in _starts(con, vol, rep) if p != int(start) and n and key(n) == key(name)), None) if name else None


def _pin_line(con, c, vol, rep, pin, start):
    """A candidate's pin page line: inside it (+), outside it (-), or not checkable past its first page (a volume
    numbered two ways)."""
    why = pin_outside(con, c.target, vol, rep, pin, start=start)
    if why:
        c.add("pin_out", why[len("likely miscite: "):] if why.startswith("likely miscite: ") else why)
        return
    first = start or next((p for v, p in _own(con, c.target, rep) if v == vol), None)
    other = other_copy(con, c.target, vol, rep, first) if first and str(first).isdigit() else None
    c.add("pin_unchecked", vol, rep, other, pin) if other else c.add("pin_in", pin)


def pin_outside(con, cid, vol, rep, pin, start=None):
    """'' when the pin page can be inside the case (from its first page to the next case's), else the reason.
    start: the case's first page when the cite gave it; else read from the citation table."""
    if not str(pin).isdigit() or not isinstance(cid, int):
        return ""
    pin = int(pin)
    if start is None:
        rows = [int(p) for (p,) in con.execute("SELECT page FROM cites WHERE cluster_id=? AND volume=? AND reporter=?",
                                               (cid, vol, rep)) if (p or "").isdigit()]
        if not rows:
            return ""
        start = max([p for p in rows if p <= pin] or rows)
    elif not con.execute("SELECT 1 FROM cites WHERE cluster_id=? AND volume=? AND reporter=? AND page=?",
                         (cid, vol, rep, str(start))).fetchone():
        return ""                                # found by a parallel series' page (parallel_page): no pages to check here
    start = int(start)
    if pin < start:
        return "likely miscite: page %d is before the case, which starts at %s %s %d" % (pin, vol, rep, start)
    if other_copy(con, cid, vol, rep, start):    # numbered two ways: the next case's first page is no end for this one
        return ""
    later = [p for p, name in _starts(con, vol, rep) if p > start]   # a pin on the page where the next case starts is
    if later and pin > later[0]:                                     # still this case's (cases share a page)
        return "likely miscite: page %d is past the case (%s %s %d; the next case starts at %d)" % (pin, vol, rep, start, later[0])
    return ""


def resolve_pin(con, vol, rep, page, before):
    """'Iqbal, 556 U.S. at 676' -> the case in that volume named Iqbal that starts at or before page 676."""
    words = name_words(before)
    if not words:
        return None
    best = None
    for cid, start, name in con.execute("SELECT t.cluster_id, t.page, c.case_name FROM cites t JOIN clusters c ON c.id = t.cluster_id "
                                        "WHERE t.volume=? AND t.reporter=?", (vol, rep)):
        if start.isdigit() and 0 <= int(page) - int(start) < 300 and all(w in _ascii(name).lower() for w in words):
            if best is None or int(start) > best[1]:
                best = (cid, int(start))
    return best[0] if best else None


def authorities(con, text):
    """-> (Counter cluster id -> mentions, Counter unresolved 'vol rep page' -> mentions). Every way a case is cited
    counts: in full, a pin cite ("605 U.S. at 181"), "Id." (the case cited just before, unless a statute came between)
    and "Name, supra" (the one earlier full cite of that name)."""
    t, found = find_cites(text)
    got, miss, by_vr, last = Counter(), Counter(), {}, (None, -999)
    ants = _cf.Antecedents()
    for c in found:
        pos, vol, rep, page = c.start, c.vol, c.rep, c.page
        if c.kind == "id":
            if last[0] and not LAW_BETWEEN_RE.search(t[last[1]:pos]):
                got[last[0]] += 1
                last = (last[0], pos)
            continue
        if c.kind == "supra":
            cid = ants.supra(c.name)
            if cid:
                got[cid] += 1
            last = (cid, pos)
            continue
        if c.kind == "pin":
            cid = by_vr.get((vol, rep))
            if cid:
                got[cid] += 1
            last = (cid, pos)
            continue
        cid = None
        if con is not None:                            # by points (score_full), as the PDF's tints are
            end = CITE_RE.match(t, pos)
            v = score_full(con, vol, list(c.reps), page, t[max(0, pos - 160):pos], t[end.end():end.end() + 160] if end else "")
            cid = v.target if v.status in ("ok", "pink") and isinstance(v.target, int) and not v.winner.has("online") \
                else None                      # (a case only online has no local record for the table)
        if cid is None:
            miss["%s %s %s" % (vol, rep, page)] += 1
            last = (None, pos)
            continue
        by_vr[(vol, rep)] = cid
        ants.cite(cid, before=t[max(0, pos - 160):pos])
        if cid == last[0] and pos - last[1] < 90:       # "605 U.S. 168, 145 S. Ct. 1497": one mention
            last = (cid, pos)
            continue
        got[cid] += 1
        last = (cid, pos)
    return got, miss


def canonical(con, cids):
    """Duplicate clusters (same decision date, same name once squashed) -> the most-cited one."""
    if con is None:
        return {}
    groups = {}
    for k in cids:
        r = con.execute("SELECT date_filed, case_name, case_name_short, citation_count FROM clusters WHERE id=?", (k,)).fetchone()
        if not r:
            continue
        generic = {"united", "states", "city", "the", "and", "inc", "corp", "company", "state", "people", "county", "dept", "department"}
        words = [w for w in re.findall(r"[a-z]{3,}", (r[1] or r[2] or "").lower()) if w not in generic]
        key = (r[0], " ".join(words[:2]) or str(k))
        groups.setdefault(key, []).append((r[3] or 0, k))
    out = {}
    for g in groups.values():
        best = max(g)[1]
        for _, k in g:
            out[k] = best
    return out


def case_names(con, cids):
    """cluster id -> {name, cite, court, year}."""
    out = {}
    for cid in cids:
        r = con.execute("SELECT c.case_name_short, c.case_name, c.date_filed, d.court_id FROM clusters c "
                        "LEFT JOIN dockets d ON d.id = c.docket_id WHERE c.id=?", (cid,)).fetchone() if con else None
        if not r:
            out[cid] = {"name": "cluster %s" % cid, "cite": "", "court": "", "year": ""}
            continue
        cs = con.execute("SELECT volume, reporter, page FROM cites WHERE cluster_id=? ORDER BY type, reporter", (cid,)).fetchall()
        main = next((x for x in cs if x[1] == "U.S."), cs[0] if cs else None)
        out[cid] = {"name": r[1] or r[0] or "case", "short": r[0] or r[1] or "case", "cite": "%s %s %s" % main if main else "",
                    "court": c.court_cite(r[3], con), "year": (r[2] or "")[:4]}
    return out


def area_for(db, ref):
    """cocite.py's area for a case (newest complete slice, its sub-cluster's lineage), or None."""
    try:
        import time
        from tribonian import cocite
        rows = [r for r in (cocite.summary(ref, db, 8) or []) if r["home"]]
        if not rows:
            return None
        year = time.localtime().tm_year
        now = ([r for r in rows if r["slice"] + cocite.WIDTH - 1 < year] or rows)[-1]
        sub = now["sub"]["code"] if now["sub"] else None
        name, lin, _ = (cocite.unit_name(db, now["slice"], sub, "sub") if sub and sub % 1000
                        else cocite.unit_name(db, now["slice"], now["home"]))
        ar = cocite.area_of(db, lin)
        return (ar, cocite.area_name(db, ar)) if ar else None
    except (sqlite3.Error, SystemExit, KeyError, TypeError):   # view not built, or the case is in no slice
        return None


# ================================================================ build

ABBR = {("petition", "cert"): "Pet.", ("opposition", "cert"): "Br. in Opp.", ("reply", "cert"): "Cert. Reply",
        ("brief", "petitioner"): "Pet'rs Br.", ("brief", "respondent"): "Resp. Br.", ("reply", "merits"): "Reply Br.",
        ("reply", "after argument"): "Reply Br.", ("application", "application"): "Appl.",
        ("app-response", "application"): "Opp. to Appl.", ("app-reply", "application"): "Appl. Reply"}
TITLES = {"petition": "Petition for a Writ of Certiorari", "opposition": "Brief in Opposition",
          "reply": "Reply Brief", "brief": "Brief on the Merits", "supplemental": "Supplemental Brief",
          "amicus": "Brief Amicus Curiae", "application": "Application", "app-response": "Response to the Application",
          "app-reply": "Reply in Support of the Application"}
STAGES = [("below", "Decision Below"), ("cert", "Certiorari Stage"), ("merits", "Merits Stage"),
          ("after argument", "After Argument"), ("application", "Application")]
CIRCUITS = {"first": "ca1", "second": "ca2", "third": "ca3", "fourth": "ca4", "fifth": "ca5", "sixth": "ca6",
            "seventh": "ca7", "eighth": "ca8", "ninth": "ca9", "tenth": "ca10", "eleventh": "ca11",
            "district of columbia": "cadc", "federal": "cafc"}


def party(title):
    """'Department of the Air Force, et al., Petitioners' -> 'Department of the Air Force'."""
    t = re.split(r",\s*(?:et al\.?|fka|aka|petitioners?|respondents?)\b", title or "", flags=re.I)[0]
    return t.strip(" ,") or "?"


ORG_WORDS = re.compile(r"(?i)\b(department|state|states|county|city|board|school|district|inc|corp|llc|university|"
                       r"commission|church|parish|association|united|america|council|office|agency|bureau)\b")


def short_party(title):
    """For a footer: the first part of a party's caption, a person by surname.
    'St. Mary Catholic Parish, Littleton, Colorado' -> 'St. Mary Catholic Parish'; 'Lisa Roy, in Her ...' -> 'Roy'."""
    first = party(title).split(",")[0].strip()
    words = first.split()
    if 2 <= len(words) <= 3 and not ORG_WORDS.search(first) and all(w[:1].isupper() for w in words):
        return words[-1]
    return first


def short_filer(filer):
    t = re.sub(r"^(?:the)\s+", "", filer or "", flags=re.I)
    t = re.split(r",?\s+et al\b|,", t)[0]
    words = t.split()
    while len(words) > 4:
        words = words[:4]
    while words and words[-1].lower() in c.SMALL:
        words.pop()
    return " ".join(words) or "amicus"


def filings(data, con):
    """The briefs (not motions, letters or the joint appendix), read and with their authorities."""
    out, feed = [], data["feed"]
    pet, resp = party(feed.get("PetitionerTitle")), party(feed.get("RespondentTitle"))
    for e in data["entries"]:
        if e["kind"] in ("other", "joint-appendix"):
            continue
        link = next((l for l in e["links"] if l.get("txt") and not SKIP_LINK.search(l["desc"])), None)
        if not link:
            continue
        f = dict(e, link=link, brief=brief_text(link))
        if e["kind"] == "amicus":
            name = short_filer(e["filer"])
            f["abbr"], f["who"] = "%s Amicus Br." % name, name
        else:
            f["abbr"] = ABBR.get((e["kind"], e["stage"])) or ABBR.get((e["kind"], e["side"])) or e["kind"].title()
            f["who"] = pet if e["side"] == "petitioner" else resp if e["side"] == "respondent" else e["filer"] or "?"
        f["title"] = TITLES.get(e["kind"], e["kind"].title())
        out.append(f)
    return out


# The district courts under each circuit, to find the case an appeal came from by name (the bulk dockets table has no
# originating-court field)
CIRCUIT_DISTRICTS = {
    "ca1": "med mad nhd prd rid", "ca2": "ctd nyed nynd nysd nywd vtd", "ca3": "ded njd paed pamd pawd vid",
    "ca4": "mdd nced ncmd ncwd scd vaed vawd wvnd wvsd", "ca5": "laed lamd lawd msnd mssd txed txnd txsd txwd",
    "ca6": "kyed kywd mied miwd ohnd ohsd tned tnmd tnwd", "ca7": "ilcd ilnd ilsd innd insd wied wiwd",
    "ca8": "ared arwd iand iasd mnd moed mowd ned ndd sdd", "ca9": "akd azd cacd caed cand casd gud hid idd mtd nvd nmid ord waed wawd",
    "ca10": "cod ksd nmd oked oknd okwd utd wyd", "ca11": "almd alnd alsd flmd flnd flsd gamd gand gasd", "cadc": "dcd"}

# The case's own courts below, for cites the filings give with no name ("The Tenth Circuit's opinion is reported at
# 154 F.4th 752"): {"circuit": (docket id, name), "district": (docket id, name)}. Set by build().
BELOW = {}
BELOW_RE = re.compile(r"(?:reported at|reprinted at|published at|available at)\s*$")


def below_dockets(data, con):
    """The court of appeals docket (by the feed's number) and the district court docket it came from (the one docket
    in that circuit's district courts, filed before the appeal, whose name has every word of the appeal's)."""
    if con is None or not has_index(con, "dockets_by_number"):
        return {}
    feed = data["feed"]
    num = (feed.get("LowerCourtCaseNumbers") or "").strip("() ").split(",")[0].strip()
    m = re.search(r"for the (.+?) Circuit", feed.get("LowerCourt") or "", re.I)
    court = CIRCUITS.get(m.group(1).lower()) if m else None
    if not num or not court:
        return {}
    row = con.execute("SELECT id, case_name, date_filed FROM dockets WHERE court_id=? AND docket_number=?", (court, num)).fetchone()
    if not row:
        return {}
    out = {"circuit": (row[0], row[1])}
    words = [w for w in re.findall(r"[a-z]{3,}", _ascii(row[1] or "").lower()) if w not in NAME_STOP]
    if words and court in CIRCUIT_DISTRICTS:
        ds = CIRCUIT_DISTRICTS[court].split()
        rows = con.execute("SELECT id, case_name FROM dockets WHERE court_id IN (%s) AND case_name LIKE ? AND (date_filed IS NULL OR date_filed <= ?)"
                           % ",".join("?" * len(ds)), ds + ["%" + max(words, key=len) + "%", row[2] or "9999"]).fetchall()
        rows = [r for r in rows if all(w in _ascii(r[1] or "").lower() for w in words)]
        if len(rows) == 1:
            out["district"] = rows[0]
    return out


def below_for(before):
    """An unresolved cite right after "reported at", with the court named just before it -> ("docket", id) or None."""
    b = " ".join(before.split())
    if not BELOW or not BELOW_RE.search(b):
        return None
    near = b[-160:].lower()
    i_d, i_c = near.rfind("district court"), max(near.rfind("circuit"), near.rfind("court of appeals"))
    which = "district" if i_d > i_c else "circuit" if i_c >= 0 else None
    return ("docket", BELOW[which][0]) if which in BELOW else None


def below_cluster(data, con):
    """The decision under review: cached in the case file, else the local database by docket number and date."""
    if data.get("below_cluster"):
        return data["below_cluster"]
    feed = data["feed"]
    num = (feed.get("LowerCourtCaseNumbers") or "").strip("() ").split(",")[0].strip()
    m = re.search(r"for the (.+?) Circuit", feed.get("LowerCourt") or "", re.I)
    court = CIRCUITS.get(m.group(1).lower()) if m else None
    day = when(feed.get("LowerCourtDecision"))
    if not num or con is None:
        return None
    q = "SELECT c.id, c.date_filed FROM dockets d JOIN clusters c ON c.docket_id = d.id WHERE d.docket_number=?"
    rows = con.execute(q + (" AND d.court_id=?" if court else ""), (num, court) if court else (num,)).fetchall()
    rows = [r for r in rows if r[1] == day] or rows
    if not rows:
        return None
    data["below_cluster"] = rows[0][0]
    case_file(data["number"]).write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    return rows[0][0]


def below_api(data):
    """The decision below through the CourtListener API, when the local database doesn't have it (decided after
    the last bulk dump): the court of appeals' docket by number, then its cluster filed on the decision date.
    -> cluster id or None. Federal circuits only (the feed names them); a state court's needs its court id."""
    feed = data["feed"]
    num = (feed.get("LowerCourtCaseNumbers") or "").strip("() ").split(",")[0].strip()
    m = re.search(r"for the (.+?) Circuit", feed.get("LowerCourt") or "", re.I)
    court = CIRCUITS.get(m.group(1).lower()) if m else None
    if not (num and court):
        return None
    tok = c.token()
    day = when(feed.get("LowerCourtDecision"))
    # 1. the opinion search: court and docket number, one request, the cluster id in each hit
    res = c.call("%s/search/?%s" % (c.API, urllib.parse.urlencode({"type": "o", "court": court, "docket_number": num})),
                 tok, soft=True)
    hits = [h for h in (res or {}).get("results") or [] if h.get("cluster_id")]
    exact = [h for h in hits if (h.get("dateFiled") or "")[:10] == day]
    if exact or hits:
        return (exact or hits)[0]["cluster_id"]
    # 2. the docket, then its clusters (a docket the search index doesn't have yet)
    res = c.call("%s/dockets/?%s" % (c.API, urllib.parse.urlencode({"docket_number": num, "court": court})), tok, soft=True)
    best = None
    for d in (res or {}).get("results") or []:
        for url in d.get("clusters") or []:
            cl = c.call(url, tok, soft=True)
            if not cl:
                continue
            if cl.get("date_filed") == day:
                return cl["id"]
            best = best or cl["id"]
    return best


def ensure_below(data, con, warnings):
    """The decision below, found and kept: its cluster (local database, else the API), and its case file and
    note (local database, else the API, as `tribonian map get --cluster`), so the PDF prints its text and the
    docket note links it. Never fails the build: what could not be done is a note. -> cluster id or None."""
    from tribonian import casemap
    try:
        cid = below_cluster(data, con)
        if not cid and not data.get("below_cluster"):
            cid = below_api(data)
            if cid:
                data["below_cluster"] = cid
                case_file(data["number"]).write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
                print("decision below: cluster %s (found through the CourtListener API)" % cid)
        if not cid:
            return None
        index = c.load_index()
        ent = index.get(str(cid)) or {}
        if ent.get("full") and (c.CASES / ent["full"]).exists():
            return cid
        mcon, _ = casemap.open_db()
        bd = casemap.db_case(mcon, cid, True) if mcon is not None else None
        if bd is not None:
            casemap.save_case(bd, index, True)
            c.save_index(index)
        else:
            casemap.get_api(cid, index)
            index = c.load_index()
        c.write_note(cid, index)
        e = index.get(str(cid)) or {}
        print("decision below: %s -> md-cases/%s.md (its PDF: tribonian build)" % (e.get("short") or e.get("name") or cid, e.get("slug", "?")))
        return cid
    except SystemExit as e:                       # no token, no such case, an HTTP error: report, go on
        warnings.append("decision below: could not get it: %s" % e.code)
    except Exception as e:                        # network gone, timeout
        warnings.append("decision below: could not get it: %s: %s" % (type(e).__name__, e))
    return data.get("below_cluster")


def below_case(cid, con, index):
    """{cluster, docket, opinions} for the decision below: a fetched file if there is one, else the database."""
    ent = index.get(str(cid)) or {}
    if ent.get("full") and (c.CASES / ent["full"]).exists():
        return json.loads((c.CASES / ent["full"]).read_text(encoding="utf-8"))
    from tribonian import casemap
    return casemap.db_case(con, cid, True) if con is not None else None


def jaccard(a, b):
    return len(a & b) / len(a | b) if a | b else 0.0


def group_sets(fs, setof, below=None):
    """The summary table's rows: each party filing, then the amici as one group per stage and side,
    then the decision below. -> ([(label, set, briefs)], matrix of shared ÷ either)"""
    groups = [(f["abbr"], setof(f), 1) for f in fs if f["kind"] != "amicus"]
    for stage, label in STAGES[1:]:
        for side in ("petitioner", "respondent", "neither"):
            am = [setof(f) for f in fs if f["kind"] == "amicus" and f["stage"] == stage and (f["side"] or "neither") == side]
            if am:
                groups.append(("%s amici, %s" % (label.replace(" Stage", "").replace("Certiorari", "Cert."),
                                                 {"petitioner": "pet.", "respondent": "resp.", "neither": "neither"}[side]),
                               set().union(*am), len(am)))
    if below:
        groups.append(("Below", set(below), 1))
    return groups, [[jaccard(a, b) for _, b, _ in groups] for _, a, _ in groups]


def side_split(fs, cntof, tie=lambda k: 0):
    """Each side's counts, its parties' filings and its amici apart. cntof(f) -> Counter for one filing.
    P/R (and nP/nR, filings) are the side totals; Pp/Pa/Rp/Ra the party and amici parts (nPp... filings).
    Bands: both = cited by both *parties*; pet / resp = by that side's party and not the other party
    (whatever the other side's amici do); amici = by no party at all.
    Neutral amici ("neither") count on no side, as before."""
    d = {k: Counter() for k in ("P", "R", "nP", "nR", "Pp", "Pa", "Rp", "Ra", "nPp", "nPa", "nRp", "nRa")}
    for f in fs:
        s = {"petitioner": "P", "respondent": "R"}.get(f["side"])
        if not s:
            continue
        cnt, part = cntof(f), "a" if f["kind"] == "amicus" else "p"
        d[s].update(cnt); d["n" + s].update(set(cnt))
        d[s + part].update(cnt); d["n" + s + part].update(set(cnt))
    P, R, Pp, Rp = d["P"], d["R"], d["Pp"], d["Rp"]
    d["contested"] = sorted(set(Pp) & set(Rp), key=lambda k: (-min(Pp[k], Rp[k]), -(P[k] + R[k]), tie(k)))
    d["only_p"] = sorted(set(Pp) - set(Rp), key=lambda k: (-Pp[k], -P[k], tie(k)))
    d["only_r"] = sorted(set(Rp) - set(Pp), key=lambda k: (-Rp[k], -R[k], tie(k)))
    d["amici_only"] = sorted((set(P) | set(R)) - set(Pp) - set(Rp), key=lambda k: (-(P[k] + R[k]), tie(k)))
    d["sides_both"] = len(set(P) & set(R))             # the old measure: both sides, amici included
    return d


def split_cells(d, k, dash="--"):
    """The four count cells (pet. party, pet. amici, resp. party, resp. amici) and the filings cell."""
    cells = [str(d[x][k] or dash) for x in ("Pp", "Pa", "Rp", "Ra")]
    return cells, "%d+%d/%d+%d" % (d["nPp"][k], d["nPa"][k], d["nRp"][k], d["nRa"][k])


def coupling(fs, below_cites, con):
    """The citation sets and what they share. fs: filings with ['cites'] (Counter), ['side'], ['kind']."""
    d = side_split(fs, lambda f: f["cites"])
    below = set(below_cites)

    def jac(a, b):
        return len(a & b) / len(a | b) if a | b else 0.0
    sets = [(f["abbr"], set(f["cites"])) for f in fs] + ([("Below", below)] if below else [])
    matrix = [[jac(a, b) for _, b in sets] for _, a in sets]
    engage = [(f["abbr"], len(set(f["cites"]) & below), len(f["cites"])) for f in fs]
    groups, gmatrix = group_sets(fs, lambda f: set(f["cites"]), below)
    return dict(d, groups=groups, gmatrix=gmatrix, below=below, sets=[s for s, _ in sets], matrix=matrix, engage=engage)


PROV_RE = re.compile(r"PROVISIONS?\s+INVOLVED\s*\n")
PROV_END_RE = re.compile(r"\n\s*(?:STATEMENT|INTRODUCTION|SUMMARY|ARGUMENT|REASONS|JURISDICTION|OPINIONS?\s+BELOW)\b[A-Z ,]*\n")


def provisions_involved(text):
    """The text of a brief's "Constitutional, Statutory, and Regulatory Provisions Involved" section, or ''."""
    m = PROV_RE.search(text)
    if not m:
        return ""
    rest = text[m.end():]
    e = PROV_END_RE.search(rest)
    return rest[:e.start() if e else 3000]


def law_analysis(fs, qp):
    """The statutes and constitutional provisions the filings cite, compared the way the cases are.
    Keys at section level (lawcites.section_of); mentions by name ("the First Amendment") kept apart:
    nearly every filing names the clause in issue, so they would make every pair look alike."""
    sec = lambda f: {lawcites.section_of(k) for k in f["laws"]["cites"]}

    def per_section(cnt):
        out = Counter()
        for k, n in cnt.items():
            out[lawcites.section_of(k)] += n
        return out
    d = side_split(fs, lambda f: per_section(f["laws"]["cites"]), lawcites.sort_key)
    P, R = d["P"], d["R"]
    nameP, nameR = Counter(), Counter()
    for f in fs:
        names = per_section(f["laws"]["named"])
        if f["side"] == "petitioner":
            nameP.update(names)
        elif f["side"] == "respondent":
            nameR.update(names)
    # the law in question: what the Clerk's questions and the parties' provisions-involved sections name
    src = " ".join(qp or [])
    etseq = set()
    for f in fs:
        if f["kind"] != "amicus":
            src += "\n" + provisions_involved(f["o"]["cite_text"])
    q = lawcites.find(src)
    named_q = set(q["cites"]) | set(q["named"])
    every = set(P) | set(R) | {lawcites.section_of(k) for f in fs for k in f["laws"]["cites"]}
    liq = sorted({k for k in every if any(lawcites.covers(n, k, q["etseq"]) for n in named_q)} |
                 {lawcites.section_of(n) for n in named_q}, key=lawcites.sort_key)
    groups, gmatrix = group_sets(fs, sec)
    return dict(d, nameP=nameP, nameR=nameR, liq=liq, groups=groups, gmatrix=gmatrix)


REPRO_RE = re.compile(r"(Pet\.?\s*)?App\.?\s*(\d+a)\s*[-–—]\s*(\d+a)")


def law_sources(fs):
    """Each party filing's provisions-involved section, and where a filing says it reproduces a
    provision ("reproduced in relevant part at App.187a-208a"). -> ([(abbr, text)], {section key: [where]})"""
    secs, repro = [], {}
    for f in fs:
        if f["kind"] == "amicus":
            continue
        t = provisions_involved(f["o"]["cite_text"])
        if not t.strip():
            continue
        raw = provisions_involved(extract.plain(f["brief"]))   # pdftotext's own lines keep the indents that start paragraphs
        secs.append((f["abbr"], raw if raw.strip() else t))
        flat, at = lawcites.flatten(t), 0
        for m in REPRO_RE.finditer(flat):
            # "Colo. Rev. Stat. §§ 26.5-4-201 et seq. is reproduced ... at App.187a-208a": the last cite before the
            # page range, with "reproduced" between them, is what the range holds
            got = lawcites.find(flat[at:m.start()])
            between = lambda sp: flat[at + sp[1]:m.start()]
            last = [sp for sp in got["spans"] if re.search(r"(?i)repro-?\s?duc|set out|appears", between(sp))
                    and not any(o[0] > sp[1] for o in got["spans"])]
            where = "Pet. App. %s–%s" % (m.group(2), m.group(3)) if m.group(1) or f["kind"] == "petition" else \
                "%s App. %s–%s" % (f["abbr"].rstrip("."), m.group(2), m.group(3))
            for _, _, k in last:
                repro.setdefault(k, (set(), []))
                repro[k][1].append(where)
                if k in got["etseq"]:
                    repro[k][0].add(k)
            at = m.end()
    return secs, repro


def repro_for(repro, key):
    """Where the filings reproduce a provision: its own entry, or a part it falls in ("§§ 26.5-4-201 et seq.")."""
    out = []
    for k, (etseq, where) in repro.items():
        if lawcites.covers(k, key, etseq):
            out += where
    return list(dict.fromkeys(out))


def law_anchor(key):
    from tribonian import lawappendix
    return lawappendix.anchor(key)


def law_paras(text):
    """A pdftotext section -> paragraphs: a new one where a line starts indented."""
    out, cur = [], []
    for line in text.split("\n"):
        if not line.strip() or re.fullmatch(r"\s*(?:\d+a?|[ivxlc]+)\s*", line) or "\f" in line:
            continue                                 # a page number, a page break
        if cur and re.match(r"\s{3,}\S", line):
            out.append(c.join_lines(cur))
            cur = []
        cur.append(line.strip())
    if cur:
        out.append(c.join_lines(cur))
    return out


def law_missing(lc, fetch, warnings, fetch_state=False):
    """Every cited provision whose text is not local. fetch: get the federal ones first (C.F.R. titles, the
    Constitution); fetch_state: the state ones (lawappendix.fetch_missing: never fails the build; what could not
    be fetched is reported). -> [(key, hint)] still missing, printed at the end."""
    from tribonian import lawappendix
    return lawappendix.fetch_missing([k for k, _ in law_rows(lc)], federal=fetch, state=fetch_state, warnings=warnings)


def repro_links(where, fs, appendix):
    """'Pet. App. 187a–208a' -> a link to page 187a of the petition's appendix, when --appendix printed it."""
    E = lambda t: c.esc(t, "tex")
    m = re.match(r"(.+?) App\. (\d+a)–(\d+a)$", where)
    if not (appendix and m):
        return E(where)
    f = next((f for f in fs if f["abbr"].rstrip(".") == m.group(1).rstrip(".") and f.get("o", {}).get("oi") is not None
              and f["o"].get("appendix_pages")), None)
    if f is None:
        return E(where)
    return "\\hyperlink{app-%s-%s}{%s}" % (f["o"]["oi"], m.group(2), E(where))


def cases_cited_tex(con, below_ops, fs, args):
    """--cases: The Cases Cited (casesummary.py) for the decision below and the filings in the PDF."""
    from tribonian import casesummary
    cids = casesummary.cited(con, below_ops)
    for f in fs:
        if f["kind"] == "amicus" and not args.amici:
            continue
        cids += list(f.get("cites") or ())
    return casesummary.section_tex(con, list(dict.fromkeys(cids)), "filings")


# ---------------------------------------------------------------- --coupling: decided cases that draw on the same law
# The case builds' "Coupled with" (cocite.coupling: shared cited cases, rare ones weighted up), run on each side's
# authorities (the parties' filings, amici left out) and on the decision below, printed as an appendix part.
COUPLING_SIDES = (("petitioner", "Petitioners' authorities"), ("respondent", "Respondent's authorities"))


def coupling_parts(con, fs, cid):
    """-> [(title, coupling result)] for each side and the decision below; a part that fails is a note, not an error."""
    from tribonian import cocite
    out = []
    for side, title in COUPLING_SIDES:
        refs = set()
        for f in fs:
            if f["kind"] != "amicus" and f["side"] == side:
                refs.update(k for k in (f.get("cites") or {}) if isinstance(k, int))
        if not refs:
            continue
        try:
            res = cocite.coupling(0, con, cocite.COUPLING_MAX_DF, cocite.COUPLING_TOP, refs=refs)
        except (ImportError, sqlite3.Error, SystemExit, OSError) as e:
            print("  (coupling skipped for %s: %s)" % (title, e), file=sys.stderr)
            continue
        res["stamp"], res["computed"] = c.bulk_stamp(con), datetime.now().strftime("%Y-%m-%d %H:%M")
        out.append((title, res))
    if cid:
        res = c.coupling_data(int(cid), compute=True)
        if res:
            out.append(("The decision below", res))
    return [(t, r) for t, r in out if r.get("results")]


def coupling_appendix_tex(parts):
    if not parts:
        return ""
    E = lambda t: c.esc(t or "", "tex")
    out = ["\\clearpage\\recordcover{none}\\recordstart{Coupled cases}\\noindent\\tocback\\tocadd{tocstage}{Coupled cases}"
           "\\pdfbookmark[0]{Coupled cases}{coupledcases}{\\Large\\bfseries Coupled cases\\par}\\vspace{4pt}",
           "{\\scriptsize\\itshape Not part of the record. Decided cases that cite the most of the same cases as each side's "
           "filings (the parties', amici left out) and as the decision below, rare shared citations counting more: each "
           "shared cited case, cited by df decisions, adds log(N/df). The number is the count of shared cited cases; cited "
           "cases cited by more than %s decisions are left out. Bulk data %s.\\par}\\vspace{6pt}"
           % (format(parts[0][1]["max_df"], ","), E(parts[0][1].get("stamp") or "?"))]
    for title, res in parts:
        out.append("\\noindent{\\bfseries %s} {\\footnotesize(%d cited cases, %d used)}\\par\\vspace{2pt}\n"
                   "{\\small\\begin{list}{}{\\leftmargin=2.2em\\labelwidth=1.8em\\labelsep=0.4em\\itemsep=1pt\\parsep=0pt\\topsep=2pt}\n"
                   "%s\\end{list}}\\vspace{8pt}\n" % (E(title), res["refs"], res["used"], c.coupling_items_tex(res)))
    return "\n".join(out) + "\n"


def coupling_appendix_md(parts, names, index):
    if not parts:
        return []
    L = ["## Coupled cases", "",
         "*Decided cases that cite the most of the same cases as each side's filings (the parties', amici left out) and as "
         "the decision below, rare shared citations counting more; the number is the count of shared cited cases.*", ""]
    for title, res in parts:
        L += ["### %s" % title, ""]
        for x in res["results"][:c.COUPLING_SHOW]:
            e = index.get(str(x["cluster"]))
            label = c.esc(x["name"], "md")
            L.append("- **%d** %s (%s) — score %.1f; shared: %s" % (
                x["shared"], "[[%s\\|%s]]" % (e["slug"], label) if e else label,
                ", ".join(t for t in (x["cite"], x["court"], x["year"]) if t),
                x["score"], c.esc("; ".join(r["name"] for r in x["refs"][:5]), "md") + (" …" if len(x["refs"]) > 5 else "")))
        L.append("")
    return L


def law_appendix_tex(lc, fs, appendix=False):
    """The last part of the PDF: every provision the filings cite, the law in question first (as the parties set it
    out, then its text), then the rest by side; each with its text where it is stored locally. Every cite of a
    provision anywhere in this PDF links to its entry here."""
    from tribonian import lawappendix
    rows = law_rows(lc)
    if not rows:
        return ""
    E = lambda t: c.esc(t, "tex")
    secs, repro = law_sources(fs)
    out = ["\\clearpage\\recordcover{none}\\recordstart{The Law Cited}\\noindent\\tocback\\tocadd{tocstage}{The Law Cited}\\pdfbookmark[0]{The Law Cited}{lawq}"
           "{\\Large\\bfseries The Law Cited\\par}\\vspace{4pt}",
           "{\\scriptsize\\itshape Not part of the record. Every statute, constitutional provision and regulation the filings cite: "
           "the law in question first (what the questions presented and the parties' provisions-involved sections name, as each "
           "party sets it out), then the rest by who cites it. Each with its text where it is stored locally (current text, "
           "not as of the decision below). A cite of one of these provisions anywhere in this PDF links to its entry here.\\par}\\vspace{6pt}"]
    for n, (abbr, t) in enumerate(secs):
        out.append("\\headroom{6}\\pdfbookmark[1]{%s: provisions involved}{lawq-src%d}\\noindent{\\large\\bfseries %s: provisions involved\\par}\\vspace{2pt}" % (E(abbr), n, E(abbr)))
        out += ["{\\small %s\\par}\\vspace{2pt}" % E(p) for p in law_paras(t)]
        out.append("\\vspace{6pt}")

    def note(k):
        return ("Cited by the petitioners %d times (%d filings) and their amici %d (%d); by the respondent %d (%d) "
                "and its amici %d (%d).%s" % (
                    lc["Pp"][k], lc["nPp"][k], lc["Pa"][k], lc["nPa"][k], lc["Rp"][k], lc["nRp"][k], lc["Ra"][k], lc["nRa"][k],
                    " Reproduced in: %s." % "; ".join(repro_links(w, fs, appendix) for w in repro_for(repro, k)) if repro_for(repro, k) else ""))
    editions = {}
    for f in fs:
        editions.update(f["laws"].get("editions") or {})
    by_group = {}
    for k, g in rows:
        by_group.setdefault(g, []).append(k)
    for g in ("liq", "both", "pet", "resp", "amici"):
        if by_group.get(g):
            out.append("\\headroom{8}\\vspace{8pt}\\pdfbookmark[1]{%s}{lawband-%s}\\noindent{\\Large\\bfseries %s\\par}\\vspace{2pt}" % (
                E(LAW_GROUP[g]), g, E(LAW_GROUP[g])))
            out += lawappendix.entries_tex(by_group[g], note, editions, level=2)
    return "\n".join(out) + "\n"


def law_appendix_md(lc, fs, statutes):
    if not lc["liq"]:
        return []
    E = lambda t: c.esc(t, "md")
    secs, repro = law_sources(fs)
    L = ["## The law in question", "",
         "*The provisions the questions presented and the parties' provisions-involved sections name. The PDF ends with "
         "their text where it is stored locally.*", ""]
    for k in lc["liq"]:
        note = lawcites.note_name(k)
        lab = E(lawcites.label(k))
        L.append("- %s — cited %d× by the petitioners (%d× their amici), %d× by the respondent (%d× its amici)%s" % (
            "[[%s|%s]]" % (note, lab) if note in statutes else lab, lc["Pp"][k], lc["Pa"][k], lc["Rp"][k], lc["Ra"][k],
            "; reproduced in %s" % E("; ".join(repro_for(repro, k))) if repro_for(repro, k) else ""))
    for abbr, t in secs:
        L += ["", "### %s: provisions involved" % E(abbr), ""] + ["> " + E(p) + "\n>" for p in law_paras(t)]
    return L + [""]


def law_rows(lc):
    """Every provision once: the law in question first, then both sides, each side alone. -> [(key, group)]"""
    seen, out = set(), []
    for g, keys in (("liq", lc["liq"]), ("both", lc["contested"]), ("pet", lc["only_p"]), ("resp", lc["only_r"]),
                    ("amici", lc["amici_only"])):
        for k in keys:
            if k not in seen:
                seen.add(k)
                out.append((k, g))
    return out


BAND = {"both": "Cited by both parties", "pet": "The petitioners, not the respondent",
        "resp": "The respondent, not the petitioners", "amici": "Amici only (no party cites it)"}
BAND_SHORT = {"liq": "in question", "both": "both", "pet": "pet.", "resp": "resp.", "amici": "amici"}
LAW_GROUP = dict(BAND, liq="The law in question (questions presented; provisions involved)")
SPLIT_NOTE = ("Pet./Resp.: mentions by the side's party filings and by its amici, apart; Filings = party+amici filings "
              "citing it, pet./resp. Bands follow the parties: a case one party cites and the other side reaches only "
              "through amici sits in the citing party's band.")


def split_head(before, after):
    """Two header rows: Pet. / Resp. over party / amici."""
    top = [""] * len(before) + ["\\multicolumn{2}{c}{Pet.}", "\\multicolumn{2}{c}{Resp.}"] + [""] * len(after)
    return " & ".join(top) + "\\\\\n" + " & ".join(before + ["party", "amici", "party", "amici"] + after)


def summary_lines(d, what, unit="citations"):
    """-> [(label, text)]: each side split party/amici, then the both-parties count."""
    out = []
    for side, s in (("petitioner", "P"), ("respondent", "R")):
        out.append((SIDE_NAME[side], "%d %s (party %d, amici %d), %d %s" % (
            len(d[s]), what, len(d[s + "p"]), len(d[s + "a"]), sum(d[s].values()), unit)))
    out.append(("Cited by both parties", "%d %s (both sides counting amici: %d); by amici only: %d" % (
        len(d["contested"]), what, d["sides_both"], len(d["amici_only"]))))
    return out


def law_tex(lc):
    E = lambda t: c.esc(t, "tex")
    if not law_rows(lc):
        return ""
    out = ["{\\scriptsize\\itshape Not part of the record. Statutes, regulations and constitutional provisions cited in each "
           "filing (its appendix left out), at section level; a short form (``\\S\\ 26.5-4-205'') takes the code of the last full "
           "cite. Named = mentions by name (``the First Amendment''), counted apart. Sides: the parties' filings plus the amici supporting each.\\par}\\vspace{3pt}"]
    out += ["\\textbf{%s:} %s.\\par" % (a, b) for a, b in summary_lines(lc, "provisions")]
    out.append("\\vspace{4pt}")
    if lc["liq"]:
        out.append("\\textbf{The law in question} {\\footnotesize (named in the questions presented or a party's provisions-involved section)}: "
                   "{\\footnotesize %s}\\par\\vspace{4pt}" % "; ".join(E(lawcites.label(k)) for k in lc["liq"]))

    def table(rows, head, spec):
        return ("{\\footnotesize\\setlength{\\tabcolsep}{3pt}\\begin{tabular}{%s}\n%s\\\\\\hline\n%s\\\\\n\\end{tabular}\\par}\\vspace{4pt}\n"
                % (spec, " & ".join(head), "\\\\\n".join(" & ".join(r) for r in rows)))
    out.append("\\textbf{Coupling between the filings} {\\footnotesize (shared provisions $\\div$ provisions cited by either of the two, "
               "\\%; amici grouped by stage and side, with the number of briefs; $n$ = provisions cited; appendices not counted)}\\par")
    out.append(couple_table(lc, E, table))
    rows, prev = [], None
    for i, (k, g) in enumerate(law_rows(lc), 1):
        if g != prev:
            rows.append("\\multicolumn{8}{@{}l}{\\rule{0pt}{2.4ex}\\textbf{%s}}" % LAW_GROUP[g])
            prev = g
        lab = E(lawcites.label(k))
        cells, fil = split_cells(lc, k)
        rows.append(" & ".join([str(i), "\\hyperlink{%s}{%s}" % (law_anchor(k), lab)] + cells + [fil,
                                "%d/%d" % (lc["nameP"][k], lc["nameR"][k]) if lc["nameP"][k] or lc["nameR"][k] else ""]))
    return ("\\pdfbookmark[0]{Statutes and provisions the filings cite}{laws}\n"
            "\\begin{tcolorbox}[enhanced, breakable, colback=%s, colframe=%s!40!black, boxrule=0.4pt, arc=1.5pt,\n"
            "  left=5pt, right=5pt, top=4pt, bottom=4pt, fontupper=\\small]\n"
            "\\tocback\\tocadd{tocsec}{Statutes and provisions the filings cite}\\textbf{Statutes and provisions the filings cite.}\\par\\vspace{2pt}\n%s\n\\end{tcolorbox}\n\\vspace{6pt}\n"
            "\\clearpage\\pdfbookmark[0]{Every provision, by side}{provisions}\n"
            "\\noindent\\tocback\\tocadd{tocsec}{Every provision, by side}{\\large\\bfseries Every provision, by side\\par}\\vspace{2pt}\n"
            "{\\scriptsize\\itshape %s Named = mentions by name, pet./resp. (amici included).\\par}\\vspace{3pt}\n"
            "{\\footnotesize\\setlength{\\tabcolsep}{3pt}%s\\renewcommand{\\arraystretch}{1.2}\\setlength{\\LTleft}{0pt}\\setlength{\\LTright}{0pt}\n"
            "\\begin{longtable}{@{\\extracolsep{\\fill}}r p{7.4cm} r r r r r r@{}}\n"
            "%s\\\\\\hline\\endhead\n%s\\\\\\hline\n\\end{longtable}}\n") % (
        COUPLE_COLOR, COUPLE_COLOR.split("!")[0], "\n".join(out), E(SPLIT_NOTE), RULED,
        split_head(["\\#", "Provision"], ["Filings", "Named"]), "\\\\\\hline\n".join(rows))


def law_md(lc, statutes):
    E = lambda t: c.esc(t, "md")
    if not law_rows(lc):
        return []
    def link(k, table=False):
        if lawcites.note_name(k) not in statutes:
            return E(lawcites.label(k))
        return "[[%s%s|%s]]" % (lawcites.note_name(k), "\\" if table else "", E(lawcites.label(k)))
    L = ["## Statutes and provisions the filings cite", "",
         "*Not part of the record. Statutes, regulations and constitutional provisions cited in each filing (its appendix "
         "left out), at section level; a short form takes the code of the last full cite. Named = mentions by name "
         "(\"the First Amendment\"), counted apart. Sides: the parties' filings plus the amici supporting each.*", ""]
    L += ["- **%s:** %s" % ab for ab in summary_lines(lc, "provisions")] + [""]
    if lc["liq"]:
        L += ["**The law in question** (named in the questions presented or a party's provisions-involved section): " +
              "; ".join(link(k) for k in lc["liq"]), ""]
    L += ["### Coupling between filings (provisions)", "",
          "Shared provisions ÷ provisions cited by either of the two, in percent; amici grouped by stage and side; n = provisions cited.", ""]
    rows = couple_rows(lc)
    L += ["| | %s | n |" % " | ".join(r[0] for r in rows), "|---|%s--:|" % ("--:|" * len(rows))]
    for letter, lab, n, cells in rows:
        L.append("| %s %s | %s | %d |" % (letter, E(lab), " | ".join(cells), n))
    L += ["", "### Every provision, by side", "", SPLIT_NOTE, "",
          "| # | Provision | Group | Pet. party | Pet. amici | Resp. party | Resp. amici | Filings | Named |",
          "|--:|---|---|--:|--:|--:|--:|--:|--:|"]
    for i, (k, g) in enumerate(law_rows(lc), 1):
        cells, fil = split_cells(lc, k, "0")
        L.append("| %d | %s | %s | %s | %s | %s |" % (
            i, link(k, True), BAND_SHORT[g], " | ".join(cells), fil,
            "%d/%d" % (lc["nameP"][k], lc["nameR"][k]) if lc["nameP"][k] or lc["nameR"][k] else ""))
    return L + [""]


# ---------------------------------------------------------------- the U.S. Code provisions in the case law (scope §4)
USC_TOP = 25                                    # provisions shown, the most cited by the filings first


def usc_context(lc, cp):
    """Each U.S.C. provision the filings cite, as the co-citation build sees it: the sub-clusters ("areas") whose
    decisions cite it most in the newest five-year slice (cocite usc-profile), and its most cited and newest
    appellate decisions (cocite usc-citedby), marked where the filings cite them too.
    -> (rows, missing): rows [{key, P, R, total, areas [(name, n, share)], cited [(ref, name, year, mine)],
    recent [(ref, name, filed, mine)]}]; missing = the commands that would build what is not there."""
    from tribonian import cocite_usc as cu
    keys = sorted((k for k in set(lc["P"]) | set(lc["R"]) if k.startswith("usc:")),
                  key=lambda k: (-(lc["P"][k] + lc["R"][k]), lawcites.sort_key(k)))
    if not keys:
        return [], []
    missing = []
    try:
        from tribonian import cocite
        st = cu._sec_state(cocite.NOTE_VIEW)
    except Exception:
        st = None
    if st is None:
        missing.append(("tribonian cocite usc-profile", "areas"))
    try:
        cb, _, _ = cu._cb_state()
    except Exception:
        cb = None
    if cb is None:
        missing.append(("tribonian cocite usc-citedby", "decisions"))
    mine = set(cp["P"]) | set(cp["R"])
    rows = []
    for k in keys[:USC_TOP]:
        _, t, sec = k.split(":", 2)
        node = cu.ukey(t, sec)
        r = {"key": k, "P": lc["P"][k], "R": lc["R"][k], "total": None, "areas": [], "cited": [], "recent": []}
        if st is not None:
            db, pr, _, _ = st
            vl_lin = cocite.vault_links(db)[0]
            last = pr.execute("SELECT slice FROM noden WHERE node=? ORDER BY slice DESC LIMIT 1", (node,)).fetchone()
            if last:
                for sub, n, share in pr.execute("SELECT sub, n, share FROM prof WHERE slice=? AND node=? ORDER BY n DESC LIMIT 2",
                                                (last[0], node)):
                    name, lin, _ = cocite.unit_name(db, last[0], sub, "sub")
                    r["areas"].append((name or "sub-cluster %d" % sub, n, share, vl_lin.get(lin)))
                r["slice"] = last[0]
        if cb is not None:
            t_ = cb.execute("SELECT decisions FROM total WHERE node=?", (node,)).fetchone()
            r["total"] = t_[0] if t_ else 0
            for kind, n_ in (("cited", 3), ("recent", 2)):
                seen = set()
                for ref, name, year, filed in cb.execute("SELECT ref, name, year, filed FROM top WHERE node=? AND kind=? "
                                                         "ORDER BY rank LIMIT ?", (node, kind, n_ + 3)):
                    if (name, filed) in seen or len(r[kind]) >= n_:   # CourtListener keeps some decisions twice
                        continue
                    seen.add((name, filed))
                    r[kind].append((ref, name, filed[:4] if kind == "cited" and filed else (filed or year), ref in mine))
        rows.append(r)
    return rows, missing


USC_NOTE = ("Not part of the record. The U.S. Code provisions the filings cite, most cited first, as the case law sees them: "
            "the co-citation areas whose appellate decisions cite each most in the newest five years (share of the area's "
            "decisions), the decisions citing it most cited by later courts, and the newest appellate ones. "
            "A mark = a case the filings cite too.")


def usc_tex(rows, missing, nall):
    E = lambda t: c.esc(t, "tex")
    if not rows:
        return ""
    mk = lambda m: "~$\\surd$" if m else ""
    body = []
    for r in rows:
        lab = E(lawcites.label(r["key"]))
        first = "\\textbf{%s}\\newline{\\scriptsize pet. %d, resp. %d%s}" % (
            lab, r["P"], r["R"], "\\newline %s decisions" % format(r["total"], ",") if r["total"] else "")
        areas = "; ".join("%s {\\scriptsize %d (%.0f\\%%)}" % (E(n), k, 100 * sh) for n, k, sh, _ in r["areas"]) or "--"
        if r["areas"]:
            areas = "{\\scriptsize %d--%02d:} " % (r["slice"], (r["slice"] + 4) % 100) + areas
        cases = "; ".join("%s (%s)%s" % (E(n), y, mk(m)) for _, n, y, m in r["cited"])
        new = "; ".join("%s (%s)%s" % (E(n), d, mk(m)) for _, n, d, m in r["recent"])
        dec = ("\\textit{Most cited:} %s" % cases if cases else "") + ("\\newline\\textit{Newest:} %s" % new if new else "")
        body.append("%s & %s & %s" % (first, areas, dec or "--"))
    more = " %d more not shown." % (nall - len(rows)) if nall > len(rows) else ""
    miss = (" Not built here: %s." % "; ".join("\\texttt{%s} (%s)" % (E(m), w) for m, w in missing)) if missing else ""
    return ("\\headroom{8}\\pdfbookmark[0]{U.S. Code provisions in the case law}{usc-context}\n"
            "\\noindent\\tocback\\tocadd{tocsec}{U.S. Code provisions in the case law}{\\large\\bfseries U.S. Code provisions in the case law\\par}\\vspace{2pt}\n"
            "{\\scriptsize\\itshape %s%s%s\\par}\\vspace{3pt}\n"
            "{\\footnotesize\\setlength{\\tabcolsep}{3pt}%s\\renewcommand{\\arraystretch}{1.2}\n"
            "\\begin{longtable}{@{}p{3.3cm} p{5.2cm} p{7.3cm}@{}}\n"
            "Provision & Areas citing it most & Decisions citing it\\\\\\hline\\endhead\n%s\\\\\\hline\n\\end{longtable}}\n") % (
        E(USC_NOTE), more, miss, RULED, "\\\\\\hline\n".join(body))


def usc_md(rows, missing, nall, statutes):
    from tribonian import cocite_usc as cu
    E = lambda t: c.esc(t, "md")
    if not rows:
        return []
    index = c.load_index()
    link = lambda k: "[[%s\\|%s]]" % (lawcites.note_name(k), E(lawcites.label(k))) if lawcites.note_name(k) in statutes else E(lawcites.label(k))
    case = lambda ref, n, m: cu.case_cell(ref, n, index) + (" ✓" if m else "")
    L = ["### U.S. Code provisions in the case law", "", "*%s*" % USC_NOTE, ""]
    if missing:
        L += ["Not built here: %s." % "; ".join("`%s` (%s)" % mw for mw in missing), ""]
    L += ["| Provision | Pet. | Resp. | Decisions | Areas citing it most | Most cited | Newest appellate |",
          "|---|--:|--:|--:|---|---|---|"]
    for r in rows:
        areas = "; ".join("%s %d (%.0f%%)" % ("[[%s\\|%s]]" % (note, E(n).replace("|", "/")) if note else E(n).replace("|", "/"), k, 100 * sh)
                          for n, k, sh, note in r["areas"])       # linked to the co-citation vault's lineage note
        L.append("| %s | %d | %d | %s | %s | %s | %s |" % (
            link(r["key"]), r["P"], r["R"], format(r["total"], ",") if r["total"] else "", areas,
            "; ".join("%s (%s)" % (case(ref, n, m), y) for ref, n, y, m in r["cited"]),
            "; ".join("%s (%s)" % (case(ref, n, m), d) for ref, n, d, m in r["recent"])))
    if nall > len(rows):
        L += ["", "%d more U.S. Code provisions not shown." % (nall - len(rows))]
    return L + [""]


# ---------------------------------------------------------------- a header per filing, in its cover color (scope §6)

def covers_defs():
    from tribonian import covers
    return covers.tex_defs()


def group_covers(fs, below=False):
    """The cover color of each row of the grouped coupling table (group_sets' order)."""
    from tribonian import covers
    out = [covers.cover(f["kind"], f["stage"], f["side"]) for f in fs if f["kind"] != "amicus"]
    for stage, _ in STAGES[1:]:
        for side in ("petitioner", "respondent", "neither"):
            if any(f["kind"] == "amicus" and f["stage"] == stage and (f["side"] or "neither") == side for f in fs):
                out.append(covers.cover("amicus", stage, side))
    return out + (["gray"] if below else [])


def group_index(cp, f):
    """The coupling-table row a filing belongs to: its own (a party filing) or its amici group."""
    want = f["abbr"] if f["kind"] != "amicus" else "%s amici, %s" % (
        dict(STAGES)[f["stage"]].replace(" Stage", "").replace("Certiorari", "Cert."),
        {"petitioner": "pet.", "respondent": "resp.", "neither": "neither"}[f["side"] or "neither"])
    return next((i for i, (lab, _, _) in enumerate(cp["groups"]) if lab == want), None)


def filing_header(fs, i, cp, lc, ucr):
    """The five parts of a filing's header (scope §6), as data both renderers read."""
    f = fs[i]
    mine = set(f["cites"])
    others = set().union(*(set(g["cites"]) for j, g in enumerate(fs) if j != i)) if len(fs) > 1 else set()
    own = set().union(*(set(g["cites"]) for j, g in enumerate(fs) if j != i and g["side"] == f["side"] and f["side"]), set())
    other_side = set().union(*(set(g["cites"]) for g in fs if g["side"] and f["side"] and g["side"] != f["side"]), set())
    parties = [j for j, g in enumerate(fs) if g["kind"] != "amicus" and j != i]
    strip = [(fs[j]["abbr"], cp["matrix"][i][j]) for j in parties]
    closest = max(strip, key=lambda x: x[1]) if strip else None
    gi = group_index(cp, f)
    laws = Counter()
    for k, n in f["laws"]["cites"].items():
        laws[lawcites.section_of(k)] += n
    area = {r["key"]: r["areas"][0][0] for r in ucr if r["areas"]}
    return {"letter": chr(65 + gi) if gi is not None else "", "group": cp["groups"][gi][0] if gi is not None else "",
            "n": len(mine), "mentions": sum(f["cites"].values()), "miss": sum(f["miss"].values()),
            "nlaws": len(laws), "lawmiss": sum(f["laws"].get("unresolved", {}).values()), "strip": strip, "closest": closest, "alone": len(mine - others),
            "own_only": len((mine & own) - other_side), "both": len(mine & other_side),
            "laws": [(k, n, area.get(k)) for k, n in sorted(laws.items(), key=lambda kv: (-kv[1], lawcites.sort_key(kv[0])))[:8]],
            "more_laws": max(0, len(laws) - 8), "liq": set(lc["liq"])}


def header_lines(f, h, fmt, link=None):
    """The header as lines of text in fmt ('tex' | 'md'); link(key) -> a provision's link (md)."""
    E = lambda t: c.esc(t, fmt)
    pct = "\\%" if fmt == "tex" else "%"
    who = "%s · %s · %s" % (f["who"] if f["kind"] == "amicus" else short_party(f["who"]), f["title"], c.long_date(f["date"]))
    if f["kind"] == "amicus" and f["side"] in SIDE_NAME:
        who += " · supporting %ss" % f["side"]
    elif f["kind"] != "amicus" and f["side"]:
        who += " · %s" % f["side"]
    L = [E(who) + (" — coupling row %s%s" % (h["letter"], " (%s)" % E(h["group"]) if f["kind"] == "amicus" else "") if h["letter"] else "")]
    L.append("Cites %d cases (%d mentions)%s; %d statutes and provisions%s." % (
        h["n"], h["mentions"], ", %d citations not resolved" % h["miss"] if h["miss"] else "", h["nlaws"],
        " (%d bare section cites not resolved)" % h["lawmiss"] if h.get("lawmiss") else ""))
    if h["strip"]:
        L.append("Shares with " + " · ".join("%s %d%s" % (E(a), round(100 * v), pct) for a, v in h["strip"]) +
                 ("; closest: %s" % E(h["closest"][0]) if h["closest"] and h["closest"][1] > 0 else ""))
    L.append("Its own ground: %d cases no other filing cites; %d shared with its own side only, %d with the other side." % (
        h["alone"], h["own_only"], h["both"]))
    if h["laws"]:
        def one(k, n, area):
            lab = E(lawcites.label(k))
            if fmt == "tex":
                lab = "\\hyperlink{%s}{%s}" % (law_anchor(k), lab)
            elif fmt == "md" and link:
                lab = link(k)
            return lab + (" ×%d" % n if n > 1 else "") + (" (%s)" % E(area) if area else "")
        L.append("Statutes: " + "; ".join(one(*x) for x in h["laws"]) + ("; %d more" % h["more_laws"] if h["more_laws"] else "") + ".")
    return L


def header_tex(f, h):
    from tribonian import covers
    name = covers.cover(f["kind"], f["stage"], f["side"])
    L = header_lines(f, h, "tex")
    return ("\\begin{tcolorbox}[enhanced, breakable, colback=cover-%s, colframe=cover-%s-edge, boxrule=%s, arc=1.5pt,\n"
            "  left=5pt, right=5pt, top=3pt, bottom=3pt, fontupper=\\small]\n\\textbf{%s}\\par\n%s\n\\end{tcolorbox}\\vspace{4pt}\n") % (
        name, name, "0.8pt" if name == "white" else "0.4pt", L[0], "\n".join("%s\\par" % x for x in L[1:]))


def header_md(f, h, statutes):
    from tribonian import covers
    name = covers.cover(f["kind"], f["stage"], f["side"])
    link = lambda k: "[[%s|%s]]" % (lawcites.note_name(k), c.esc(lawcites.label(k), "md")) \
        if lawcites.note_name(k) in statutes else c.esc(lawcites.label(k), "md")
    L = header_lines(f, h, "md", link)
    return ["> [!cover-%s] %s" % (name, L[0])] + [">"] + ["> %s" % x for x in L[1:]] + [""]


def area_profile(cp, names, db):
    """Mentions per cocite area, each side. -> [(area name, share P, share R, n P, n R)]."""
    if db is None:
        return []
    tot = {"P": Counter(), "R": Counter()}
    for side in ("P", "R"):
        for cid, n in cp[side].items():
            a = names[cid].get("area")
            tot[side][a[1] if a else "(no area)"] += n
    sp, sr = sum(tot["P"].values()) or 1, sum(tot["R"].values()) or 1
    keys = sorted(set(tot["P"]) | set(tot["R"]), key=lambda k: -(tot["P"][k] / sp + tot["R"][k] / sr))
    return [(k, tot["P"][k] / sp, tot["R"][k] / sr, tot["P"][k], tot["R"][k]) for k in keys]



# ---------------------------------------------------------------- the analysis, as Markdown and TeX

SIDE_NAME = {"petitioner": "Petitioners' side", "respondent": "Respondent's side"}
COUPLE_COLOR = "violet!8"
TOP = 25


def nm(names, cid, n=48):
    e = names.get(cid) or {}
    s = e.get("short") or e.get("name") or str(cid)
    s = s if len(s) <= n else s[:n - 1].rstrip() + "…"
    return "%s (%s)" % (s, e.get("year") or "?")


def cite_of(names, cid):
    """The citation to fetch it by ("tribonian case fetch --cite ..."), U.S. Reports first."""
    return (names.get(cid) or {}).get("cite") or ""


def all_rows(cp):
    """Every authority: both parties first (ranked by the lesser party's mentions), then each party
    without the other, then the cases only amici cite. -> [(cid, group)]."""
    return ([(k, "both") for k in cp["contested"]] + [(k, "pet") for k in cp["only_p"]] +
            [(k, "resp") for k in cp["only_r"]] + [(k, "amici") for k in cp["amici_only"]])


RULED = "\\setlength{\\arrayrulewidth}{0.2pt}"          # thin lines between rows, to follow a row across


def link_md(names, index, cid, n=60):
    e, label = index.get(str(cid)), c.esc(nm(names, cid, n), "md")
    return "[[%s\\|%s]]" % (e["slug"], label) if e else label


def couple_md(cp, names, index, fs, areas):
    E = lambda t: c.esc(t, "md")
    L = ["## Authorities the filings share", "",
         "*Not part of the record. Reporter citations in each filing (body and footnotes; tables, covers and appendices "
         "left out), resolved to CourtListener clusters through the local database by `scotus.py`; counts are mentions, "
         "short cites (\"605 U.S. at 181\") included. Sides: the parties' filings plus the amici supporting each, from "
         "the briefs' covers.*", ""]
    L += ["- **%s:** %s" % ab for ab in summary_lines(cp, "cases", "mentions")] + [""]
    L += ["### Every authority, by side", "",
          "Cited by both parties first (ranked by how much the less-reliant party leans on them), then the petitioners "
          "and not the respondent, then the respondent and not the petitioners, then amici only. " + SPLIT_NOTE +
          " Cite is what `tribonian case fetch --cite` takes.", "",
          "| # | Case | Cite | Group | Pet. party | Pet. amici | Resp. party | Resp. amici | Filings | Below | Area |",
          "|--:|---|---|---|--:|--:|--:|--:|--:|:-:|---|"]
    for i, (k, g) in enumerate(all_rows(cp), 1):
        a = (names[k].get("area") or (None, ""))[1] or ""
        cells, fil = split_cells(cp, k, "0")
        L.append("| %d | %s | %s | %s | %s | %s | %s | %s |" % (
            i, link_md(names, index, k), cite_of(names, k), BAND_SHORT[g], " | ".join(cells), fil,
            "✓" if k in cp["below"] else "", E(a.replace("|", "/"))))      # before esc: it now writes \| itself
    if cp["below"]:
        L += ["", "### Engagement with the decision below", "",
              "How many of each filing's cases the court of appeals' opinion also cites (%d cases there)." % len(cp["below"]), "",
              "| Filing | Shared with below | Of its cases | Share |", "|---|--:|--:|--:|"]
        for abbr, k, n in cp["engage"]:
            L.append("| %s | %d | %d | %s |" % (E(abbr), k, n, "%d%%" % round(100 * k / n) if n else "–"))
    L += ["", "### Coupling between filings", "",
          "Shared cases ÷ cases cited by either of the two (Jaccard), in percent. Amici are grouped by stage and side, "
          "with the number of briefs in each group; n = cases cited (a group: all its briefs together). Appendices are not counted.", ""]
    rows = couple_rows(cp)
    L += ["| | %s | n |" % " | ".join(r[0] for r in rows), "|---|%s--:|" % ("--:|" * len(rows))]
    for letter, lab, n, cells in rows:
        L.append("| %s %s | %s | %d |" % (letter, E(lab), " | ".join(cells), n))
    if areas:
        L += ["", "### Areas each side draws on", "",
              "Mentions by the cited case's co-citation area (`cocite.py`, appellate view; area names written by Claude "
              "from each area's evidence).", "", "| Area | Pet. side | Resp. side |", "|---|--:|--:|"]
        for a, p, r, np_, nr in areas[:15]:
            L.append("| %s | %d%% (%d) | %d%% (%d) |" % (E(a.replace("|", "/")), round(100 * p), np_, round(100 * r), nr))
    return L + [""]


def couple_rows(cp):
    """The grouped coupling table: (letter, label, n, cells), one rule for every cell, the diagonal '·'."""
    g = cp["groups"]
    return [(chr(65 + a), lab + (" (%d)" % k if k > 1 or "amici" in lab else ""), len(st),
             ["·" if a == b else "%d" % round(100 * cp["gmatrix"][a][b]) for b in range(len(g))])
            for a, (lab, st, k) in enumerate(g)]


def couple_table(cp, E, table):
    rows = couple_rows(cp)
    if len(rows) < 2:
        return "{\\footnotesize (fewer than two filings with citations: nothing to compare)}\\par\\vspace{4pt}\n"
    sw = ["\\coverswatch{%s}\\ " % x for x in cp.get("covers", [])] + [""] * len(rows)
    body = [["%s%s %s" % (sw[r], L, E(lab))] + [("$\\cdot$" if v == "·" else v) for v in cells] + ["%d" % n]
            for r, (L, lab, n, cells) in enumerate(rows)]
    return table(body, [""] + [L for L, _, _, _ in rows] + ["$n$"], "l" + "r" * len(rows) + "|r")


def couple_tex(cp, names, fs, areas):
    E = lambda t: c.esc(t, "tex")
    out = ["{\\scriptsize\\itshape Not part of the record. Reporter citations in each filing, resolved to CourtListener "
           "clusters through the local database (\\texttt{scotus.py}); counts are mentions. Sides: the parties' filings "
           "plus the amici supporting each.\\par}\\vspace{3pt}"]
    out += ["\\textbf{%s:} %s.\\par" % (a, b) for a, b in summary_lines(cp, "cases", "mentions")]
    out.append("\\vspace{4pt}")

    def table(rows, head, spec):
        return ("{\\footnotesize\\setlength{\\tabcolsep}{3pt}\\begin{tabular}{%s}\n%s\\\\\\hline\n%s\\\\\n\\end{tabular}\\par}\\vspace{4pt}\n"
                % (spec, " & ".join(head), "\\\\\n".join(" & ".join(r) for r in rows)))
    out.append("{\\footnotesize Every authority is listed by side in the table after this box (``Every authority, by side'').}\\par\\vspace{3pt}")
    if cp["below"]:
        out.append("\\textbf{Engagement with the decision below} {\\footnotesize (of each filing's cases, how many the "
                   "court of appeals also cites; %d there):} {\\footnotesize %s}\\par\\vspace{3pt}" % (
                       len(cp["below"]), "; ".join("%s %d/%d" % (E(a), k, n) for a, k, n in cp["engage"])))
    parties = [i for i, f in enumerate(fs) if f["kind"] != "amicus"] + ([len(fs)] if cp["below"] else [])
    out.append("\\textbf{Coupling between the filings} {\\footnotesize (shared cases $\\div$ cases cited by either of the two, "
               "\\%; amici grouped by stage and side, with the number of briefs; $n$ = cases cited; appendices not counted)}\\par")
    out.append(couple_table(cp, E, table))
    am = []
    for i, f in enumerate(fs):
        if f["kind"] != "amicus":
            continue
        best = max((j for j in parties if j != len(fs)), key=lambda j: cp["matrix"][i][j], default=None)
        if best is not None:
            am.append("%s (%s): closest to %s, %d\\%%" % (E(f["who"]), E(f["side"][:4] + "." if f["side"] else "?"),
                                                     E(cp["sets"][best]), round(100 * cp["matrix"][i][best])))
    if am:
        out.append("\\textbf{Amici:} {\\footnotesize %s}\\par\\vspace{3pt}" % "; ".join(am))
    if areas:
        rows = [[E(a[:58]), "%d\\%%" % round(100 * p), "%d\\%%" % round(100 * r)] for a, p, r, _, _ in areas[:12]]
        out.append("\\textbf{Areas each side draws on} {\\footnotesize (share of mentions by the cited case's co-citation area)}\\par")
        out.append(table(rows, ["Area", "Pet.", "Resp."], "p{7.4cm}rr"))
    return ("\\pdfbookmark[0]{Authorities the filings share}{coupling}\n"
            "\\begin{tcolorbox}[enhanced, breakable, colback=%s, colframe=%s!40!black, boxrule=0.4pt, arc=1.5pt,\n"
            "  left=5pt, right=5pt, top=4pt, bottom=4pt, fontupper=\\small]\n"
            "\\tocback\\tocadd{tocsec}{Authorities the filings share}\\textbf{Authorities the filings share.}\\par\\vspace{2pt}\n%s\n\\end{tcolorbox}\n\\vspace{6pt}\n") % (
        COUPLE_COLOR, COUPLE_COLOR.split("!")[0], "\n".join(out))


def authorities_tex(cp, names):
    """Every authority in one ruled longtable: both sides, then each side alone (the other side's
    count is 0). Runs across pages with the header repeated."""
    E = lambda t: c.esc(t, "tex")
    rows, prev = [], None
    for i, (k, g) in enumerate(all_rows(cp), 1):
        if g != prev:                            # a labelled band where the groups change
            rows.append("\\multicolumn{9}{@{}l}{\\rule{0pt}{2.4ex}\\textbf{%s}}" % BAND[g])
            prev = g
        cells, fil = split_cells(cp, k)
        rows.append(" & ".join([str(i), E(nm(names, k, 60)), E(cite_of(names, k))] + cells + [fil,
                                "x" if k in cp["below"] else ""]))
    if not rows:
        return ""
    head = split_head(["\\#", "Case", "Cite"], ["Filings", "Below"])
    return ("\\pdfbookmark[0]{Every authority, by side}{authorities}\n"
            "\\noindent\\tocback\\tocadd{tocsec}{Every authority, by side}{\\large\\bfseries Every authority, by side\\par}\\vspace{2pt}\n"
            "{\\scriptsize\\itshape Not part of the record. %s Below = cited in the court of appeals' opinion. "
            "Cite is what \\texttt{tribonian case fetch --cite} takes.\\par}\\vspace{3pt}\n"
            "{\\footnotesize\\setlength{\\tabcolsep}{3pt}%s\\renewcommand{\\arraystretch}{1.2}\\setlength{\\LTleft}{0pt}\\setlength{\\LTright}{0pt}\n"
            "\\begin{longtable}{@{\\extracolsep{\\fill}}r p{6.5cm} p{2.9cm} r r r r r c@{}}\n"
            "%s\\\\\\hline\\endhead\n%s\\\\\\hline\n\\end{longtable}}\n") % (
        c.esc(SPLIT_NOTE, "tex"), RULED, head, "\\\\\\hline\n".join(rows))


def docket_tex(data, qp_text):
    """The yellow box at the top: parties, the decision below, dates, the questions presented."""
    E = lambda t: c.esc(t, "tex")
    f = data["feed"]
    lines = ["{\\centering\\bfseries %s\\par}\\vspace{2pt}" % E("%s v. %s" % (party(f.get("PetitionerTitle")), party(f.get("RespondentTitle")))),
             "{\\centering No. %s \\textperiodcentered\\ docketed %s \\textperiodcentered\\ %s%s\\par}\\vspace{2pt}" % (
                 E(data["number"]), E(f.get("DocketedDate", "")),
                 "an application" if "A" in data["number"] else "cert.\\ granted %s" % E(c.long_date(data.get("granted")) or "–"),
                 " \\textperiodcentered\\ argued %s" % E(c.long_date(data["argued"])) if data.get("argued") else ""),
             "%s, No.~%s%s%s.\\par" % (
                 E(f.get("LowerCourt", "")), E((f.get("LowerCourtCaseNumbers") or "").strip("() ")),
                 ", decided %s" % E(f["LowerCourtDecision"]) if f.get("LowerCourtDecision") else "",
                 "; rehearing denied %s" % E(f["LowerCourtRehearingDenied"]) if f.get("LowerCourtRehearingDenied") else "")]
    if qp_text:
        lines.append("\\vspace{3pt}\\textbf{Questions presented} {\\footnotesize (the Clerk's statement)}\\par")
        lines += ["{\\small %s\\par}" % E(p) for p in qp_text]
    return ("\\tocadd{tocsec}{The case}\\pdfbookmark[0]{The case}{docket}\n"
            "\\begin{tcolorbox}[enhanced, breakable, colback=%s, colframe=%s!60!black, boxrule=0.4pt, arc=1.5pt,\n"
            "  left=5pt, right=5pt, top=4pt, bottom=4pt, fontupper=\\small]\n%s\n\\end{tcolorbox}\n\\vspace{6pt}\n") % (
        c.HEAD_COLOR, c.HEAD_COLOR.split("!")[0], "\n".join(lines))


def qp_paragraphs(data):
    """The Clerk's question-presented PDF -> paragraphs (the docket line and case name left out)."""
    text = extract.plain(brief_text(data["qp"])) if data.get("qp") else ""
    if not text.strip():
        return []
    paras, cur = [], []
    for l in text.split("\n"):
        t = " ".join(l.split())
        if not t:
            if cur:
                paras.append(c.join_lines(cur))
            cur = []
        elif re.match(r"(?i)^(decision below|lower court case number|\d{2}-\d+\s*$|questions? presented\s*$)", t):
            continue
        elif not re.match(r"(?i)^.* v\. .*$", t) or cur:
            cur.append(t)
    if cur:
        paras.append(c.join_lines(cur))
    return [x for x in paras if len(x) > 30]


# ---------------------------------------------------------------- good law, per side

def _goodlaw_one(cid):
    """In a worker process: casemap.goodlaw via case2md.profile_data, which caches it in
    cases/citedby/<cluster>/profile.json (the same file the case notes read)."""
    try:
        return cid, (c.profile_data(cid, scan=True) or {}).get("goodlaw")
    except Exception as e:
        return cid, {"error": str(e)}


def goodlaw_all(cids, workers=None):
    """cluster id -> casemap.goodlaw result. Cached ones are instant; the rest read citing opinions."""
    import os
    from concurrent.futures import ProcessPoolExecutor
    out, todo = {}, []
    for k in cids:
        p = c.CASES / "citedby" / str(k) / "profile.json"
        try:
            from tribonian import casemap
            g = json.loads(p.read_text(encoding="utf-8")).get("goodlaw") if p.exists() else None
            if g and g.get("version") == casemap.GOODLAW_VERSION:
                out[k] = g
                continue
        except (ValueError, OSError):
            pass
        todo.append(k)
    if todo:
        workers = workers or max(1, (os.cpu_count() or 2) // 2)
        print("good-law check: %d cases cached, %d to read (%d workers; cached afterwards)" % (len(out), len(todo), workers))
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for n, (k, g) in enumerate(ex.map(_goodlaw_one, todo), 1):
                out[k] = g
                if n % 10 == 0 or n == len(todo):
                    print("  %d of %d" % (n, len(todo)), flush=True)
    return out


def plaintiff_side(data, below_meta):
    """Which side brought the suit: the first-named party in the decision below's caption."""
    cap = (below_meta or {}).get("name") or ""
    first = re.split(r"\s+v\.?\s+", cap, 1)[0].lower()
    resp = party(data["feed"].get("RespondentTitle")).lower()
    pet = party(data["feed"].get("PetitionerTitle")).lower()
    words = lambda s: set(re.findall(r"[a-z]{4,}", s)) - {"united", "states", "department"}
    if words(resp) & words(first):
        return "respondent"
    if words(pet) & words(first):
        return "petitioner"
    return "respondent"


def gl_word(g):
    if not g or g.get("error"):
        return "unknown", "not checked"
    st = g.get("status")
    if st == "red":
        return st, "bad law? from %s" % (g.get("red_year") or "?")
    if st == "yellow":
        return st, "doubts from %s" % (g.get("yellow_year") or "?")
    return st, "good"


def status_columns(data, cp, names, gl, below_meta):
    """-> [(side, party name, role, [(cid, mentions)])], plaintiff first."""
    pl = plaintiff_side(data, below_meta)
    order = [pl, "petitioner" if pl == "respondent" else "respondent"]
    cols = []
    for side in order:
        cnt = cp["P"] if side == "petitioner" else cp["R"]
        name = party(data["feed"].get("PetitionerTitle" if side == "petitioner" else "RespondentTitle"))
        cols.append((side, name, "plaintiff" if side == pl else "defendant", cnt.most_common()))
    return cols


def status_parts(cols, amici_only):
    """-> (common [(cid, mentions left, mentions right)], left-only [(cid, n)], right-only [(cid, n)]).
    Common ones ranked by the lesser side's mentions; each side's own by its mentions."""
    left, right = dict(cols[0][3]), dict(cols[1][3])
    common = sorted((k for k in left if k in right), key=lambda k: (-min(left[k], right[k]), -(left[k] + right[k])))
    return ([(k, left[k], right[k]) for k in common], [(k, n) for k, n in cols[0][3] if k not in right],
            [(k, n) for k, n in cols[1][3] if k not in left])


def status_md(cols, names, index, gl, amici_only):
    E = lambda t: c.esc(t, "md")
    mark = lambda st: {"red": "🔴", "yellow": "🟡", "green": "🟢"}.get(st, "⚪")
    common, lonly, ronly = status_parts(cols, amici_only)
    (ls, ln, lr, _), (rs, rn, rr, _) = cols
    L = ["## Authorities and their status", "",
         "*Status from `casemap.py goodlaw` (rules %s): words in later opinions from courts that could overrule it; "
         "red is a lead to check, not a holding. Counts are each side's, amici included; † = cited only by amici, "
         "no party.*" % (next((g.get("version") for g in gl.values() if g), "?")), "",
         "### Common authorities", "", "| # | Case | Cite | Status | %s | %s |" % (E(ln), E(rn)), "|--:|---|---|---|--:|--:|"]
    for i, (k, a, b) in enumerate(common, 1):
        st, w = gl_word(gl.get(k))
        L.append("| %d | %s%s | %s | %s %s | %d | %d |" % (i, link_md(names, index, k, 60), " †" if k in amici_only else "",
                                                         cite_of(names, k), mark(st), w, a, b))
    L += ["", "### Each side's own", "",
          "| # | %s (%s, %s below) | Cite | # | %s (%s, %s below) | Cite |" % (E(ln), ls, lr, E(rn), rs, rr),
          "|--:|---|---|--:|---|---|"]
    def cell(lst, i):
        if i >= len(lst):
            return "", "", ""
        k, n = lst[i]
        st, w = gl_word(gl.get(k))
        return str(i + 1), "%s %s%s ×%d — %s" % (mark(st), link_md(names, index, k, 50), " †" if k in amici_only else "",
                                                 n, w), cite_of(names, k)
    for i in range(max(len(lonly), len(ronly))):
        L.append("| %s | %s | %s | %s | %s | %s |" % (cell(lonly, i) + cell(ronly, i)))
    return L + [""]


def status_tex(cols, names, gl, amici_only):
    """Common authorities first, one ruled row each (status, cite, each side's mentions); then each
    side's own in two numbered columns, plaintiff below on the left. Longtables, so they run across
    pages with the header repeated."""
    E = lambda t: c.esc(t, "tex")
    col = {"red": c.GL_COLORS["red"][1], "yellow": c.GL_COLORS["yellow"][1], "green": c.GL_COLORS["green"][1]}
    dot = lambda st: "\\textcolor{%s}{$\\bullet$}" % col[st] if st in col else "$\\circ$"
    common, lonly, ronly = status_parts(cols, amici_only)
    (ls, ln, lr, _), (rs, rn, rr, _) = cols
    out = ["\\clearpage\\noindent\\tocback\\tocadd{tocstage}{Authorities and their status}\\pdfbookmark[0]{Authorities and their status}{status}{\\Large\\bfseries Authorities and their status\\par}\\vspace{4pt}\n"
           "{\\scriptsize\\itshape Not part of the record. Status from \\texttt{casemap.py goodlaw}: words in later opinions from "
           "courts that could overrule it --- %s~good, %s~doubts, %s~likely overruled or superseded (a lead to check, with the "
           "year the words start). Counts are each side's, amici included; \\textdagger\\ = cited only by amici, no party.\\par}\\vspace{4pt}\n"
           % (dot("green"), dot("yellow"), dot("red"))]
    dag = lambda k: "\\,\\textdagger" if k in amici_only else ""
    if common:
        rows = []
        for i, (k, a, b) in enumerate(common, 1):
            st, w = gl_word(gl.get(k))
            rows.append("%d & %s %s & %s & {\\scriptsize\\itshape %s} & %d & %d" % (
                i, dot(st), E(nm(names, k, 62)) + dag(k), E(cite_of(names, k)), E(w), a, b))
        out.append("\\noindent\\tocback\\tocadd{tocsec}{Common authorities}\\pdfbookmark[1]{Common authorities}{status-common}{\\large\\bfseries Common authorities\\par}\\vspace{2pt}\n"
                   "{\\footnotesize\\setlength{\\tabcolsep}{3pt}%s\\renewcommand{\\arraystretch}{1.2}\\setlength{\\LTleft}{0pt}\\setlength{\\LTright}{0pt}\n"
                   "\\begin{longtable}{@{\\extracolsep{\\fill}}r p{6.8cm} p{3.0cm} p{2.4cm} r r@{}}\n"
                   "\\# & Case & Cite & Status & \\parbox[b]{1.2cm}{\\raggedleft %s} & \\parbox[b]{1.2cm}{\\raggedleft %s}\\\\\\hline\\endhead\n"
                   "%s\\\\\\hline\n\\end{longtable}}\n" % (RULED, E(ln[:18]), E(rn[:18]), "\\\\\\hline\n".join(rows)))

    def cell(lst, i):
        if i >= len(lst):
            return ""
        k, n = lst[i]
        st, w = gl_word(gl.get(k))
        cite = cite_of(names, k)
        return "%d.~%s %s~{\\scriptsize$\\times$%d}\\newline{\\scriptsize %s%s\\itshape %s}" % (
            i + 1, dot(st), E(nm(names, k, 44)) + dag(k), n, E(cite), " --- " if cite else "", E(w))
    rows = max(len(lonly), len(ronly))
    if rows:
        head = " & ".join("\\textbf{%s}\\newline{\\scriptsize %s side only, %s below}" % (E(n_), s_, r_)
                          for s_, n_, r_ in ((ls, ln, lr), (rs, rn, rr)))
        body = "\\\\\\hline\n".join("%s & %s" % (cell(lonly, i), cell(ronly, i)) for i in range(rows))
        out.append("\\noindent\\tocback\\tocadd{tocsec}{Each side's own}\\pdfbookmark[1]{Each side's own}{status-own}{\\large\\bfseries Each side's own\\par}\\vspace{2pt}\n"
                   "{\\small\\setlength{\\tabcolsep}{3pt}%s\\renewcommand{\\arraystretch}{1.15}\n"
                   "\\begin{longtable}{@{}p{\\dimexpr(\\linewidth-2\\tabcolsep-\\arrayrulewidth)/2\\relax}|p{\\dimexpr(\\linewidth-2\\tabcolsep-\\arrayrulewidth)/2\\relax}@{}}\n%s\\\\\\hline\\endhead\n%s\\\\\\hline\n\\end{longtable}}\n"
                   % (RULED, head, body))
    return "".join(out)


# ---------------------------------------------------------------- build

def case_slug(data):
    f = data["feed"]
    return "scotus-%s-%s" % (data["number"], c.slugify("%s v %s" % (party(f.get("PetitionerTitle")), party(f.get("RespondentTitle"))), 50))


def pending_dir(slug):
    """md-cases/Pending SCOTUS/, unless the note was moved: an existing note's place wins, as for every case note."""
    existing = {p.stem: p.parent for p in c.NOTES.rglob("%s*.md" % slug)} if c.NOTES.is_dir() else {}
    where = existing.get(slug) or c.NOTES / FOLDER
    where.mkdir(parents=True, exist_ok=True)
    return where


def build(args):
    num = norm_number(args.number)
    if not case_file(num).exists():
        sys.exit("No %s. Run tribonian scotus fetch %s first." % (case_file(num).relative_to(c.ROOT), num))
    data = json.loads(case_file(num).read_text(encoding="utf-8"))
    con = c.local_db()
    if con is None:
        print("note: no local database (casedb.py): authorities stay unresolved and the decision below is left out")
    index = c.load_index()
    links = {int(k): e["slug"] for k, e in index.items()}
    statutes = c.statute_notes()
    slug = case_slug(data)
    ndir = pending_dir(slug)
    warnings = []

    # ---- the filings
    from tribonian import lawappendix, statecites
    # forms that do not name their state ("Penal Code § 187") are read as the court below's state('s)
    statecites.CONTEXT["states"] = statecites.court_name_states(data["feed"].get("LowerCourt"))
    fs = filings(data, con)
    vocab = words_of(*(f["brief"] for f in fs)) if fs else None
    for i, f in enumerate(fs):
        o = read_brief(f["brief"], f, i, lambda w, a=f["abbr"]: warnings.append("%s: %s" % (a, w)), args.appendix, vocab)
        if f["kind"] == "amicus":
            f["side"] = o["side_cover"] or f["side"]
        f["o"] = o
        f["cites"], f["miss"] = authorities(con, o["cite_text"])
        f["laws"] = lawcites.find(o["cite_text"])
        f["slug"] = "%s-%s-%s" % (slug, f["date"], c.slugify(f["abbr"], 30))

    # ---- the decision below
    below_ops, below_cites, below_meta = [], {}, None
    BELOW.clear()
    BELOW.update(below_dockets(data, con))
    cid = ensure_below(data, con, warnings)
    if cid:
        bdata = below_case(cid, con, index)
        if bdata:
            below_cites = c.cited_clusters(bdata)
            try:
                below_meta, below_ops, w = c.prepare(bdata, index)
                warnings += ["decision below: %s" % x for x in w]
            except c.Unsupported as e:
                warnings.append("decision below: cannot read its text (%s)" % e)
    below_where = None
    if not below_ops:                              # CourtListener has none: the copy in the petition's appendix
        got = below_from_appendix(fs, data, con, lambda w: warnings.append("decision below (Pet. App.): %s" % w))
        if got:
            o_, below_cites, below_where = got
            below_ops = [o_]
            print("decision below: from the petition's appendix, %s" % below_where)
        elif con is not None and not any(w.startswith("decision below:") for w in warnings):
            warnings.append("decision below: not found in the local database (%s %s), nor in the petition's appendix" % (
                data["feed"].get("LowerCourt"), data["feed"].get("LowerCourtCaseNumbers")))

    # ---- one cluster per case (CourtListener keeps two digitizations of many)
    canon_ = canonical(con, {k for f in fs for k in f["cites"]} | set(below_cites))
    for f in fs:
        merged = Counter()
        for k, n in f["cites"].items():
            merged[canon_.get(k, k)] += n
        f["cites"] = merged
    below_cites = {canon_.get(int(k), int(k)): v for k, v in below_cites.items()}

    # ---- the analysis
    cp = coupling(fs, below_cites, con)
    lc = law_analysis(fs, qp_paragraphs(data))
    # --no-law: no appendix, nothing fetched (the authority and provision tables stay)
    missing = law_missing(lc, getattr(args, "fetch", False), warnings, getattr(args, "fetch_state_law", False)) \
        if getattr(args, "law", True) else []
    allc = set(cp["P"]) | set(cp["R"]) | cp["below"] | {k for f in fs for k in f["cites"]}
    names = case_names(con, allc)
    areas = []
    try:
        from tribonian import cocite
        db = cocite.open_view(cocite.NOTE_VIEW)
    except (ImportError, sqlite3.Error, SystemExit, OSError):   # view not built
        db = None
    if db is not None:
        for k in set(cp["P"]) | set(cp["R"]):
            names[k]["area"] = area_for(db, k)
        areas = area_profile(cp, names, db)

    # ---- good law for every cited case (cached per case; --no-goodlaw skips it)
    gl = goodlaw_all(set(cp["P"]) | set(cp["R"])) if args.goodlaw and con is not None else {}
    cols = status_columns(data, cp, names, gl, below_meta)
    ucr, ucm = usc_context(lc, cp)
    uc = (ucr, ucm, sum(1 for k in set(lc["P"]) | set(lc["R"]) if k.startswith("usc:")))
    if ucm:
        warnings.append("U.S. Code in the case law: not built here: %s" % "; ".join("%s (%s)" % mw for mw in ucm))
    for i, f in enumerate(fs):                     # the cover-colored header of each filing (§6)
        f["header"] = filing_header(fs, i, cp, lc, ucr)
        f["o"]["headbox_tex"] = header_tex(f, f["header"])
        from tribonian import covers
        f["o"]["cover"] = covers.cover(f["kind"], f["stage"], f["side"])
    cp["covers"] = group_covers(fs, bool(cp["below"]))
    lc["covers"] = group_covers(fs)

    # ---- one PDF
    ops = []
    for o in below_ops:
        o["stage"] = "below"
        o["cover"] = "gray"                         # not a filing: the proposed neutral color, on the contents line only
        ops.append(o)
    for f in fs:
        if f["kind"] == "amicus" and not args.amici:
            continue
        o = f["o"]
        o["ctx"] = c.Ctx(f["abbr"], f["who"], 0)
        o["ctx"].links, o["ctx"].statutes = links, statutes
        o["kindname"] = "%s · %s%s" % (f["title"], c.long_date(f["date"]),
                                       " · supporting %ss" % f["side"] if f["kind"] == "amicus" and f["side"] in SIDE_NAME else "")
        o["byline"] = []
        o["byline_md"] = c.esc(f["text"], "md")              # the docket's words for it
        o["byline_tex"] = c.esc(f["text"], "tex")
        o["tree"] = c.tree_of(o, o["levels"])
        o["stage"] = f["stage"]
        ops.append(o)
    targets = {k: law_anchor(k) for k, _ in law_rows(lc)} if getattr(args, "law", True) else {}   # each provision's entry at the end
    for o in ops:                                # the decision below is read from HTML: mark its statute cites too
        for b in o.get("flat", []):
            c.mark_law(b[1])
    for n, o in enumerate(ops):                  # unique ids for bookmarks and footnote keys across the documents
        o["oi"] = o["ctx"].oi = n
        o["ctx"].lawtargets = targets
    cpl = coupling_parts(con, fs, cid) if getattr(args, "coupling", True) else []   # the appendix (--no-coupling: none)
    qp = qp_paragraphs(data)
    feed = data["feed"]
    title = "%s v. %s, No. %s (U.S.)" % (party(feed.get("PetitionerTitle")), party(feed.get("RespondentTitle")), num)
    meta = {"title": title, "name": "%s v. %s" % (party(feed.get("PetitionerTitle")), party(feed.get("RespondentTitle"))),
            "foot": "%s v. %s, No. %s" % (short_party(feed.get("PetitionerTitle")), short_party(feed.get("RespondentTitle")), num),
            "page": "1", "toc": True, "pretex": covers_defs() + docket_tex(data, qp) + "\\contentspage\n" + couple_tex(cp, names, fs, areas) + authorities_tex(cp, names) + law_tex(lc) + usc_tex(*uc) +
                                   (status_tex(cols, names, gl, set(cp["amici_only"])) if gl else ""),
            "stages": dict(STAGES), "doc_newpage": True,
            "posttex": (cases_cited_tex(con, below_ops, fs, args) if getattr(args, "cases", False) else "") +
                       (law_appendix_tex(lc, fs, args.appendix) if args.law else "") + coupling_appendix_tex(cpl),
            "srcline": ["No. %s (U.S.)" % num, "Supreme Court docket and filings (supremecourt.gov)",
                        "decision below: CourtListener cluster %s" % cid if cid else "", "retrieved " + data.get("retrieved", "")]}
    (c.ROOT / "build").mkdir(exist_ok=True)
    tex_path = c.ROOT / "build" / (slug + ".tex")
    tex_path.write_text(c.render_tex(meta, ops, args.font, args.style), encoding="utf-8")

    # ---- notes: one per filing, then the docket
    rel_pdf = (c.pdf_dir(ndir) / (slug + ".pdf")).relative_to(c.ROOT)
    for f in fs:
        o = f["o"]
        if "ctx" not in o:                       # an amicus brief left out of the PDF still gets its note
            o["ctx"] = c.Ctx(f["abbr"], f["who"], 0)
            o["ctx"].links, o["ctx"].statutes = links, statutes
            o["kindname"] = "%s · %s" % (f["title"], c.long_date(f["date"]))
            o["byline_md"], o["byline_tex"] = "", ""
            o["tree"] = c.tree_of(o, o["levels"])
        cite = "%s, %s, No. %s (U.S. filed %s)" % (f["who"], f["abbr"], num, c.long_date(f["date"]))
        head = c.yaml_head([("title", cite), ("aliases", ["%s %s" % (f["abbr"], num)]), ("type", c.Raw("supreme-court-filing")),
                            ("kind", c.Raw(f["kind"])), ("stage", c.Raw(f["stage"])), ("side", c.Raw(f["side"] or "none")),
                            ("filer", f["who"]), ("docket", num), ("docket_note", "[[%s]]" % slug), ("filed", c.Raw(f["date"])),
                            ("source", c.Raw(f["link"]["url"])), ("retrieved", c.Raw(data.get("retrieved", ""))),
                            ("cover", c.Raw(f["o"].get("cover", ""))), ("synthetic", False)]) + ["", "# %s" % c.esc(cite, "md"), "",
                "Docket: [[%s|No. %s]] · %s · [PDF](%s)" % (slug, num, c.esc(f["text"], "md"), f["link"]["url"]), ""]
        if f.get("header"):
            head += header_md(f, f["header"], statutes)
        tail = ["## Authorities", "", "*Reporter citations in this filing, resolved through the local database; ×n = mentions.*", ""]
        for k, n in f["cites"].most_common():
            tail.append("- %s ×%d" % (link_md(names, index, k), n))
        if f["miss"]:
            tail += ["", "Not resolved: " + ", ".join("%s ×%d" % (k, n) if n > 1 else k for k, n in f["miss"].most_common())]
        stat = f["laws"]["cites"]
        if stat or f["laws"]["named"]:
            tail += ["", "## Statutes and provisions cited", "",
                     "*Statutes, regulations and constitutional provisions in this filing (its appendix left out); ×n = citations.*", ""]
            for k, n in sorted(stat.items(), key=lambda kv: (-kv[1], lawcites.sort_key(kv[0]))):
                lab, sn = c.esc(lawcites.label(k), "md"), lawcites.note_name(k)
                tail.append("- %s%s" % ("[[%s|%s]]" % (sn, lab) if sn in statutes else lab, " ×%d" % n if n > 1 else ""))
            if f["laws"]["named"]:
                tail.append("- By name: " + "; ".join("%s ×%d" % (c.esc(lawcites.label(k), "md"), n)
                                                      for k, n in f["laws"]["named"].most_common()))
            if f["laws"].get("unresolved"):
                tail.append("- Not resolved (a bare section with no code it plainly belongs to): " + ", ".join(
                    "%s ×%d" % (c.esc(k, "md"), n) if n > 1 else c.esc(k, "md") for k, n in f["laws"]["unresolved"].most_common()))
        md = c.render_md(None, [o], "\n".join(tail) + "\n", head=head)
        (ndir / (f["slug"] + ".md")).write_text(md, encoding="utf-8")

    L = c.yaml_head([("title", title), ("aliases", ["No. %s" % num, meta["name"]]), ("type", c.Raw("supreme-court-docket")),
                     ("status", c.Raw("pending")), ("docket", num), ("granted", c.Raw(data.get("granted") or "")),
                     ("argued", c.Raw(data.get("argued") or "")), ("decision_below", c.Raw(cid or "")), ("source", c.Raw(data["source"])),
                     ("retrieved", c.Raw(data.get("retrieved", ""))), ("synthetic", False)]) + ["", "# %s" % c.esc(title, "md"), "",
         "%s, No. %s%s · %s%s" % (c.esc(feed.get("LowerCourt", ""), "md"), (feed.get("LowerCourtCaseNumbers") or "").strip("() "),
                                 ", decided %s" % feed["LowerCourtDecision"] if feed.get("LowerCourtDecision") else "",
                                 "an application" if "A" in num else "cert. granted %s" % (c.long_date(data.get("granted")) or "–"),
                                 " · argued %s" % c.long_date(data["argued"]) if data.get("argued") else ""), "",
         "PDF: `%s`" % rel_pdf, ""]
    if qp:
        L += ["## Questions presented", ""] + [c.esc(p, "md") + "\n" for p in qp]
    if below_where and not cid:
        L += ["## Decision below", "", "- %s, No. %s, decided %s: not in CourtListener; the PDF prints it as reproduced in %s" % (
            c.esc(feed.get("LowerCourt", ""), "md"), (feed.get("LowerCourtCaseNumbers") or "").strip("() "),
            feed.get("LowerCourtDecision", ""), below_where), ""]
    if cid:
        L += ["## Decision below", "", "- %s" % link_md(names, index, cid, 90) if str(cid) in index else
              "- %s — no note yet (`tribonian scotus build %s --depth 1`, or `tribonian map get --cluster %s`)" % (
                  c.esc(below_meta["title"] if below_meta else "cluster %s" % cid, "md"), num, cid), ""]
    L += ["## Filings", ""]
    for stage, label in STAGES[1:]:
        mine = [f for f in fs if f["stage"] == stage]
        if mine:
            L += ["### %s" % label, ""]
            L += ["- [[%s|%s]] — %s, %s%s" % (f["slug"], c.esc(f["abbr"], "md"), c.esc(f["who"], "md"), f["date"],
                                              " · supporting %ss" % f["side"] if f["kind"] == "amicus" and f["side"] else "") for f in mine]
            L.append("")
    L += couple_md(cp, names, index, fs, areas)
    L += law_md(lc, statutes)
    L += usc_md(uc[0], uc[1], uc[2], statutes)
    L += law_appendix_md(lc, fs, statutes)
    L += coupling_appendix_md(cpl, names, index)
    if gl:
        L += status_md(cols, names, index, gl, set(cp["amici_only"]))
    L += ["## Proceedings and orders", ""]
    for e in data["entries"]:
        docs = " ".join("[%s](%s)" % (c.esc(l["desc"], "md"), l["url"]) for l in e["links"] if l.get("url") and not SKIP_LINK.search(l["desc"]))
        L.append("- %s — %s%s" % (e["date"], c.esc(e["text"], "md"), " · " + docs if docs else ""))
    from tribonian import citemarks                 # the PDF is rendered above: its cites not resolved are registered
    L += [""] + citemarks.section_md(lambda t: c.esc(t, "md"))
    (ndir / (slug + ".md")).write_text("\n".join(L) + "\n", encoding="utf-8")
    print("wrote %s (+ %d filing notes)" % ((ndir / (slug + ".md")).relative_to(c.ROOT), len(fs)))
    print("wrote %s" % tex_path.relative_to(c.ROOT))
    if not args.no_pdf:
        pdf = c.run_pdflatex(tex_path, c.pdf_dir(ndir))
        if pdf:
            print("wrote %s" % pdf.relative_to(c.ROOT))
    c.unmapped_note()
    for o in ops:
        print("  %-14s %-34s %s" % (o.get("stage", ""), (o["ctx"].who + " " + (o["ctx"].reporter if o.get("stage") != "below" else ""))[:34], o.get("summary", "")))
    print("  authorities: %d cases cited, %d by both parties (%d by both sides with amici), %d by amici only, %d unresolved citations" % (
        len(allc - cp["below"]), len(cp["contested"]), cp["sides_both"], len(cp["amici_only"]), sum(len(f["miss"]) for f in fs)))
    print("  statutes: %d provisions cited, %d bare section cites not resolved (listed in each filing's note)" % (
        len(set(lc["P"]) | set(lc["R"])), sum(sum(f["laws"].get("unresolved", {}).values()) for f in fs)))
    for w in warnings:
        print("  note:", w)
    if missing:
        print_missing(missing, args, "tribonian scotus build %s" % args.number)
    return data, fs, cp, cid


def print_missing(missing, args, rebuild):
    """The cited law with no local text: the cites no fetch can get, each with its reason, then every fetch
    command once (flush left, to copy as a block), with the rebuild that fetches them all."""
    fetch, other = {}, []
    for k, hint in missing:
        if hint and hint.startswith("tribonian "):
            fetch.setdefault(hint, []).append(lawcites.label(k))
        else:
            other.append((k, hint))
    tried = getattr(args, "fetch", False) or getattr(args, "fetch_state_law", False)
    print("  cited law not stored locally: %d cites%s" % (len(missing), " (fetched what could be)" if tried else ""))
    for k, hint in other:
        print("    %-34s %s" % (lawcites.label(k), hint or "no reader yet"))
    if fetch:
        print("  %d fetch commands get the other %d (or rebuild with --fetch --fetch-state-law):"
              % (len(fetch), sum(len(v) for v in fetch.values())))
        print("%s --fetch --fetch-state-law" % rebuild)
        for cmd in sorted(fetch):
            print(cmd)




def crawl(args, data, fs, cid):
    """--depth: case notes for the decision below and every case the filings cite (step 1), then what
    those cite (step 2, ...). Full text for steps up to --text, stubs beyond; the same files and notes
    casemap.py map writes, so tribonian build builds their PDFs."""
    from tribonian import casemap
    con, done = casemap.open_db()
    index = c.load_index()
    level = {}
    for k in ([cid] if cid else []) + [k for f in fs for k, _ in f["cites"].most_common()]:
        level.setdefault(int(k), 1)
    print("depth 1: %d cases (the decision below and the filings' authorities)" % len(level))
    frontier = list(level)
    for d in range(2, args.depth + 1):
        nxt = []
        for k in frontier:
            for k2 in (casemap.db_case(con, k, False) or {}).get("cites", {}):
                if int(k2) not in level:
                    level[int(k2)] = d
                    nxt.append(int(k2))
        print("depth %d: %d new cases (%d so far)" % (d, len(nxt), len(level)))
        if len(level) > args.max:
            sys.exit("%d cases is over --max %d. Lower --depth, or raise --max if you mean it." % (len(level), args.max))
        frontier = nxt
    for k, d in sorted(level.items(), key=lambda kv: kv[1]):
        ent = index.get(str(k), {})
        want_text = d <= args.text
        have_api_copy = ent.get("full") and (c.CASES / ent["full"]).exists()
        if have_api_copy and want_text:
            continue
        data_k = casemap.db_case(con, k, want_text or bool(ent.get("full")))
        if data_k is None:
            level[k] = None
            continue
        if have_api_copy:                          # keep the fetched file; just record what it cites
            old = json.loads((c.CASES / ent["full"]).read_text(encoding="utf-8"))
            old["cites"] = data_k["cites"]
            (c.CASES / ent["full"]).write_text(json.dumps(old, indent=1, ensure_ascii=False), encoding="utf-8")
        else:
            casemap.save_case(data_k, index, want_text)
    c.save_index(index)
    kinds = Counter(c.write_note(k, index) for k, d in level.items() if d is not None and str(k) in index)
    print("wrote %d case notes in md-cases/: %s" % (sum(kinds.values()), ", ".join("%d %s" % (n, k) for k, n in kinds.items())))
    print("their PDFs: tribonian build   (then rerun tribonian scotus build %s so its notes link to them)" % data["number"])


def swatches_cmd(args):
    """The cover colors as the header boxes will show them, one box each, with black text, on the tablet's page size.
    Copy to the reMarkable (tribonian sync-remarkable) and judge them there: the screen mutes color."""
    from tribonian import covers
    from tribonian.render import PREAMBLE, RULES
    boxes = []
    for name, role in covers.ROLES:
        label, fill, edge = covers.COLORS[name]
        boxes.append("\\begin{tcolorbox}[enhanced, colback=cover-%s, colframe=cover-%s-edge, boxrule=%s, arc=1.5pt, "
                     "left=5pt, right=5pt, top=3pt, bottom=3pt]\n\\textbf{%s} \\hfill {\\footnotesize\\ttfamily %s / %s}\\par\n"
                     "{\\small %s. Cites 30 cases (114 mentions); closest to Pet'rs Br. (35\\%%).}\n\\end{tcolorbox}\\vspace{2pt}\n"
                     % (name, name, "0.8pt" if name == "white" else "0.4pt", c.esc(label.capitalize(), "tex"), fill, edge, c.esc(role, "tex")))
    pre = (PREAMBLE.replace("__FONTPKG__", args.font).replace("__RULES__", RULES["boxes"])
           .replace("__DOCTITLE__", "Cover colors").replace("__DOCHEAD__", "Cover colors (Rule 33.1(g)) on this screen")
           .replace("__SRCLINE__", "tribonian scotus swatches; the table is src/tribonian/covers.py"))
    tex = pre + covers.tex_defs() + "".join(boxes) + "\n\\end{document}\n"
    (c.ROOT / "build").mkdir(exist_ok=True)
    path = c.ROOT / "build" / "cover-swatches.tex"
    path.write_text(tex, encoding="utf-8")
    pdf = c.run_pdflatex(path, c.ROOT / "pdf")
    print("wrote %s" % (pdf.relative_to(c.ROOT) if pdf else path.relative_to(c.ROOT)))


def build_cmd(args):
    data, fs, cp, cid = build(args)
    if args.depth > 0:
        crawl(args, data, fs, cid)


# ================================================================ recent activity
# What the Court has done lately, from its own public pages (no API, no language model):
#   decided  - the slip-opinion tables, /opinions/slipopinion/<YY>, one per term (HTML)
#   granted  - the Granted & Noted lists, /orders/<YY>grantednotedlist.pdf (cases granted
#              review for argument in that term, with the date granted and argued)
#   orders   - the order lists and miscellaneous orders linked from
#              /orders/ordersofthecourt/<YY> (PDFs): grants, summary dispositions, denials and
#              orders in pending cases, each docket line under its section heading
# There is no public list of every pending petition for certiorari: a petition shows up here
# only once the Court acts on it. Term YY = October Term 20YY, which starts in October.
# Order and list PDFs are kept in cases/scotus/_recent/ (a dated order list never changes; the
# Granted & Noted lists do, so they are fetched again every run).

RECENT_FILE = SCOTUS / "_recent.json"
RECENT_DIR = SCOTUS / "_recent"
RECENT_DAYS = 365
DOCKET_RE = r"\d{2}-\d{1,5}|\d{2}A\d{1,4}|\d{1,3},?\s+ORIG\.?|\d{2}O\d{1,4}"
TAG_RE = re.compile(r"<[^>]+>")
TERM_END_MONTH = 10            # a term is named for the year its October starts


def term_of(day):
    """date -> the October Term it falls in, as two digits ('25' for Oct 2025 - Sep 2026)."""
    y = day.year if day.month >= TERM_END_MONTH else day.year - 1
    return "%02d" % (y % 100)


def us_date(s):
    """'6/30/26', '06/30/2026' -> '2026-06-30'; '' if it isn't one."""
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})\b", s or "")
    if not m:
        return ""
    y = int(m.group(3))
    y = y + 2000 if y < 100 else y
    try:
        return date(y, int(m.group(1)), int(m.group(2))).isoformat()
    except ValueError:
        return ""


def cell_text(html):
    """Inner HTML of a table cell -> its text, entities decoded, spaces collapsed."""
    import html as h
    return " ".join(h.unescape(TAG_RE.sub(" ", html)).split())


def first_docket(s):
    """The first docket number in a string, normalized ('25-579', '25A374', '22O141'); '' if none."""
    m = re.search(DOCKET_RE, s or "")
    if not m:
        return ""
    d = m.group(0)
    o = re.match(r"(\d+),?\s+ORIG", d)
    return "%s Orig." % o.group(1) if o else d


def parse_slipopinions(html, base, term):
    """A slip-opinion page -> [{date, docket, dockets, name, pdf, justice, citation, term}].
    Every <tr> of every table is read the same way, by what its cells look like rather than by
    column position (the Court adds and drops columns, e.g. 'Revised'): the date is the first cell
    shaped like M/D/YY, the docket the first cell holding a docket number, the name and PDF the
    first link to an opinion PDF that is not a revision ('_diff_'), the citation the last cell."""
    out, seen = [], set()
    for row in re.findall(r"(?is)<tr\b.*?</tr>", html):
        cells = re.findall(r"(?is)<td\b[^>]*>(.*?)</td>", row)
        if len(cells) < 4:
            continue
        texts = [cell_text(x) for x in cells]
        day = next((us_date(t) for t in texts if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2,4}", t)), "")
        dk_cell = next((t for t in texts if re.fullmatch(r"(?:%s)(?:\s*[,&]\s*(?:%s))*" % (DOCKET_RE, DOCKET_RE), t)), "")
        link = None
        for href, inner in re.findall(r"""(?is)<a\b[^>]*href\s*=\s*["']([^"']+)["'][^>]*>(.*?)</a>""", row):
            if re.search(r"(?i)\.pdf\b", href) and "_diff_" not in href:
                link = (urllib.parse.urljoin(base, href.strip()), cell_text(inner))
                break
        if not (day and dk_cell and link):
            continue
        dockets = [first_docket(x) for x in re.split(r"\s*[,&]\s*", dk_cell)]
        key = (day, dockets[0], link[1])
        if key in seen:
            continue
        seen.add(key)
        just = next((t for t in texts if re.fullmatch(r"[A-Z]{1,3}", t)), "")
        out.append({"date": day, "docket": dockets[0], "dockets": dockets, "name": link[1], "pdf": link[0],
                    "justice": just, "citation": texts[-1] if texts[-1] != link[1] else "", "term": term})
    return out


def parse_granted(text, url, term):
    """pdftotext -layout of a Granted & Noted list -> [{docket, name, court, granted, argued, term, list}].
    An entry starts at a docket number at the left margin ('25-459 CFX SALAZAR V. PARAMOUNT GLOBAL';
    CFX/CSX/... is the Clerk's case-type code, dropped). Consolidated cases list each docket with
    ')' and a numbered name ('25-238)' / '1 CFX VIRAMONTES V. COOK COUNTY'), then one
    'Court: ... Granted: 6/30/26' line and maybe 'Argument Date: 12/2/26' for the whole group."""
    out, group, pending = [], [], []      # pending: docket numbers alone on a line, names to follow

    def entry(dk, rest):
        rest = re.sub(r"^\d\s+", "", rest.strip())
        rest = re.sub(r"^(?:C[A-Z]{2}|CA)\s+", "", rest)
        group.append({"docket": dk, "name": rest, "court": "", "granted": "", "argued": "", "term": term, "list": url})

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = re.match(r"^(%s)\)?\s*(.*)$" % DOCKET_RE, line)
        if m:
            if group and group[-1]["granted"]:      # a new entry after the last one's Granted: line
                out.extend(group)
                group.clear()
            rest = m.group(2).strip()
            if not rest or re.fullmatch(r"\d", rest):
                pending.append(first_docket(m.group(1)))
            else:
                entry(first_docket(m.group(1)), rest)
            continue
        n = re.match(r"^\d\s+(.+)$", line)
        if n and pending:
            entry(pending.pop(0), n.group(1))
            continue
        g = re.search(r"(?i)\bGranted:\s*(\S+)", line)
        cm = re.search(r"(?i)\bCourt:\s*(.+?)(?:\s+Granted:|$)", line)
        a = re.search(r"(?i)\bArgument Date:\s*(\S+)", line)
        for e in group:
            if g:
                e["granted"] = us_date(g.group(1))
            if cm and not e["court"]:
                e["court"] = cm.group(1).strip()
            if a:
                e["argued"] = us_date(a.group(1))
    out.extend(group)
    return out


SECTION_RE = re.compile(r"^[A-Z][A-Z ,'\-–—()/.]{6,}$")
ORDER_KINDS = [                       # section heading or order text -> kind, first match wins
    (r"CERTIORARI\s+GRANTED|certiorari (?:is|are) granted|probable jurisdiction (?:is )?noted", "granted"),
    (r"SUMMARY DISPOSITION|judgment is vacated, and the case is remanded|GRANTED, VACATED", "gvr"),
    (r"REHEARINGS?\s+DENIED|rehearing is denied", "rehearing denied"),
    (r"CERTIORARI\s+DENIED|certiorari (?:is|are) denied", "denied"),
    (r"(MANDAMUS|PROHIBITION|HABEAS CORPUS)\s+DENIED", "denied"),
    (r"ATTORNEY DISCIPLINE", "discipline"),
    (r"ORDERS? IN PENDING CASES?", "pending"),
]


def order_kind(section, text):
    for pat, kind in ORDER_KINDS:
        if re.search(pat, section or ""):
            return kind
    for pat, kind in ORDER_KINDS:
        if re.search(pat, text or "", re.I):
            return kind
    return "order"


def parse_orders(text, day, url, label):
    """pdftotext -layout of an order list or miscellaneous order -> [{date, docket, name, section,
    kind, text, url, list}]. Docket lines ('25-579   DEPT. OF AIR FORCE, ET AL. V. GUAHAN, PRUTEHI')
    sit under all-caps section headings (CERTIORARI GRANTED, CERTIORARI DENIED, ORDERS IN PENDING
    CASES...); the indented prose after a run of docket lines is the order for all of them."""
    out, section, run, prose = [], "", [], []

    def close():
        t = " ".join(" ".join(prose).split())
        listed = order_kind(section, "") in ("denied", "rehearing denied")
        for i, e in enumerate(run):
            # under a list of denials, prose (a dissent, a granted motion) belongs to the line just
            # above it, not to every docket since the last prose; elsewhere one order covers the run
            mine = t if not listed or i == len(run) - 1 else ""
            e["text"] = mine[:600]
            e["kind"] = order_kind(section, mine)
            out.append(e)
        run.clear()
        prose.clear()

    for raw in text.splitlines():
        line = raw.strip()
        if not line or re.fullmatch(r"\d{1,3}", line) or line.startswith("(ORDER LIST"):
            continue
        m = re.match(r"^(%s)\s{2,}(\S.*)$" % DOCKET_RE, line) or re.match(r"^(%s)\s+([A-Z0-9].*\bV\.\s.*|IN RE\b.*)$" % DOCKET_RE, line)
        if m:
            if prose:
                close()
            run.append({"date": day, "docket": first_docket(m.group(1)), "name": " ".join(m.group(2).split()),
                        "section": section, "url": url, "list": label})
            continue
        if SECTION_RE.match(line) and not re.search(r"\bV\.\s", line) and not re.match(r"(?i)^(MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY)\b", line):
            if run or prose:
                close()
            section = " ".join(line.split())
            continue
        if run:
            prose.append(line)
    close()
    return out


def orders_page(html, base):
    """/orders/ordersofthecourt/<YY> -> [(date, label, pdf url)]: every link to a PDF under
    courtorders/, its label (Order List, Miscellaneous Order...) and the M/D/YY date before it."""
    out = []
    for m in re.finditer(r"""(?is)(\d{1,2}/\d{1,2}/\d{2,4})(?:(?!\d{1,2}/\d{1,2}/\d{2}).){0,400}?<a\b[^>]*href\s*=\s*["']([^"']*courtorders/[^"']+\.pdf)["'][^>]*>(.*?)</a>""", html):
        out.append((us_date(m.group(1)), cell_text(m.group(3)), urllib.parse.urljoin(base, m.group(2).strip())))
    return out


def pdf_text(url, keep=True):
    """A PDF from the Court -> its pdftotext -layout text, or None. Kept in cases/scotus/_recent/
    (keep=False: fetched again, for lists that change)."""
    RECENT_DIR.mkdir(parents=True, exist_ok=True)
    out = RECENT_DIR / re.sub(r"[^\w.\-]+", "_", Path(urllib.parse.urlparse(url).path).name)
    if not keep or not out.exists() or out.stat().st_size == 0:
        if get(url, out) is None:
            return None
    t = subprocess.run(["pdftotext", "-layout", str(out), "-"], capture_output=True, timeout=300)
    return t.stdout.decode("utf-8", errors="replace") if t.returncode == 0 else None


def recent(args):
    """Fetch and parse the Court's recent activity -> cases/scotus/_recent.json (atomic write)."""
    import os
    from datetime import timedelta
    today = date.today()
    since = (today - timedelta(days=args.days)).isoformat()
    terms = sorted({term_of(today - timedelta(days=args.days)), term_of(today)})
    errors, sources = [], []

    def page(url):
        sources.append(url)
        raw = get(url)
        if raw is None:
            errors.append("could not read %s" % url)
        return raw.decode("utf-8", errors="replace") if raw else ""

    decided = []
    for t in terms:
        url = SITE + "opinions/slipopinion/%s" % t
        decided += parse_slipopinions(page(url), url, t)
    decided = sorted((d for d in decided if d["date"] >= since), key=lambda d: d["date"], reverse=True)
    print("decided: %d opinions since %s (terms %s)" % (len(decided), since, ", ".join(terms)))

    granted = []
    for t in sorted(set(terms) | {"%02d" % ((int(terms[-1]) + 1) % 100)}):
        url = SITE + "orders/%sgrantednotedlist.pdf" % t
        sources.append(url)
        text = pdf_text(url, keep=False)
        if text is None:
            if t != terms[-1] and t in terms:
                errors.append("could not read %s" % url)
            continue                    # next term's list exists only once the Court grants for it
        granted += parse_granted(text, url, t)
    by_docket = {}
    for d in decided:
        for k in d["dockets"]:
            by_docket.setdefault(k, d)
    for g in granted:
        d = by_docket.get(g["docket"])
        g["decided"] = d["date"] if d else ""
    print("granted: %d cases on the Granted & Noted lists, %d not yet decided" % (len(granted), sum(not g["decided"] for g in granted)))

    orders = []
    for t in terms:
        url = SITE + "orders/ordersofthecourt/%s" % t
        for day, label, pdf in orders_page(page(url), url):
            if not day or day < since:
                continue
            text = pdf_text(pdf)
            if text is None:
                errors.append("could not read %s" % pdf)
                continue
            orders += parse_orders(text, day, pdf, label)
    orders.sort(key=lambda o: o["date"], reverse=True)
    kinds = Counter(o["kind"] for o in orders)
    print("orders: %d docket lines since %s (%s)" % (len(orders), since, ", ".join("%d %s" % (n, k) for k, n in kinds.most_common())))

    have = {p.stem for p in SCOTUS.glob("*.json") if not p.stem.startswith("_")}
    data = {"retrieved": datetime.now().isoformat(timespec="seconds"), "since": since, "terms": terms,
            "sources": sources, "errors": errors, "fetched": sorted(have),
            "decided": decided, "granted": granted, "orders": orders}
    for e in errors:
        print("  ! " + e)
    if args.json:
        print(json.dumps(data, indent=1, ensure_ascii=False))
    if not (decided or granted or orders):
        sys.exit("nothing read (no network?); %s left as it was" % RECENT_FILE.relative_to(c.ROOT))
    SCOTUS.mkdir(parents=True, exist_ok=True)
    tmp = RECENT_FILE.with_suffix(".%d.tmp" % os.getpid())
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, RECENT_FILE)       # atomic: the GUI may be reading it
    print("saved %s" % RECENT_FILE.relative_to(c.ROOT))


# ================================================================ main

def _extract_one(pdf):
    try:
        return pdf, extract.extract(pdf)[1], None
    except Exception as e:                      # one bad PDF is a line in the report, not a stopped run
        return pdf, None, repr(e)[:200]


def extract_cmd(args):
    """Every filed PDF of the dockets -> extracted/ (extract.py); the docket file points at the new text, and
    the pdftotext text fetch used to write beside each PDF is removed (the PDF is the only input kept)."""
    import multiprocessing as mp
    nums = [norm_number(n) for n in args.numbers] or sorted(
        p.stem for p in SCOTUS.glob("*.json") if not p.stem.startswith("_"))
    dockets, jobs = [], []
    for num in nums:
        if not case_file(num).exists():
            print("no %s: run tribonian scotus fetch %s first" % (case_file(num).relative_to(c.ROOT), num))
            continue
        data = json.loads(case_file(num).read_text(encoding="utf-8"))
        links = ([data["qp"]] if data.get("qp") else []) + [l for e in data.get("entries", []) for l in e.get("links", [])]
        links = [l for l in links if l.get("pdf") and (c.ROOT / l["pdf"]).exists()]
        dockets.append((num, data, links))
        jobs += [c.ROOT / l["pdf"] for l in links if not args.stale or extract.stale(c.ROOT / l["pdf"])]
    jobs = sorted(set(jobs))
    print("%d PDFs in %d dockets, %d workers" % (len(jobs), len(dockets), args.j), flush=True)
    done, failed, notes, marked = {}, [], 0, 0
    with mp.Pool(max(1, args.j)) as pool:
        for i, (pdf, summ, err) in enumerate(pool.imap_unordered(_extract_one, jobs), 1):
            rel = pdf.relative_to(SCOTUS)
            if err:
                failed.append((rel, err))
                print("%4d/%d  failed  %s: %s" % (i, len(jobs), rel, err), flush=True)
                continue
            done[pdf] = summ
            notes, marked = notes + summ["notes"], marked + summ["marked"]
            print("%4d/%d  %3d notes, %3d marks%s  %s" % (i, len(jobs), summ["notes"], summ["marked"],
                  ", %d pages unread" % summ["unread_pages"] if summ["unread_pages"] else "", rel), flush=True)
    removed = 0
    for num, data, links in dockets:
        for l in links:
            pdf = c.ROOT / l["pdf"]
            txt, _ = extract.out_paths(pdf)
            if not txt.exists():
                continue
            l["txt"] = str(txt.relative_to(c.ROOT))
            l["chars"] = len(extract.plain(txt.read_text(encoding="utf-8", errors="replace")).strip())
            old = pdf.with_suffix(".txt")
            if old.exists():
                old.unlink()
                removed += 1
        case_file(num).write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    print("extracted %d PDFs (%d notes, %d of them with their mark found), %d failed; removed %d old .txt files"
          % (len(done), notes, marked, len(failed), removed))
    for rel, err in failed:
        print("  failed: %s: %s" % (rel, err))


def _trace_one(job):
    """One filing -> (its path under cases/scotus, {(decision, rule): n}, [hits]), read as the build reads it."""
    from tribonian import trace
    import contextlib, io
    rel, pdf = job
    link = {"pdf": str(pdf.relative_to(c.ROOT))}
    text = brief_text(link)
    if not text.strip():
        return rel, {}, [], "no text"
    try:
        with trace.collect() as (counts, hits), contextlib.redirect_stdout(io.StringIO()):
            read_brief(text, {"title": "", "who": "", "abbr": ""}, 0, lambda w: None)
    except Exception as e:
        return rel, {}, [], repr(e)[:150]
    meta = extract.out_paths(pdf)[1]
    if meta.exists():                            # the extractor's own rules, counted when it ran
        for k, n in json.loads(meta.read_text(encoding="utf-8")).get("rules", {}).items():
            d, r = k.split("/", 1)
            counts["extract-" + d, r] += n
    return rel, dict(counts), hits, None


def trace_cmd(args):
    """Read every extracted filing as the build does, with each parsing decision's rule recorded ->
    build/trace/rules.tsv (per rule: times, filings, share of its decision), hits.tsv (each recorded decision
    with its line), and a summary. Changes nothing."""
    import multiprocessing as mp
    nums = [norm_number(n) for n in args.numbers] or sorted(
        p.stem for p in SCOTUS.glob("*.json") if not p.stem.startswith("_"))
    jobs = []
    for num in nums:
        if case_file(num).exists():
            data = json.loads(case_file(num).read_text(encoding="utf-8"))
            for l in ([data["qp"]] if data.get("qp") else []) + [l for e in data.get("entries", []) for l in e.get("links", [])]:
                if l.get("pdf") and (c.ROOT / l["pdf"]).exists():
                    pdf = c.ROOT / l["pdf"]
                    jobs.append((str(pdf.relative_to(SCOTUS).with_suffix("")), pdf))
    jobs = sorted(set(jobs))
    out = c.ROOT / "build" / "trace"
    out.mkdir(parents=True, exist_ok=True)
    total, where, failed = Counter(), {}, []
    print("%d filings, %d workers" % (len(jobs), args.j), flush=True)
    with open(out / "hits.tsv", "w", encoding="utf-8") as fh, mp.Pool(max(1, args.j)) as pool:
        fh.write("filing\tdecision\trule\tpage\tline\tline before\n")
        for i, (rel, counts, hits, err) in enumerate(pool.imap_unordered(_trace_one, jobs), 1):
            if err:
                failed.append((rel, err))
                continue
            for k, n in counts.items():
                total[k] += n
                where.setdefault(k, set()).add(rel)
            for d, r, pg, t, b in hits:
                fh.write("\t".join(str(v).replace("\t", " ") for v in (rel, d, r, "" if pg is None else pg + 1, t, b)) + "\n")
            if i % 50 == 0:
                print("  %d/%d" % (i, len(jobs)), flush=True)
    per = Counter()
    for (d, r), n in total.items():
        per[d] += n
    rows = sorted(total.items(), key=lambda kv: (kv[0][0], -kv[1]))
    with open(out / "rules.tsv", "w", encoding="utf-8") as fh:
        fh.write("decision\trule\ttimes\tfilings\tshare\n")
        for (d, r), n in rows:
            fh.write("%s\t%s\t%d\t%d\t%.4f\n" % (d, r, n, len(where[(d, r)]), n / per[d]))
    print("\n%-17s %-48s %8s %8s %7s" % ("decision", "rule", "times", "filings", "share"))
    prev = None
    for (d, r), n in rows:
        print("%-17s %-48s %8d %8d %6.1f%%" % (d if d != prev else "", r, n, len(where[(d, r)]), 100 * n / per[d]))
        prev = d
    print("\nwrote build/trace/rules.tsv and build/trace/hits.tsv (%d filings, %d failed)" % (len(jobs) - len(failed), len(failed)))
    for rel, err in failed[:10]:
        print("  failed: %s: %s" % (rel, err))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="the Court's docket and filed PDFs -> cases/scotus/")
    f.add_argument("number", help="docket number or application, e.g. 25-579, 26A476")
    f.set_defaults(func=fetch)
    b = sub.add_parser("build", help="one PDF, a docket note, a note per filing, the authorities they share")
    b.add_argument("number", help="docket number or application, e.g. 25-579, 26A476")
    b.add_argument("--amici", action="store_true", help="put the amicus briefs in the PDF too (their notes are always written)")
    b.add_argument("--appendix", action="store_true", help="keep appendices (the petition's repeats the decision below)")
    b.add_argument("--depth", type=int, default=0, help="also write case notes for the decision below and the cited cases (1), "
                   "and what those cite (2, ...)")
    b.add_argument("--text", type=int, default=1, help="with --depth: steps that get full text (default 1); stubs beyond")
    b.add_argument("--max", type=int, default=3000, help="with --depth: stop if it would write more notes than this")
    b.add_argument("--no-goodlaw", dest="goodlaw", action="store_false",
                   help="skip the good-law check of every cited case (on by default; slow the first time, cached after)")
    b.add_argument("--font", default="XCharter", help="LaTeX font package (default XCharter)")
    b.add_argument("--style", default="boxes", choices=["boxes", "rails"])
    b.add_argument("--no-pdf", action="store_true", help="skip pdflatex")
    b.add_argument("--fetch-state-law", dest="fetch_state_law", action="store_true",
                   help="download and build the cited state law that is not local (each code's item: a title or chapter)")
    b.add_argument("--fetch", action="store_true", help="download the text of cited federal law that is not local "
                   "(C.F.R. titles, the U.S. Constitution); a refusal or a dropped connection is reported and the build goes on")
    b.add_argument("--no-law", dest="law", action="store_false", help="leave out The Law Cited (the cited provisions’ text at the end of the PDF) and fetch nothing; the note keeps its list")
    b.add_argument("--coupling", action=argparse.BooleanOptionalAction, default=True,
                   help="appendix: the decided cases that cite the most of the same cases as each side's filings and as "
                        "the decision below (default; needs tribonian cocite prep; --no-coupling leaves it out)")
    b.add_argument("--no-cite-audit", dest="cite_audit", action="store_false",
                   help="leave out the closing cite audit: Citing issues, Cites not resolved and How cites were scored, in the PDF and the note; the tints stay")
    b.add_argument("--cases", action="store_true", help="end the PDF with The Cases Cited: each cited case once, with its "
                   "reporter summary or syllabus, else how later courts describe it")
    b.set_defaults(func=build_cmd)
    sw = sub.add_parser("swatches", help="one page of the cover colors, to check the tints on the tablet -> pdf/cover-swatches.pdf")
    sw.add_argument("--font", default="XCharter")
    sw.set_defaults(func=swatches_cmd)
    bw = sub.add_parser("below", help="fetch the docket of the case below from RECAP (federal courts of appeals)")
    bw.add_argument("number", help="docket number or application, e.g. 26A476")
    bw.set_defaults(func=below_cmd)
    x = sub.add_parser("extract", help="each filed PDF -> <docket>/extracted/: its text, footnotes found from the PDF's "
                       "type (redo after extract.py changes; fetch runs it for new PDFs)")
    x.add_argument("numbers", nargs="*", help="docket numbers (default: every fetched docket)")
    x.add_argument("--stale", action="store_true", help="only PDFs whose extracted files are missing or older than "
                   "the PDF or the extractor")
    x.add_argument("-j", type=int, default=2, help="worker processes (default 2)")
    x.set_defaults(func=extract_cmd)
    t = sub.add_parser("trace", help="which named rule made each parsing decision (paragraphs, footnotes, marks), "
                       "totalled over the filings -> build/trace/")
    t.add_argument("numbers", nargs="*", help="docket numbers (default: every fetched docket)")
    t.add_argument("-j", type=int, default=2, help="worker processes (default 2)")
    t.set_defaults(func=trace_cmd)
    r = sub.add_parser("recent", help="the Court's recent opinions, grants and orders -> cases/scotus/_recent.json")
    r.add_argument("--json", action="store_true", help="also print the result as JSON")
    r.add_argument("--days", type=int, default=RECENT_DAYS, help="how far back (default %d)" % RECENT_DAYS)
    r.set_defaults(func=recent)
    args = ap.parse_args()
    from tribonian import citemarks
    citemarks.audit(getattr(args, "cite_audit", True))
    args.func(args)


if __name__ == "__main__":
    main()
