#!/usr/bin/env python3
"""Resume gate: content check + keyword coverage + PDF layout check + three PNGs.

A tailored PDF is uploaded only after this gate prints `VERDICT: PASS` and someone has
looked at all three PNGs. On a pass it writes a receipt next to the PDF
(`<name>.pdf.gate.json`, holding the PDF's SHA-256); `--verify` checks that receipt, so
an uploader can refuse a PDF that was never gated or was rebuilt after the gate.

  python3 resume_gate.py --pdf copy.pdf --resume copy.tex --master master.tex --jd jd.txt
  python3 resume_gate.py --pdf general.pdf --resume general.tex --master master.tex --no-jd
  python3 resume_gate.py --verify copy.pdf          # exit 0 only for a passed, unchanged PDF

Coverage: a tailored copy is scored against its job description (`--jd`, plus the same
`--also`, `--exclude` and `--company` options as keyword_coverage.py) and fails below the
target. The target is `--min-coverage`, else `tailoring.coverage_target` in the workspace's
profile/preferences.yaml (`--prefs` to point elsewhere), else 95. `--no-jd` skips coverage
and is only for the general resume, which has no posting.

Coverage modes (`--coverage-mode`, else `tailoring.coverage_mode`, else percent):
  percent   the copy reaches the target above
  required  every term in `--required` (the posting's required terms, a terms file the
            tailoring agent writes) is on the page, excluded terms aside; the percent is reported
  report    print coverage, never fail on it
Layout (`--layout`, else `tailoring.layout`, else strict): strict is the default-template
gate; basic is the light set for a user's own template (layout_check.py --basic).
Content checks can be switched off or made warnings (`--skip-checks`, `--warn-checks`, else
`tailoring.skip_checks` and `tailoring.warn_checks`), for example IDENTITY,PROJTITLE.

Renders into `--out` (default: a `gate/` folder next to the PDF):
  full-110dpi.png, top-half-220dpi.png, bottom-half-220dpi.png

Dependency: PyMuPDF (`python3 -m pip install pymupdf`), for the layout check and the renders.
Exit codes: 0 pass, 1 violations, 2 missing input or dependency.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import keyword_coverage  # noqa: E402
import layout_check  # noqa: E402
import resume_check  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "job-gate" / "scripts"))
import prefs_yaml  # noqa: E402

DEFAULT_COVERAGE_TARGET = 95.0


def default_prefs() -> Path:
    home = os.environ.get("JOB_AGENT_HOME") or str(Path.home() / ".job-agent")
    return Path(home).expanduser() / "profile" / "preferences.yaml"


COVERAGE_MODES = ("percent", "required", "report")
LAYOUTS = ("strict", "basic")


def tailoring_prefs(prefs: Path | None) -> tuple[dict, Path]:
    """The tailoring block of preferences.yaml ({} when the file or block is missing)."""
    path = prefs or default_prefs()
    if path.is_file():
        return prefs_yaml.load(path).get("tailoring") or {}, path
    return {}, path


def coverage_target(cli: float | None, prefs: Path | None) -> tuple[float, str]:
    """The coverage percent a tailored copy must reach, and where that number came from."""
    if cli is not None:
        return cli, "--min-coverage"
    block, path = tailoring_prefs(prefs)
    if block.get("coverage_target") is not None:
        return float(block["coverage_target"]), f"tailoring.coverage_target in {path}"
    return DEFAULT_COVERAGE_TARGET, "default"


def setting(cli, key: str, prefs: Path | None, default, allowed: tuple | None = None):
    """A tailoring setting: the flag, else tailoring.<key> in preferences, else the default."""
    value = cli if cli not in (None, "") else tailoring_prefs(prefs)[0].get(key)
    value = default if value in (None, "") else value
    if allowed and value not in allowed:
        raise ValueError(f"tailoring.{key} must be one of {', '.join(allowed)}, got {value!r}")
    return value


def score(resume_text: str, jd: Path, also: Path | None, exclude: Path | None,
          company: str | None) -> tuple[dict, list[str]]:
    """Coverage of the copy against the posting, and the excluded terms (for the report)."""
    terms = keyword_coverage.extract_terms(jd.read_text(encoding="utf-8"), company)
    if also:
        have = {t.name.lower() for t in terms}
        terms += [t for t in keyword_coverage.parse_terms_file(also.read_text(encoding="utf-8"))
                  if t.name.lower() not in have]
    dropped: list[str] = []
    if exclude:
        drop = {t.name.lower() for t in keyword_coverage.parse_terms_file(exclude.read_text(encoding="utf-8"))}
        dropped = [t.name for t in terms if t.name.lower() in drop]
        terms = [t for t in terms if t.name.lower() not in drop]
    return keyword_coverage.coverage(resume_text, terms), dropped


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def receipt_path(pdf: Path) -> Path:
    return pdf.with_name(pdf.name + ".gate.json")


def write_receipt(pdf: Path, resume: Path, pngs: list[Path], coverage: dict | None = None) -> Path:
    out = receipt_path(pdf)
    out.write_text(json.dumps({"verdict": "PASS", "pdf": str(pdf.resolve()), "sha256": sha256(pdf),
                               "source": str(resume.resolve()), "pngs": [str(p) for p in pngs],
                               "coverage": coverage,
                               "at": dt.datetime.now().isoformat(timespec="seconds")}, indent=2) + "\n",
                   encoding="utf-8")
    return out


def verify(pdf: Path) -> tuple[bool, str]:
    """True when the PDF has a PASS receipt whose hash matches the file on disk now."""
    if not pdf.is_file():
        return False, f"no such PDF: {pdf}"
    rec = receipt_path(pdf)
    if not rec.is_file():
        return False, f"no gate receipt ({rec.name}); run resume_gate.py on this PDF first"
    try:
        data = json.loads(rec.read_text(encoding="utf-8"))
    except ValueError:
        return False, f"unreadable gate receipt {rec}"
    if data.get("verdict") != "PASS":
        return False, "gate verdict is not PASS"
    if data.get("sha256") != sha256(pdf):
        return False, "the PDF changed after the gate passed; run the gate again"
    return True, f"gate PASS at {data.get('at')}"


def render(pdf: Path, out: Path) -> list[Path]:
    try:
        import pymupdf
    except ImportError:
        import fitz as pymupdf  # type: ignore
    out.mkdir(parents=True, exist_ok=True)
    page = pymupdf.open(str(pdf))[0]
    r = page.rect
    shots = {"full-110dpi.png": (110, None),
             "top-half-220dpi.png": (220, pymupdf.Rect(0, 0, r.width, r.height / 2 + 20)),
             "bottom-half-220dpi.png": (220, pymupdf.Rect(0, r.height / 2 - 20, r.width, r.height))}
    paths = []
    for name, (dpi, clip) in shots.items():
        pix = page.get_pixmap(dpi=dpi, clip=clip) if clip else page.get_pixmap(dpi=dpi)
        pix.save(str(out / name))
        paths.append(out / name)
    return paths


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pdf", help="rendered resume PDF")
    ap.add_argument("--resume", help="the .tex or .md source of that PDF")
    ap.add_argument("--master", help="the master resume (numbers must trace to it)")
    ap.add_argument("--out", help="folder for the PNGs (default: <pdf folder>/gate)")
    ap.add_argument("--min-fill", type=int, default=95)
    ap.add_argument("--jd", help="job description text file; the copy must reach the coverage target")
    ap.add_argument("--also", help="terms file added on top of automatic extraction (keyword_coverage.py)")
    ap.add_argument("--exclude", help="terms file of words that leave the denominator (keyword_coverage.py)")
    ap.add_argument("--company", help="employer name; drops extracted words that contain it")
    ap.add_argument("--min-coverage", type=float, help="coverage percent to reach (default: preferences, else 95)")
    ap.add_argument("--required", help="terms file of the posting's required terms (coverage_mode: required)")
    ap.add_argument("--coverage-mode", choices=COVERAGE_MODES,
                    help="percent: reach the target | required: every required term | report: never fail "
                         "(default: tailoring.coverage_mode, else percent)")
    ap.add_argument("--layout", choices=LAYOUTS, help="strict: default-template layout gate | basic: light checks "
                    "for your own template (default: tailoring.layout, else strict)")
    ap.add_argument("--skip-checks", help="content check codes to switch off (default: tailoring.skip_checks)")
    ap.add_argument("--warn-checks", help="content check codes to report as warnings (default: tailoring.warn_checks)")
    ap.add_argument("--prefs", help="preferences.yaml holding tailoring.coverage_target")
    ap.add_argument("--no-jd", action="store_true", help="skip coverage: only for the general resume")
    ap.add_argument("--verify", metavar="PDF", help="only check the receipt of an already gated PDF")
    args = ap.parse_args(argv)

    if args.verify:
        ok, msg = verify(Path(args.verify))
        print(("VERIFY: PASS " if ok else "VERIFY: FAIL ") + msg)
        return 0 if ok else 1
    if not (args.pdf and args.resume and args.master):
        ap.error("--pdf, --resume and --master are required (or use --verify PDF)")
    if not args.jd and not args.no_jd:
        ap.error("--jd is required for a tailored copy (use --no-jd only for the general resume)")
    prefs = Path(args.prefs) if args.prefs else None
    try:
        mode = setting(args.coverage_mode, "coverage_mode", prefs, "percent", COVERAGE_MODES)
        layout = setting(args.layout, "layout", prefs, "strict", LAYOUTS)
        skip = resume_check.parse_codes(setting(args.skip_checks, "skip_checks", prefs, ""))
        warn = resume_check.parse_codes(setting(args.warn_checks, "warn_checks", prefs, ""))
    except ValueError as exc:
        ap.error(str(exc))
    pdf, resume, master = Path(args.pdf), Path(args.resume), Path(args.master)
    extra = [Path(x) for x in (args.jd, args.also, args.exclude, args.required) if x]
    for p in (pdf, resume, master, *extra):
        if not p.is_file():
            print(f"resume_gate: no such file: {p}", file=sys.stderr)
            return 2
    receipt_path(pdf).unlink(missing_ok=True)

    print(f"== content check: {resume}")
    warnings: list[str] = []
    problems = resume_check.run_checks(master.read_text(encoding="utf-8"), resume.read_text(encoding="utf-8"),
                                       warnings=warnings, skip=skip, warn=warn)
    if skip or warn:
        print("checks off: " + (", ".join(sorted(skip)) or "none") + "; as warnings: " + (", ".join(sorted(warn)) or "none"))
    for line in resume_check.summary(resume.read_text(encoding="utf-8")):
        print(line)
    for w in warnings:
        print("warn " + w)
    for p in problems:
        print("BAD  " + p)
    print(f"content violations: {len(problems)}")

    cov_receipt: dict | None = None
    cov_bad = False
    if args.jd:
        target, source = coverage_target(args.min_coverage, prefs)
        resume_text = resume.read_text(encoding="utf-8")
        report, dropped = score(resume_text, Path(args.jd),
                                Path(args.also) if args.also else None,
                                Path(args.exclude) if args.exclude else None, args.company)
        print(f"== coverage: {args.jd} (mode: {mode})")
        print(f"coverage: {len(report['matched'])}/{report['total']} ({report['percent']}%)"
              + (f", target {target:g}% ({source})" if mode == "percent" else ""))
        print("missing: " + (", ".join(report["missing"]) or "none"))
        if dropped:
            print("excluded: " + ", ".join(dropped))
        cov_receipt = {"mode": mode, "percent": report["percent"], "matched": len(report["matched"]),
                       "total": report["total"], "missing": report["missing"], "excluded": dropped,
                       "jd": str(Path(args.jd).resolve())}
        if mode == "percent":
            cov_bad = report["percent"] < target
            cov_receipt["target"] = target
        elif mode == "required":
            if not args.required:
                cov_bad = True
                print("BAD  coverage_mode is required: write the posting's required terms to a file and pass --required")
            else:
                excl = {t.name.lower() for t in keyword_coverage.parse_terms_file(
                    Path(args.exclude).read_text(encoding="utf-8"))} if args.exclude else set()
                req = keyword_coverage.required_report(
                    resume_text, Path(args.jd).read_text(encoding="utf-8"),
                    keyword_coverage.parse_terms_file(Path(args.required).read_text(encoding="utf-8")), excl)
                print(f"required: {len(req['matched'])}/{req['total']}; missing: " + (", ".join(req["missing"]) or "none"))
                if req["excluded"]:
                    print("required but excluded (ask the user): " + ", ".join(req["excluded"]))
                if req["not_in_jd"]:
                    print("BAD  required terms not in the posting: " + ", ".join(req["not_in_jd"]))
                cov_bad = bool(req["missing"] or req["not_in_jd"] or req["total"] == 0)
                if req["total"] == 0:
                    print("BAD  the required-terms file is empty")
                cov_receipt["required"] = {k: req[k] for k in ("matched", "missing", "excluded")}
        print(f"coverage violations: {1 if cov_bad else 0}")
    else:
        print("coverage: skipped (--no-jd, general resume)")

    print(f"== layout check ({layout}): {pdf}")
    try:
        page = layout_check.extract(str(pdf))
        checks = layout_check.check_basic(page) if layout == "basic" else layout_check.check(page, args.min_fill)
        layout_bad = layout_check.report(checks)
        pngs = render(pdf, Path(args.out) if args.out else pdf.parent / "gate")
    except ImportError:
        print("resume_gate: PyMuPDF is missing. Install it with: python3 -m pip install pymupdf", file=sys.stderr)
        return 2

    print("== renders (Read all three before calling the resume ready)")
    for p in pngs:
        print(p)
    if problems or layout_bad or cov_bad:
        print("VERDICT: FAIL. Fix wording, add the missing terms, or change a shared length in the template, "
              "rebuild, run the gate again.")
        return 1
    rec = write_receipt(pdf, resume, pngs, cov_receipt)
    print(f"receipt: {rec}")
    print("VERDICT: PASS (content + coverage + layout clean). Now look at the three PNGs before any upload.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
