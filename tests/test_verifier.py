# SPDX-License-Identifier: Apache-2.0
import asyncio
import shlex
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from contract import Contract
from verifier import Verifier


class LocalTask:
    """Run exactly the argv transported by the verifier, in an isolated task cwd."""
    def __init__(self, workdir):
        self.workdir = workdir

    async def exec(self, command, timeout_sec):
        python, *args = shlex.split(command)
        assert python == "python3"
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-B", *args, cwd=self.workdir,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout_sec)
        return {"exit_code": proc.returncode, "output": out.decode(), "truncated": False, "timed_out": False}


def workbook(path, formula, cache):
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pack = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/calc.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        book.writestr("_rels/.rels", f'<Relationships xmlns="{pack}"><Relationship Id="main" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        book.writestr("xl/workbook.xml", f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets><sheet name="Calc" sheetId="1" r:id="s1"/></sheets></workbook>')
        book.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{pack}"><Relationship Id="s1" Type="{rel}/worksheet" Target="worksheets/calc.xml"/></Relationships>')
        book.writestr("xl/worksheets/calc.xml", f'<worksheet xmlns="{ns}"><sheetData><row r="1"><c r="A1"><f>{formula}</f><v>{cache}</v></c></row></sheetData></worksheet>')


class ContractTests(unittest.TestCase):
    def test_sources_deliverables_alternatives_and_constraints(self):
        contract = Contract.from_instruction(
            "Read `inputs/base.pdf`, then submit `result sheet.xlsx` or `table.csv`.\n"
            "Follow ASCE 7-22. Deflection must be at most 10 mm.")
        self.assertEqual(contract.paths, ["result sheet.xlsx", "table.csv"])
        self.assertEqual([r.kind for r in contract.requirements], ["alternative", "constraint", "constraint"])
        self.assertIn("ASCE 7-22", contract.checklist())

    def test_format_choices_and_conjunctions(self):
        for instruction, groups in [("Deliver PDF or DOCX.", [("pdf", "docx")]),
                                    ("Deliver PDF and CSV.", [("pdf",), ("csv",)])]:
            with self.subTest(instruction=instruction):
                rows = Contract.from_instruction(instruction).requirements
                self.assertEqual([r.targets for r in rows], groups)

    def test_negated_failure_clause_and_narrative_measure_do_not_invert_contract(self):
        contract = Contract.from_instruction(
            "Room is 27 x 21 m. One solid overlapping another by > 2 mm fails the task. "
            "Keep at least 460 mm clear below deflectors per NFPA 13.")
        targets = [r.targets[0] for r in contract.requirements]
        self.assertEqual(targets, ["at least 460 mm", "NFPA 13"])


class VerifierTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="fixture-", dir=Path(__file__).parent)
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.session = LocalTask(self.root)

    async def start(self, instruction):
        contract = Contract.from_instruction(instruction)
        verifier = Verifier(self.session, contract)
        await verifier.baseline()
        return contract, verifier

    async def test_stale_empty_missing_then_reopen(self):
        file = self.root / "out.md"
        file.write_text("template")
        _, verify = await self.start("Update out.md.")
        self.assertIn("stale", (await verify.check("Done")).counterexample)
        self.assertFalse((await verify.check(" ")).ok)
        file.unlink()
        self.assertIn("missing", (await verify.check("Done")).counterexample)
        file.write_bytes(b"")
        self.assertIn("empty file", (await verify.check("Done")).counterexample)
        file.write_text("Independent result")
        self.assertTrue(await verify.inspect("out.md"))
        self.assertEqual((await verify.check("done")).verified_paths, ["out.md"])

    async def test_zip_crc(self):
        _, verify = await self.start("Submit package.zip.")
        file = self.root / "package.zip"
        with zipfile.ZipFile(file, "w") as archive:
            archive.writestr("notes.txt", "this-member-data")
        self.assertTrue((await verify.check("done")).ok)
        file.write_bytes(file.read_bytes().replace(b"this-member-data", b"that-member-data"))
        self.assertIn("notes.txt", (await verify.check("done")).counterexample)

    async def test_unrelated_or_preserves_required_files(self):
        _, verify = await self.start("Submit report.md and quantities.csv in metric or imperial units.")
        (self.root / "report.md").write_text("report")
        self.assertIn("quantities.csv", (await verify.check("done")).counterexample)

    async def test_workbook_requires_opc_metadata(self):
        _, verify = await self.start("Submit calc.xlsx.")
        with zipfile.ZipFile(self.root / "calc.xlsx", "w") as book:
            book.writestr("xl/workbook.xml", "<workbook/>")
        self.assertIn("[Content_Types].xml", (await verify.check("done")).counterexample)

    async def test_excel_formula_cache_and_coordinate(self):
        _, verify = await self.start("Submit calc.xlsx.")
        file = self.root / "calc.xlsx"
        for formula, cache, expected in [("SUM(#REF!)", "0", "#REF!"), ("1/0", "#DIV/0!", "#DIV/0!"),
                                         ("BAD()", "#NAME?", "#NAME?"), ("1+1", "", "cache")]:
            with self.subTest(formula=formula):
                workbook(file, formula, cache)
                verdict = await verify.check("done")
                self.assertFalse(verdict.ok)
                self.assertIn("!A1", verdict.counterexample)
                self.assertIn(expected, verdict.counterexample)
        workbook(file, 'IFERROR(1+1,"#REF!")', "2")
        self.assertTrue((await verify.check("done")).ok)

    async def test_broken_xlsx_inside_zip_and_excel_cell_witness(self):
        _, verify = await self.start("Submit bundle.zip.")
        file = self.root / "calc.xlsx"
        workbook(file, "SUM(#REF!)", "0")
        with zipfile.ZipFile(self.root / "bundle.zip", "w") as bundle:
            bundle.write(file, "work/calc.xlsx")
        detail = (await verify.check("done")).counterexample
        self.assertIn("work/calc.xlsx", detail)
        self.assertIn("#REF!", detail)
        contract, verify = await self.start("Submit calc.xlsx. Result must be at most 10.")
        workbook(file, "1+1", "2")
        contract.bind_evidence("R2", "calc.xlsx", "2")
        self.assertTrue((await verify.check("done")).ok)

    async def test_replay_produces_fresh_result_and_leaves_final_intact(self):
        _, verify = await self.start("Submit build.py and value.txt.")
        path = self.root / "build.py"
        final = self.root / "value.txt"
        final.write_text("cube=27")
        verify.set_replay("build.py", ["3"], ["value.txt"])
        path.write_text("import sys\nfrom pathlib import Path\nPath('value.txt').write_text('cube='+str(int(sys.argv[1])**3))")
        self.assertTrue((await verify.check("done")).ok)
        path.write_text("from pathlib import Path\nPath('value.txt').write_text('cube=8')")
        self.assertIn("differs", (await verify.check("done")).counterexample)
        self.assertEqual(final.read_text(), "cube=27")
        path.write_text("pass")
        self.assertIn("failed to reproduce", (await verify.check("done")).counterexample)

    async def test_replay_rejects_real_output_write(self):
        _, verify = await self.start("Submit build.py and final.txt.")
        final = self.root / "final.txt"
        final.write_text("preserved")
        program = "from pathlib import Path\nPath(" + repr(str(final)) + ").write_text('damaged')"
        (self.root / "build.py").write_text(program)
        verdict = await verify.check("done")
        self.assertFalse(verdict.ok)
        self.assertEqual(final.read_text(), "preserved")

    async def test_unrelated_log_cannot_verify_generator(self):
        _, verify = await self.start("Submit build.py and final.csv.")
        (self.root / "final.csv").write_text("qty\n20")
        (self.root / "build.py").write_text("from pathlib import Path\nPath('unrelated.log').write_text('done')")
        self.assertIn("none of the declared", (await verify.check("done")).counterexample)

    async def test_relocatable_subprocess_and_absolute_cli_output(self):
        _, verify = await self.start("Submit build.py and final.txt.")
        final = self.root / "final.txt"
        final.write_text("result")
        path = self.root / "build.py"
        path.write_text(
            "import subprocess, sys\n"
            "subprocess.run([sys.executable, '-c', "
            "\"import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('result')\", sys.argv[1]], check=True)")
        verify.set_replay("build.py", [str(final)], ["final.txt"])
        self.assertTrue((await verify.check("done")).ok)

    async def test_revision_invalidates_numeric_witness(self):
        contract, verify = await self.start("Submit result.txt. Deflection must be at most 10 mm.")
        path = self.root / "result.txt"
        path.write_text("Measured deflection 12 mm")
        constraint = next(r for r in contract.requirements if r.kind == "constraint")
        self.assertIn("missing_evidence", (await verify.check("done")).counterexample)
        contract.bind_evidence(constraint.id, "result.txt", "Measured deflection 12 mm")
        self.assertIn("observed 12", (await verify.check("done")).counterexample)
        path.write_text("Measured deflection 8 mm")
        self.assertIn("missing_evidence", (await verify.check("done")).counterexample)
        contract.bind_evidence(constraint.id, "result.txt", "Measured deflection 8 mm")
        self.assertTrue((await verify.check("done")).ok)

    async def test_mcp_evidence_expires_on_mutation(self):
        contract, verify = await self.start("Deflection must be at most 10 mm.")
        contract.bind_evidence("R1", "mcp:card-A", "actual 8 mm")
        verify.record_mcp("mcp:card-A", "Final card: actual 8 mm")
        self.assertTrue((await verify.check("done")).ok)
        verify.invalidate_mcp()
        self.assertIn("missing_evidence", (await verify.check("done")).counterexample)

    async def test_application_needs_write_and_corresponding_read(self):
        contract, verify = await self.start("Send an email confirming the latest dimensions.")
        self.assertIn("missing_evidence", (await verify.check("done")).counterexample)
        label = "mcp:mail/read"
        contract.bind_evidence("R1", label, "dims confirmed")
        verify.record_mcp(label, "dims confirmed")
        self.assertFalse((await verify.check("done")).ok)
        verify.invalidate_mcp()
        verify.record_mcp_write("mail", "send_email", {"subject": "dims confirmed"}, '{"id":"msg-231"}')
        verify.record_mcp(label, "receipt msg-231: dims confirmed")
        self.assertTrue((await verify.check("done")).ok)

    async def test_grouped_number_uses_the_entire_measurement(self):
        contract, verify = await self.start("Force must be at most 15 kN.")
        contract.bind_evidence("R1", "@final", "applied force 1,000 kN")
        self.assertIn("observed 1000", (await verify.check("applied force 1,000 kN")).counterexample)


if __name__ == "__main__":
    unittest.main()
