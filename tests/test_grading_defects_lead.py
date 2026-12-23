"""False passes found by reading the passed trials of the 2026-12-23 DeepSeek Flash run."""
import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

from docx import Document

POOL = Path(__file__).resolve().parents[1] / "tasks" / "finalpool"


def load(task):
    spec = importlib.util.spec_from_file_location(task.replace("-", "_"), POOL / task / "evaluation" / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AssignmentFeedbackTable(unittest.TestCase):
    TASK = "canvas-assignment-feedback-forms-word"

    def run_word(self, rows):
        checker = load(self.TASK)
        workspace = tempfile.mkdtemp()
        doc = Document()
        doc.add_heading("Foundations of Finance (Fall 2013) - Assignment Analysis", 1)
        table = doc.add_table(rows=1, cols=5)
        for cell, text in zip(table.rows[0].cells, ["Assignment_Name", "Total_Submissions", "Avg_Score",
                                                     "Late_Submissions", "Late_Rate(%)"]):
            cell.text = text
        for row in rows:
            for cell, value in zip(table.add_row().cells, row):
                cell.text = str(value)
        doc.save(Path(workspace) / "Assignment_Analysis.docx")
        with contextlib.redirect_stdout(io.StringIO()):
            checker.check_word(workspace)
        return checker

    def correct_rows(self):
        return sorted(load(self.TASK).EXPECTED_ASSIGNMENTS, key=lambda a: a[0].lower())

    def test_correct_table_passes(self):
        checker = self.run_word(self.correct_rows())
        self.assertEqual(checker.CRITICAL_FAILED, [])

    def test_two_assignments_swapped_fails(self):
        # The model's table: CMA 34883 and CMA 34884 carry each other's figures.
        rows = self.correct_rows()
        i, j = [k for k, r in enumerate(rows) if r[0] in ("CMA 34883", "CMA 34884")]
        rows[i], rows[j] = (rows[i][0],) + rows[j][1:], (rows[j][0],) + rows[i][1:]
        checker = self.run_word(rows)
        self.assertIn("Word: все 12 оцениваемых заданий совпадают с Canvas по числовым значениям",
                      checker.CRITICAL_FAILED)

    def test_final_exam_row_stays_optional(self):
        rows = [r for r in self.correct_rows() if not r[0].startswith("Final Exam")]
        checker = self.run_word(rows)
        self.assertEqual(checker.CRITICAL_FAILED, [])


class TrainingEmailIsRequired(unittest.TestCase):
    TASK = "fetch-sf-hr-training-teamly-gcal-excel"

    def test_the_email_the_instruction_asks_for_is_critical_and_reachable(self):
        import json
        checker = load(self.TASK)
        self.assertIn("Email to department-managers with training subject sent", checker.CRITICAL_CHECKS)
        config = json.loads((POOL / self.TASK / "task_config.json").read_text(encoding="utf-8"))
        self.assertIn("emails", config["needed_mcp_servers"])


if __name__ == "__main__":
    unittest.main()


class ResearchMemoryIsRequired(unittest.TestCase):
    TASK = "memory-multi-source-research"

    def run_memory(self, text):
        import os
        checker = load(self.TASK)
        workspace = tempfile.mkdtemp()
        os.makedirs(Path(workspace) / "memory")
        (Path(workspace) / "memory" / "memory.json").write_text(text, encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            checker.check_memory(workspace)
        return checker

    def failed_critical(self, checker):
        return getattr(checker, "CRITICAL_FAILED", None) or getattr(checker, "CRITICAL_FAILS", None) or []

    def test_graph_as_the_memory_server_writes_it_passes(self):
        import json
        papers = ["Concrete Problems in AI Safety", "AI Safety via Debate", "Risks from Learned Optimization",
                  "Red Teaming Language Models", "Alignment of Language Agents"]
        lines = [{"type": "entity", "name": "AI safety research tracking", "entityType": "project",
                  "observations": ["2 search rounds done", "papers found: 6"]}]
        lines += [{"type": "entity", "name": p, "entityType": "paper",
                   "observations": [f"year 2019", "citations: 120"]} for p in papers]
        checker = self.run_memory("\n".join(json.dumps(l) for l in lines) + "\n")
        self.assertNotIn(checker.MEMORY_CRITICAL, self.failed_critical(checker))

    def test_untouched_memory_fails_the_critical_check(self):
        checker = self.run_memory('{"entities": [], "relations": []}')
        self.assertIn(checker.MEMORY_CRITICAL, self.failed_critical(checker))


class LiteratureReviewSeedGraph(unittest.TestCase):
    def test_seed_reads_as_the_memory_server_reads_it(self):
        import json
        path = POOL / "academic-rag-lit-review-ru-arxiv-word-memory" / "initial_workspace" / "memory" / "memory.json"
        items = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(items)
        self.assertTrue(all(item.get("type") in ("entity", "relation") for item in items))
