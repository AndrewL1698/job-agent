import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "tailor-resume" / "scripts"))

import resume_gate  # noqa: E402


class GateReceipt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.pdf = self.dir / "Jordan-Lee-Resume.pdf"
        self.pdf.write_bytes(b"%PDF-1.4\n% gated\n")
        self.src = self.dir / "copy.tex"
        self.src.write_text("x", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_receipt_fails(self):
        ok, msg = resume_gate.verify(self.pdf)
        self.assertFalse(ok)
        self.assertIn("no gate receipt", msg)

    def test_receipt_passes_until_the_pdf_changes(self):
        resume_gate.write_receipt(self.pdf, self.src, [])
        self.assertTrue(resume_gate.verify(self.pdf)[0])
        self.assertEqual(resume_gate.main(["--verify", str(self.pdf)]), 0)
        self.pdf.write_bytes(b"%PDF-1.4\n% rebuilt after the gate\n")
        ok, msg = resume_gate.verify(self.pdf)
        self.assertFalse(ok)
        self.assertIn("changed after the gate", msg)
        self.assertEqual(resume_gate.main(["--verify", str(self.pdf)]), 1)

    def test_missing_inputs_exit_2(self):
        self.assertEqual(resume_gate.main(["--pdf", str(self.dir / "nope.pdf"), "--resume", str(self.src),
                                           "--master", str(self.src), "--no-jd"]), 2)

    def test_tailored_copy_needs_a_jd(self):
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
            resume_gate.main(["--pdf", str(self.pdf), "--resume", str(self.src), "--master", str(self.src)])
        self.assertEqual(cm.exception.code, 2)


class CoverageTarget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.prefs = self.dir / "preferences.yaml"

    def tearDown(self):
        self.tmp.cleanup()

    def test_flag_beats_preferences_beats_default(self):
        self.prefs.write_text("python_cmd: python3\ntailoring:\n  coverage_target: 100  # full coverage\n",
                              encoding="utf-8")
        self.assertEqual(resume_gate.coverage_target(90, self.prefs)[0], 90)
        self.assertEqual(resume_gate.coverage_target(None, self.prefs)[0], 100)
        self.assertEqual(resume_gate.coverage_target(None, self.dir / "missing.yaml"), (95.0, "default"))
        self.prefs.write_text("python_cmd: python3\n", encoding="utf-8")
        self.assertEqual(resume_gate.coverage_target(None, self.prefs)[0], 95.0)

    def test_workspace_preferences_are_the_default_source(self):
        prefs = self.dir / "profile" / "preferences.yaml"
        prefs.parent.mkdir()
        prefs.write_text("tailoring:\n  coverage_target: 100\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"JOB_AGENT_HOME": str(self.dir)}):
            self.assertEqual(resume_gate.coverage_target(None, None)[0], 100)

    def test_one_missing_term_is_below_a_full_target(self):
        jd = self.dir / "jd.txt"
        jd.write_text("We use Python, Docker and Kubernetes. We value ownership.", encoding="utf-8")
        excl = self.dir / "exclude.txt"
        excl.write_text("ownership\n", encoding="utf-8")
        report, dropped = resume_gate.score("Built a Python service and shipped it with Docker.", jd, None,
                                            excl, None)
        self.assertEqual([t.lower() for t in report["missing"]], ["kubernetes"])
        self.assertLess(report["percent"], 100)
        self.assertNotIn("ownership", [t.lower() for t in report["matched"] + report["missing"]])


class Settings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prefs = Path(self.tmp.name) / "preferences.yaml"
        self.prefs.write_text("tailoring:\n  coverage_mode: required\n  layout: basic\n"
                              "  skip_checks: [IDENTITY, PROJTITLE]\n  warn_checks: VERB\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_flag_beats_preferences_beats_default(self):
        s = resume_gate.setting
        self.assertEqual(s(None, "coverage_mode", self.prefs, "percent", resume_gate.COVERAGE_MODES), "required")
        self.assertEqual(s("report", "coverage_mode", self.prefs, "percent", resume_gate.COVERAGE_MODES), "report")
        self.assertEqual(s(None, "layout", Path(self.tmp.name) / "none.yaml", "strict"), "strict")
        self.assertEqual(s(None, "skip_checks", self.prefs, ""), ["IDENTITY", "PROJTITLE"])
        self.assertEqual(s(None, "warn_checks", self.prefs, ""), "VERB")

    def test_bad_value_raises(self):
        self.prefs.write_text("tailoring:\n  layout: loose\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            resume_gate.setting(None, "layout", self.prefs, "strict", resume_gate.LAYOUTS)


if __name__ == "__main__":
    unittest.main()
