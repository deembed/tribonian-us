"""citescore.py -- which case (or law) a cite is, decided by points, and the PDF part that shows the points.

Every candidate a cite could be gets one line per piece of evidence for or against it, each worth signed points
(POINTS, fixed here). A candidate's score is the sum of its lines. The best candidate is the cite's when its score
reaches THRESHOLD and it leads the next candidate by MARGIN or more; else the cite is red, with the reason: "two
candidates within N points" or "best scores N". A clear winner is still red when the cite is wrong for it: its pin
page is outside it, or its own citation in this reporter is another (pink when that one is a keystroke away).
Citation count adds no points: it only orders candidates whose scores tie.

The lines are the audit. Every cite whose result is not plain (not green, or green over other candidates, or with a
line against it, or with merged copies of a case) is listed at the end of the PDF, "How cites were scored", with
each candidate's lines and score (section_tex). One document at a time per process: reset() at its start.
"""
import re

# key -> (points, line); a line may take arguments (%s). Positive: for the candidate; negative: against it.
POINTS = {
    # where a candidate came from
    "exact":       (5, "the citation is its own: %s"),
    "linked":      (5, "CourtListener links the cite to it"),
    "online":      (5, "the citation is its own on CourtListener online, not in the local data: %s"),
    "keystroke":   (2, "a citation one keystroke away is its own: %s"),
    "parallel":    (2, "before 1880, in a series numbered two ways: %s"),
    "earlier":     (5, "the same cite was found earlier in this build"),
    "by_name":     (0, "found by its name and date"),
    "docket":      (5, "the docket number written is its docket's"),
    "below":       (5, "the text says it is the decision below"),
    "named_vol":   (4, "the name written next to the pin is its name, in this volume"),
    "in_doc":      (4, "cited in full earlier in this document, in this volume"),
    "law_local":   (5, "its text is here"),
    "docket_here": (5, "%s"),
    # evidence on any candidate
    "name_both":   (3, "the name written fits both parties"),
    "name_all":    (3, "the name written fits it"),
    "name_one":    (1, "the name written fits one party of two"),
    "name_none":   (-6, "the name written fits neither party: it is %s"),
    "year":        (2, "the year written is its year (%s)"),
    "year_near":   (0, "the year written is %s; it was filed in %s"),
    "year_off":    (-2, "the year written is %s; it was filed in %s"),
    "court":       (1, "the court written is its court"),
    "court_off":   (-3, "the court written is not its court (%s)"),
    "reporter_off": (-3, "%s does not print its court's decisions"),
    "volume_off":  (-3, "filed %s: outside the dates of %s %s's cases (%s to %s)"),
    "pin_in":      (1, "the pin page %s is inside it"),
    "pin_out":     (-3, "%s"),
    "no_at":       (0, "written as a first page, it is a page of the case cited in full at %s"),
    "pin_unchecked": (0, "another copy of it in %s %s starts at page %s (a second page numbering, or a duplicate): the pin "
                         "page %s is not checked past its first page"),
    "elsewhere":   (-3, "its own cite in this reporter is %s"),
    "no_cite":     (-4, "the citation is another case's, and it has no %s cite in CourtListener"),
    "named_elsewhere": (-5, "the name written is another case's: %s is at %s"),
    "placeholder": (-1, "CourtListener names it only by its docket number, or not at all"),
    "most_cited":  (2, "of the cases found by name with the same parties, the most cited, by far (%s against %s)"),
    "merged":      (0, "a second copy of it in CourtListener, merged: cluster %s"),
    "law_missing": (-5, "%s"),
    "law_nosrc":   (0, "%s"),
    "docket_none": (-5, "%s"),
}
THRESHOLD = 5
MARGIN = 2


class Cand:
    """One case (or law) a cite could be: target (cluster id, ("docket", id), or a law key), its name, and its lines."""
    def __init__(self, target, name="", cites=0):
        self.target, self.name, self.cites, self.lines, self.keys = target, name or "", cites or 0, [], set()
        self.fix = ""                            # the right cite, when it is known ("554 U.S. at 634")

    def add(self, key, *args):
        if key in self.keys and key not in ("merged",):
            return self
        pts, text = POINTS[key]
        self.keys.add(key)
        self.lines.append((pts, text % args if args else text, key))
        return self

    @property
    def score(self):
        return sum(p for p, _, _ in self.lines)

    def has(self, key):
        return key in self.keys

    def line(self, key):
        return next((t for _, t, k in self.lines if k == key), "")


class Verdict:
    """status: 'ok', 'red' or 'pink'; target: the case chosen (ok, pink) or None; why: the reason when not ok."""
    def __init__(self, status, target, why, cands):
        self.status, self.target, self.why, self.cands = status, target, why, cands

    @property
    def winner(self):
        return self.cands[0] if self.cands else None

    def notable(self):
        """Not plain: worth its lines in the PDF."""
        if self.status != "ok" or len(self.cands) > 1:
            return True
        w = self.winner
        return bool(w and any(p < 0 or k == "merged" for p, _, k in w.lines))


def ranked(cands):
    return sorted(cands, key=lambda c: (-c.score, -c.cites))


def merge(cands, same):
    """Two copies of one case (CourtListener keeps two digitizations of many): same(a, b) says so. The one with the
    higher score (then more citations) stays, with a line naming the other."""
    out = []
    for c in ranked(cands):
        keep = next((k for k in out if same(k, c)), None)
        if keep is None:
            out.append(c)
        else:
            keep.add("merged", c.target)
    return out


def decide(cands, typo_cite=None):
    """-> Verdict. cands: every candidate, with its lines. typo_cite(c): the right cite when c won by a citation one
    keystroke away (pink), else ''."""
    cs = ranked(cands)
    if not cs:
        return Verdict("red", None, "", cs)
    best = cs[0]
    if best.score < THRESHOLD:
        def said(c):
            worst = min(c.lines, key=lambda l: l[0]) if c.lines else None
            return "%s at %d points%s" % (c.name or c.target, c.score, ": " + worst[1] if worst and worst[0] < 0 else "")
        return Verdict("red", None, "%d points needed; best is %s%s" % (
            THRESHOLD, said(best), "; next, %s" % said(cs[1]) if len(cs) > 1 else ""), cs)
    if len(cs) > 1 and best.score - cs[1].score < MARGIN:
        return Verdict("red", None, "two candidates within %d points: %s (%d), %s (%d)"
                       % (MARGIN, best.name, best.score, cs[1].name, cs[1].score), cs)
    if best.has("pin_out"):                      # the case is settled; its pin page is not in it
        return Verdict("red", best.target, "%s: %s" % (best.name, best.line("pin_out")), cs)
    if best.has("elsewhere"):                    # the case is settled; the citation is not its own
        return Verdict("red", best.target, "%s: %s" % (best.name, best.line("elsewhere")), cs)
    if best.has("no_at"):                        # the case is settled; the cite lacks its "at"
        return Verdict("pink", best.target, "likely typo for %s: %s" % (best.fix, best.line("no_at")), cs)
    fix = typo_cite(best) if typo_cite else ""
    if fix:
        return Verdict("pink", best.target, "likely typo for %s: the case named, %s, is there" % (fix, best.name), cs)
    return Verdict("ok", best.target, "", cs)


def single(target, status, why, good, bad, said=""):
    """A cite with one possible target, a law key or a docket number, found or not: its Verdict, with the one line
    (good when status is 'ok', else bad, with the reason) so it is listed like the rest."""
    c = Cand(target, str(target))
    if status == "ok":
        c.add(good, *((said,) if "%s" in POINTS[good][1] else ()))
    else:
        c.add(bad, why)
    return Verdict(status, target if status == "ok" else None, why, [c])


# ---------------------------------------------------------------- the audit, per document
_AUDIT = []              # (cite text, Verdict)
_PAGES = {}              # audit index -> labels


def reset():
    del _AUDIT[:]
    _PAGES.clear()


def record(text, v):
    """Keep a verdict for the PDF's audit -> its index (as a string, for an element attribute), or '' when plain."""
    if not v.notable():
        return ""
    _AUDIT.append((" ".join((text or "").split()), v))
    return str(len(_AUDIT) - 1)


def placed(idx, label):
    """The cite with audit index idx is at label (citemarks.mark)."""
    if idx != "" and idx is not None:
        _PAGES.setdefault(int(idx), []).append(label)


STATUS = {"ok": "green", "red": "red", "pink": "pink", "orange": "orange"}


def section_tex(esc, macro):
    """'How cites were scored': each notable cite once (same cite text and outcome together), its candidates
    ranked, each with its lines and points. macro: status -> tint macro. '' when none."""
    if not _AUDIT:
        return ""
    groups = {}
    for i, (text, v) in enumerate(_AUDIT):
        key = (text, v.status, v.why, tuple((c.name, c.score) for c in v.cands))
        g = groups.setdefault(key, [text, v, []])
        g[2] += _PAGES.get(i, [])
    out = ["\\clearpage\\recordcover{none}\\recordstart{How cites were scored}\\noindent\\tocback"
           "\\tocadd{tocstage}{How cites were scored}\\pdfbookmark[0]{How cites were scored}{citesscored}"
           "{\\Large\\bfseries How cites were scored\\par}\\vspace{4pt}"
           "{\\scriptsize\\itshape Each cite whose result is not plain: not green, or green over other candidates, or "
           "with a line against it. Every candidate the cite could be, best first, with the evidence for (+) and "
           "against ($-$) it. A candidate is the cite's when it scores %d or more and leads the next by %d or "
           "more; citation count only orders a tie.\\par}\\vspace{6pt}" % (THRESHOLD, MARGIN)]
    for text, v, labs in sorted(groups.values(), key=lambda g: (g[1].status == "ok", g[0].lower())):
        pages = ", ".join("\\pageref{%s}" % l for l in labs[:12]) + (", \\dots" if len(labs) > 12 else "")
        head = (macro.get(v.status, "") + "{" + esc(text) + "}") if v.status in macro else esc(text)
        out.append("\\par\\noindent{\\small %s} --- {\\footnotesize %s%s}%s\\par"
                   % (head, STATUS.get(v.status, v.status), (": \\itshape " + esc(v.why)) if v.why else "",
                      ("\\hfill{\\footnotesize p.\\,%s}" % pages) if pages else ""))
        if not v.cands:
            out.append("{\\footnotesize\\quad no candidate: nothing found by citation%s\\par}"
                       % (" or by name" if "name" in (v.why or "") else ""))
        for c in v.cands[:6]:
            out.append("{\\footnotesize\\quad\\textbf{%s%d}\\enspace %s%s\\par}"
                       % ("+" if c.score >= 0 else "$-$", abs(c.score), esc(c.name or str(c.target)),
                          " {\\scriptsize(cited %d %s)}" % (c.cites, "time" if c.cites == 1 else "times") if c.cites else ""))
            for p, t, _ in c.lines:
                out.append("{\\scriptsize\\qquad %s%d\\enspace %s\\par}"
                           % ("+" if p >= 0 else "$-$", abs(p), esc(t)))
        if len(v.cands) > 6:
            out.append("{\\scriptsize\\quad and %d more, lower\\par}" % (len(v.cands) - 6))
        out.append("\\vspace{3pt}")
    return "\n".join(out) + "\n"


def section_md(esc):
    """The note's '## How cites were scored': the same as the PDF's, as nested lists. [] when none."""
    if not _AUDIT:
        return []
    groups = {}
    for text, v in _AUDIT:
        key = (text, v.status, v.why, tuple((c.name, c.score) for c in v.cands))
        groups.setdefault(key, [text, v, 0])[2] += 1
    pts = lambda n: ("+%d" % n) if n >= 0 else "−%d" % -n
    L = ["## How cites were scored", "",
         "*Each cite whose result is not plain: not green, or green over other candidates, or with a line against it. "
         "Every candidate the cite could be, best first, with the evidence for (+) and against (−) it. A candidate is "
         "the cite's when it scores %d or more and leads the next by %d or more; citation count only orders a tie "
         "(×n: how many times).*" % (THRESHOLD, MARGIN), ""]
    for text, v, n in sorted(groups.values(), key=lambda g: (g[1].status == "ok", g[0].lower())):
        L.append("- **%s** — %s%s%s" % (esc(text), STATUS.get(v.status, v.status), ": *%s*" % esc(v.why) if v.why else "",
                                       " ×%d" % n if n > 1 else ""))
        if not v.cands:
            L.append("    - no candidate: nothing found")
        for c in v.cands[:6]:
            L.append("    - **%s** %s%s" % (pts(c.score), esc(c.name or str(c.target)),
                                           " (cited %d %s)" % (c.cites, "time" if c.cites == 1 else "times") if c.cites else ""))
            L += ["        - %s %s" % (pts(p), esc(t)) for p, t, _ in c.lines]
        if len(v.cands) > 6:
            L.append("    - and %d more, lower" % (len(v.cands) - 6))
    L.append("")
    return L
