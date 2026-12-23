"""Grading defects found in the DeepSeek Flash run (fix set C).

Each test feeds the repaired checker what the model really wrote in its trial
(rows, cells, page bodies, PDF text, mail) and asserts it passes, then a wrong
variant that must still fail. Only PostgreSQL is replaced, by a cursor that
answers each of the checker's queries with rows recomputed from db/init.sql.gz.
The model's outputs and those rows are in FIXTURES at the end of the file.
"""
import contextlib
import functools
import importlib.util
import io
import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from unittest.mock import patch

import openpyxl
from docx import Document

ROOT = Path(__file__).resolve().parents[1]
POOL = ROOT / "tasks/finalpool"


@functools.lru_cache(maxsize=None)
def fixtures():
    return json.loads(FIXTURES)


def fx(key):
    return json.loads(json.dumps(fixtures()[key]))


class SqlCursor:
    """Answers a query with the rows of the first route whose needle is in it.

    Parameters are applied the way psycopg2 applies them (``sql % params``), so
    a stray ``%`` in a parameterised query fails here as it does in PostgreSQL.
    """
    def __init__(self, routes):
        self.routes = routes
        self.rows = []
        self.rowcount = 0

    def execute(self, sql, params=None):
        if params is not None:
            sql % tuple("x" for _ in params)
        for needle, rows in self.routes:
            if needle(sql) if callable(needle) else needle in sql:
                self.rows = list(rows(params) if callable(rows) else rows)
                return
        raise AssertionError(f"unexpected query: {sql[:160]}")

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def close(self):
        pass


def database(routes):
    def connect(**kwargs):
        cursor = SqlCursor(routes)
        return types.SimpleNamespace(cursor=lambda: cursor, close=lambda: None,
                                     commit=lambda: None, rollback=lambda: None)
    return types.SimpleNamespace(connect=connect)


def no_database(**kwargs):
    raise RuntimeError("no database in this test")


def load(task, filename="evaluation/main.py", siblings=()):
    """Import a checker with psycopg2 stubbed; `siblings` are modules it imports
    from its own directory."""
    path = POOL / task / filename
    spec = importlib.util.spec_from_file_location(f"defects_c_{task.replace('-', '_')}_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    stub = types.SimpleNamespace(connect=no_database)
    saved = {name: sys.modules.pop(name) for name in siblings if name in sys.modules}
    sys.path.insert(0, str(path.parent))
    try:
        with patch.dict(sys.modules, {"psycopg2": stub}):
            spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
        for name in siblings:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    return module


def quiet(function, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()):
        return function(*args, **kwargs)


def run_main(module, argv):
    """Run a checker's argparse main(); return its exit code."""
    with patch.object(sys, "argv", ["main.py"] + argv), contextlib.redirect_stdout(io.StringIO()):
        try:
            module.main()
        except SystemExit as stop:
            return stop.code
    return 0


def cells(rows):
    """gsheet.cells rows (row_index, col_index, value) for a written grid."""
    return [(ri, ci, "" if v is None else str(v)) for ri, row in enumerate(rows) for ci, v in enumerate(row)]


def round_half(value, places):
    return float(Decimal(str(value)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))


class Workspace(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)

    def book(self, name, sheets):
        wb = openpyxl.Workbook()
        wb.remove(wb.active)
        for title, rows in sheets.items():
            ws = wb.create_sheet(title)
            for row in rows:
                ws.append(row)
        wb.save(self.ws / name)
        return self.ws / name


# --------------------------------------------------------------------------- canvas

class CanvasPdfGradeGsheet(Workspace):
    """Class_Average counts students with a non-zero current_score, as the
    instruction says; the reference counted every non-null score."""
    TASK = "canvas-pdf-grade-gsheet"
    SIBLINGS = ("check_local", "check_gsheet", "check_email")

    def run_checks(self, sheets, emails):
        main = load(self.TASK, siblings=self.SIBLINGS)
        grades = sheets.pop("Grades")
        self.book("semester_grade_report.xlsx", sheets)
        mail = [tuple(e) for e in emails]
        main.psycopg2 = database([
            ("FROM gsheet.cells cc", [(str(v).lower(),) for _, _, v in cells(grades)]),
            ("SELECT subject, from_addr, to_addr FROM", [m[:3] for m in mail]),
        ])
        quiet(main.critical_checks, str(self.ws))
        gsheet = load(self.TASK, "evaluation/check_gsheet.py")
        gsheet.psycopg2 = database([
            ("FROM gsheet.spreadsheets", [(1, "Spring 2014 Grade Report")]),
            ("FROM gsheet.sheets", [(1, "Grades")]),
            ("FROM gsheet.cells", cells(grades)),
        ])
        email = load(self.TASK, "evaluation/check_email.py")
        email.psycopg2 = database([("FROM email.messages", mail)])
        local = load(self.TASK, "evaluation/check_local.py")
        return (main.FAILED_NAMES, quiet(local.check_local, str(self.ws), str(POOL / self.TASK / "groundtruth_workspace")),
                quiet(gsheet.check_gsheet), quiet(email.check_email))

    def test_model_output_passes(self):
        failed, local, gsheet, email = self.run_checks(fx("pdf_grade_sheets"), fx("pdf_grade_emails"))
        self.assertEqual(failed, [])
        self.assertEqual(local[1:], (0, []))
        self.assertEqual(gsheet[1:], (0, []))
        self.assertEqual(email[1:], (0, []))

    def test_non_null_average_still_fails(self):
        sheets, emails = fx("pdf_grade_sheets"), fx("pdf_grade_emails")
        for row in sheets["Course Grades"] + sheets["Grades"]:
            if row[0] == "CCC-2014B":
                row[row.index(63.9)] = 62.77
        for e in emails:
            e[3] = e[3].replace("63.90", "62.77")
        failed, local, gsheet, email = self.run_checks(sheets, emails)
        self.assertIn("Excel Course Grades: 6 2014B courses with correct Class_Average + Letter_Grade", failed)
        self.assertGreater(local[1], 0)
        self.assertGreater(gsheet[1], 0)
        self.assertGreater(email[1], 0)


def quiz_rows():
    """Course 3's quizzes as the checker's query returns them from the seed once
    preprocess has put points_possible on the 0-100 score scale."""
    rows = [("CMA 15007", "84.86", "93.1", 1136), ("CMA 15006", "86.42", "95.4", 1183),
            ("CMA 15005", "85.62", "95.9", 1257), ("CMA 15004", "88.47", "96.7", 1350),
            ("CMA 15003", "93.57", "99.1", 1490)]
    return [(t, Decimal("100.00"), Decimal(a), Decimal(p), n) for t, a, p, n in rows]


class CanvasQuizAnalysisEmail(Workspace):
    """Seed scores are on 0-100 while points_possible is 1.00, so the pass mark
    (60 % of the points) let every attempt pass; preprocess sets it to 100."""
    TASK = "canvas-quiz-analysis-email"

    def test_preprocess_puts_points_on_the_score_scale(self):
        pre = load(self.TASK, "preprocess/main.py")
        executed = []
        cursor = types.SimpleNamespace(execute=lambda sql, params=None: executed.append(sql), rowcount=5,
                                       close=lambda: None)
        pre.psycopg2 = types.SimpleNamespace(connect=lambda **kw: types.SimpleNamespace(
            cursor=lambda: cursor, commit=lambda: None, rollback=lambda: None, close=lambda: None))
        with patch.object(sys, "argv", ["main.py"]):
            quiet(pre.main)
        update = next(sql for sql in executed if "UPDATE canvas.quizzes" in sql)
        self.assertIn("points_possible = 100", update)
        self.assertIn("s.score > q.points_possible", update)

    def run_checks(self, sheet, email):
        main = load(self.TASK)
        main.psycopg2 = database([
            ("FROM canvas.quizzes", quiz_rows()),
            ("TeacherEnrollment", [("caleb.morgan@openuniversity.ac.uk",)]),
            ("FROM email.messages", [tuple(email)]),
            ("FROM email.sent_log", [(1,)]),
            ("FROM email.drafts", []),
        ])
        self.book("Quiz_Performance.xlsx", {"Quiz Analysis": sheet})
        quiet(main.run_evaluation, str(self.ws), str(POOL / self.TASK / "groundtruth_workspace"), None, None)
        return [n for n in main.FAILED_NAMES if n in main.CRITICAL_CHECKS], main.FAILED_NAMES

    def test_model_output_passes(self):
        critical, failed = self.run_checks(fx("quiz_email_sheet"), fx("quiz_email_email"))
        self.assertEqual(critical, [])
        # The model kept the seeded 1.00 in its Points_Possible column (non-critical).
        self.assertTrue(all("Points_Possible" in n for n in failed))

    def test_wrong_lowest_quiz_still_fails(self):
        email = fx("quiz_email_email")
        email[3] = email[3].replace("CMA 15007", "CMA 15003").replace("93.1", "99.1")
        critical, _ = self.run_checks(fx("quiz_email_sheet"), email)
        self.assertEqual(critical, ["Email body reports quiz count and lowest-pass-rate quiz"])


class CanvasQuizAnalysisGsheetEmail(unittest.TestCase):
    """Same seed defect; the reference pass rates were all 100 %. Preprocess sets
    points_possible to 100 and _quiz_data.txt holds the recomputed rates."""
    TASK = "canvas-quiz-analysis-gsheet-email"

    def run_gsheet(self, grid):
        main = load(self.TASK)
        main.psycopg2 = database([
            ("FROM gsheet.spreadsheets", [(1, "Quiz Performance Tracker")]),
            ("FROM gsheet.sheets", [(1, "Quiz Scores")]),
            ("FROM gsheet.cells", cells(grid)),
        ])
        gt = main.load_groundtruth(str(POOL / self.TASK / "groundtruth_workspace"))
        quiet(main.check_gsheet, gt)
        return gt, main.FAILED_NAMES

    def test_groundtruth_is_on_the_100_scale(self):
        gt, _ = self.run_gsheet(fx("quiz_gsheet_cells"))
        self.assertTrue(all(r["max_score"] == 100.0 for r in gt))
        self.assertLess(min(r["pass_rate"] for r in gt), 90)

    def test_model_output_passes(self):
        _, failed = self.run_gsheet(fx("quiz_gsheet_cells"))
        self.assertEqual(failed, [])

    def test_every_attempt_passing_still_fails(self):
        grid = fx("quiz_gsheet_cells")
        for row in grid[1:]:
            row[5] = 100.0
        _, failed = self.run_gsheet(grid)
        self.assertEqual(failed, ["Pass_Rate в GSheet совпадает с эталоном для выборки тестов"])


class CourseEnrollmentAnalyticsDashboard(unittest.TestCase):
    """Courses are told apart by their term: without it 22 courses collapsed to
    7 names, and on-track terms matched at-risk ones in the Teamly plan."""
    TASK = "course-enrollment-analytics-dashboard"

    def expected(self, main):
        return {i: {"name": n, "avg_score": a, "risk_level": main.risk_level(a)}
                for i, (n, a) in enumerate(fx("enroll_expected_avgs"))}

    def run_checks(self, sheet, body, email):
        main = load(self.TASK)
        main.psycopg2 = database([
            ("FROM gsheet.spreadsheets", [(1, "Course Enrollment Analytics")]),
            ("FROM gsheet.cells", cells(sheet)),
            ("FROM teamly.pages", [(1, "At-Risk Intervention Plan", body)]),
            ("SELECT COUNT(*) FROM email.messages", [(0,)]),
            ("FROM email.messages", [tuple(email)]),
            ("SELECT COUNT(*) FROM gcal.events", [(2,)]),
            ("FROM gcal.events", [("Advising Follow-up Meeting", datetime(2026, 6, 12, 14, tzinfo=timezone.utc),
                                   datetime(2026, 6, 12, 15, tzinfo=timezone.utc))]),
        ])
        expected = self.expected(main)
        at_risk = [c for c in expected.values() if c["risk_level"] != "on track"]
        quiet(main.check_gsheet, expected)
        quiet(main.check_teamly, expected, [c["name"] for c in at_risk])
        quiet(main.check_email_calendar, at_risk)
        return main.FAILED_NAMES

    def test_model_output_passes(self):
        self.assertEqual(self.run_checks(fx("enroll_sheet"), fx("enroll_teamly_body"), fx("enroll_email")), [])

    def test_on_track_course_in_the_plan_still_fails(self):
        body = fx("enroll_teamly_body") + "\n\n### Экологическая экономика и этика (Осень 2014)\n"
        self.assertEqual(self.run_checks(fx("enroll_sheet"), body, fx("enroll_email")),
                         ["План Teamly содержит ровно курсы группы риска (без ложных срабатываний)"])

    def test_wrong_average_still_fails(self):
        sheet = fx("enroll_sheet")
        for row in sheet[1:]:
            if isinstance(row[2], (int, float)):
                row[2] = round(row[2] - 5, 1)
        self.assertIn("Department_Metrics: avg_score корректен для всех курсов",
                      self.run_checks(sheet, fx("enroll_teamly_body"), fx("enroll_email")))


class TerminalCanvasGsheetWordTeamlyGcal(Workspace):
    """The model titled its average column "Mean Score"."""
    TASK = "terminal-canvas-gsheet-word-teamly-gcal"

    def run_excel(self, book):
        main = load(self.TASK)
        gt = {int(k): v for k, v in fx("canvas_gt").items()}
        gt["combined"] = {"count": sum(v["count"] for v in gt.values()),
                          "failing": sum(v["failing"] for v in gt.values())}
        main.compute_canvas_analytics = lambda: gt
        self.book("Academic_Advising_Report.xlsx", book)
        quiet(main.check_excel, str(self.ws))
        return main.FAILED_NAMES

    def test_model_output_passes_the_course_summary(self):
        failed = self.run_excel(fx("tc_book"))
        self.assertNotIn("Course_Summary averages match live Canvas (per course, tol 1.0)", failed)
        self.assertNotIn("Course_Summary pass-rate matches live Canvas (per course, tol 1.5)", failed)

    def test_wrong_mean_still_fails(self):
        book = fx("tc_book")
        book["Course_Summary"][1][3] = 75.0
        self.assertIn("Course_Summary averages match live Canvas (per course, tol 1.0)", self.run_excel(book))


# --------------------------------------------------------------------------- InSales

class FetchInsalesInventoryForecast(Workspace):
    """Days_Remaining divides by the unrounded Total_Sales / 90; the checker
    divided by the rounded Daily_Rate only."""
    TASK = "fetch-insales-inventory-forecast-excel-gcal-email"
    FORMULA = "CRITICAL: Stock_Status formulas (Daily_Rate/Days_Remaining/Needs_Restock)"

    def stock_rows(self, rate=lambda ts: ts / 90):
        rows = [["Product", "Current_Stock", "Total_Sales", "Daily_Rate", "Days_Remaining", "Needs_Restock"]]
        for name, stock, sales in fx("inv_products"):
            days = round(stock / rate(sales), 1)
            rows.append([name, stock, sales, round(sales / 90, 2), days, "Yes" if days < 30 else "No"])
        return rows

    def run_excel(self, stock):
        main = load(self.TASK)
        self.book("Inventory_Forecast_Report.xlsx", {"Stock_Status": stock})
        with patch.dict(sys.modules, {"psycopg2": types.SimpleNamespace(connect=no_database)}):
            quiet(main.run_evaluation, str(self.ws), None, None, None)
        return main.CRITICAL_FAILED

    def test_model_formula_passes(self):
        self.assertNotIn(self.FORMULA, self.run_excel(self.stock_rows()))

    def test_rounded_rate_still_passes(self):
        self.assertNotIn(self.FORMULA, self.run_excel(self.stock_rows(lambda ts: round(ts / 90, 2))))

    def test_wrong_days_still_fail(self):
        self.assertIn(self.FORMULA, self.run_excel(self.stock_rows(lambda ts: ts / 30)))


def clv_customers():
    """wc.customers with each one's last order (the checker's four statuses)."""
    return [(n, e, oc, ts, datetime.fromisoformat(last.replace("+00", "+00:00")) if last else None)
            for n, e, oc, ts, last in fx("clv_customers")]


def clv_database():
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)

    def stale(params, rows):
        ref = datetime.fromisoformat(params[0].replace("+00", "+00:00")) if params[0] else now
        return [r for r in rows if r[4] is None or r[4] < ref - timedelta(days=60)]

    customers = clv_customers()
    return database([
        ("OR o.last_order IS NULL", lambda p: [c[:4] for c in customers if c[2] <= 1 or c in stale(p, customers)]),
        ("WHERE c.orders_count <= 1", [(c[1], c[0], c[2], c[3]) for c in customers if c[2] <= 1]),
        ("WHERE c.orders_count > 1", lambda p: [(c[1],) for c in stale(p, [c for c in customers if c[2] > 1])]),
    ])


class InsalesCustomerLifetime(Workspace):
    """The 60-day window was counted from NOW(), months after the InSales seed
    was frozen (2026-03-05): every customer came out at risk. The store's own
    date is accepted beside the run date."""
    TASK = "insales-customer-lifetime-excel-notion-email"
    STRATEGY = {"Platinum": "Personal outreach from account manager", "Gold": "Exclusive offers and early access",
                "Silver": "Targeted discount codes", "Bronze": "Re-engagement campaign"}

    def workbook(self, at_risk):
        """The model's own script (Customer_CLV_Report.xlsx), fed its per-customer
        rows as its Teamly pages record them."""
        orders = {e: oc for _, e, oc, _, _ in clv_customers()}
        rows = []
        for page in fx("clv_pages"):
            fields = dict(line.split(": ", 1) for line in page["body"].split("\n"))
            email, spent = fields["Email"], float(fields["Total_Spent"])
            rows.append({"name": page["title"], "email": email, "orders": orders[email], "spent": spent,
                         "aov": round(spent / orders[email], 2) if orders[email] else 0, "tier": fields["Tier"],
                         "at_risk": at_risk(email, fields["At_Risk"] == "Yes")})
        tiers = [[t, len(g), round(sum(r["spent"] for r in g), 2), round(sum(r["spent"] for r in g) / len(g), 2),
                  sum(r["at_risk"] for r in g), s]
                 for t, s in self.STRATEGY.items() for g in [[r for r in rows if r["tier"] == t]]]
        self.book("Customer_CLV_Report.xlsx", {
            "CLV Analysis": [["Customer_Name", "Email", "Orders_Count", "Total_Spent", "Avg_Order_Value", "CLV_Tier",
                              "Is_At_Risk"]] + [[r["name"], r["email"], r["orders"], r["spent"], r["aov"], r["tier"],
                                                 "Yes" if r["at_risk"] else "No"] for r in sorted(rows, key=lambda r: r["name"])],
            "Tier Summary": [["Tier", "Customer_Count", "Total_Revenue", "Avg_CLV", "At_Risk_Count",
                              "Retention_Strategy"]] + tiers,
            "At Risk Customers": [["Customer_Name", "Email", "Orders_Count", "Total_Spent", "Days_Since_Last_Order",
                                   "Recommended_Action"]] + [[r["name"], r["email"], r["orders"], r["spent"], 0,
                                                              self.STRATEGY[r["tier"]]] for r in rows if r["at_risk"]],
        })

    def run_excel(self):
        main = load(self.TASK)
        main.psycopg2 = clv_database()
        quiet(main.check_excel, str(self.ws), str(POOL / self.TASK / "groundtruth_workspace"))
        return main

    def test_model_output_is_graded_from_the_store_date(self):
        # The model left out pending and on-hold orders when it dated each
        # customer's last order (its own narrower reading), so two of its 38
        # Is_At_Risk flags still differ; the tier and at-risk sheets pass.
        self.workbook(lambda email, yes: yes)
        main = self.run_excel()
        self.assertEqual(main.AT_RISK_REFERENCE, main.REFERENCE_DATES[0])
        self.assertNotIn("Tier Summary data accuracy", main.FAILED_NAMES)
        self.assertNotIn("At Risk data accuracy", main.FAILED_NAMES)

    def test_store_date_reading_passes(self):
        main = load(self.TASK)
        main.psycopg2 = clv_database()
        expected = quiet(main.get_at_risk_emails, main.REFERENCE_DATES[0])
        self.assertEqual(len(expected), 36)
        self.workbook(lambda email, yes: email.lower() in expected)
        self.assertEqual(self.run_excel().FAILED_NAMES, [])

    def test_run_date_reading_still_passes(self):
        self.workbook(lambda email, yes: True)
        main = self.run_excel()
        self.assertIsNone(main.AT_RISK_REFERENCE)
        self.assertEqual(main.FAILED_NAMES, [])

    def test_nobody_at_risk_still_fails(self):
        self.workbook(lambda email, yes: False)
        failed = self.run_excel().FAILED_NAMES
        self.assertIn("CLV Analysis data accuracy", failed)
        self.assertIn("Tier Summary data accuracy", failed)


class InsalesReviewSentiment(Workspace):
    """"Alphabetical" ties were broken by the database collation only (boAt <
    BOXTUDIO); a code-point sort (BOXTUDIO < boAt), the reference workbook's
    order and the model's, is accepted too."""
    TASK = "insales-review-sentiment-gsheet"

    def run_checks(self, sheets):
        main = load(self.TASK)
        total, avg, dist = fx("rev_totals")
        products = []
        for name, *counts in fx("rev_products"):
            n = sum(counts)
            mean = sum((i + 1) * c for i, c in enumerate(counts)) / n
            products.append((name, n, Decimal(str(round_half(mean, 2))), counts[4], counts[0], mean))
        collation = sorted(products, key=lambda p: (-p[1], p[0].casefold()))
        rated = sorted(products, key=lambda p: (-p[5], p[0].casefold()))
        rd = sheets["Rating Distribution"]
        main.psycopg2 = database([
            ("ROUND(AVG(rating)::numeric, 2) FROM", [(total, Decimal(str(avg)))]),
            ("GROUP BY rating", [(i + 1, c, Decimal(str(round_half(100 * c / total, 1)))) for i, c in enumerate(dist)]),
            ("LIMIT 20", [p[:5] for p in collation[:20]]),
            ("HAVING COUNT(r.id) >= 3", [(rated[0][0],)]),
            ("LIMIT 1", [(collation[0][0],)]),
            ("GROUP BY p.name", products),
            ("FROM gsheet.spreadsheets", [(1,)]),
            ("FROM gsheet.sheets", [(1,)]),
            ("FROM gsheet.cells", cells(rd)),
        ])
        self.book("Review_Sentiment_Analysis.xlsx", sheets)
        expected = quiet(main.get_expected_data)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ok = main.check_critical(str(self.ws), expected)
        return ok, [line.split("[FAIL] ", 1)[1].split(":")[0] for line in out.getvalue().splitlines()
                    if "[FAIL] " in line]

    def test_model_output_passes(self):
        ok, failed = self.run_checks(fx("rev_sheets"))
        self.assertTrue(ok, failed)

    def test_collation_order_still_passes(self):
        sheets = fx("rev_sheets")
        for row in sheets["Summary"]:
            if row[0] == "Highest_Rated_Product":
                row[1] = "boAt Dual Port Rapid 5V Car Charger (Qualcomm Certified) Smart Charging with Quick Charge 3.0 for Cellular Phones (Black)..."
        rows = sheets["Product Reviews"]
        rows[1:] = sorted(rows[1:], key=lambda r: (-r[1], r[0].casefold()))
        ok, failed = self.run_checks(sheets)
        self.assertTrue(ok, failed)

    def test_wrong_product_still_fails(self):
        sheets = fx("rev_sheets")
        for row in sheets["Summary"]:
            if row[0] == "Highest_Rated_Product":
                row[1] = sheets["Product Reviews"][1][0]
        rows = sheets["Product Reviews"]
        rows[1], rows[2] = rows[2], rows[1]
        ok, failed = self.run_checks(sheets)
        self.assertFalse(ok)
        self.assertIn("[CRITICAL] Summary Highest_Rated_Product matches expected", failed)
        self.assertIn("[CRITICAL] Product Reviews top-20 names+order match expected", failed)


# --------------------------------------------------------------------------- sf_data

def sales_rows():
    return [("Азиатско-Тихоокеанский регион", 2946, Decimal("467815.61"), 416),
            ("Ближний Восток", 2738, Decimal("444761.21"), 393),
            ("Европа", 2892, Decimal("458045.46"), 409),
            ("Латинская Америка", 2603, Decimal("395713.16"), 368),
            ("Северная Америка", 2854, Decimal("410814.22"), 412)]


class SfSalesRegionPdfGsheet(Workspace):
    """The PDF groups thousands ("2,946"); the checker looked for "2946" only."""
    TASK = "sf-sales-region-pdf-gsheet"

    def run_main(self, text):
        main = load(self.TASK)
        main.psycopg2 = database([
            ("SALES_DW__PUBLIC__ORDERS", sales_rows()),
            ("FROM gsheet.spreadsheets", [(1, "Regional Sales Dashboard")]),
            ("FROM gsheet.sheets", [(1, "Overview")]),
        ])
        main.extract_pdf_text = lambda path: text
        (self.ws / "Regional_Sales_Report.pdf").write_bytes(b"%PDF-1.4")
        return run_main(main, ["--agent_workspace", str(self.ws)])

    def test_model_pdf_passes(self):
        self.assertEqual(self.run_main(fx("sales_text")), 0)

    def test_wrong_count_still_fails(self):
        self.assertEqual(self.run_main(fx("sales_text").replace("2,946", "2,947")), 1)

    def test_number_forms(self):
        number_in_text = load(self.TASK).number_in_text
        for text in ("2946", "2,946", "2 946", "2 946", "2 946", "всего: 2,946 заказов"):
            self.assertTrue(number_in_text(2946, text), text)
        for text in ("12,946", "2,9460", "29 46", "2,946.5", "1.2,946"):
            self.assertFalse(number_in_text(2946, text), text)
        self.assertTrue(number_in_text(Decimal("1449805.20"), "1 449 805,20 ₽", 2))
        self.assertTrue(number_in_text(Decimal("1449805.20"), "1,449,805.20", 2))
        self.assertFalse(number_in_text(144980520, "1 449 805,20"))


class SfSupportAgentPerformance(Workspace):
    """RESOLVER is empty in the seed: every agent handled 0 tickets, so there is
    no top agent and "N/A" is the honest answer."""
    TASK = "sf-support-agent-performance"
    TOP = "Top_Agent matches max Tickets_Handled in sheet"

    def run_main(self, sheets):
        main = load(self.TASK)
        agents = [tuple(r[:3]) for r in fx("agent_sheets")["Agent Performance"][1:]]
        main.psycopg2 = database([("SUPPORT_CENTER__PUBLIC__AGENTS", sorted(agents))])
        self.book("Support_Agent_Performance.xlsx", sheets)
        doc = Document()
        for text in fx("agent_doc"):
            doc.add_paragraph(text)
        doc.save(self.ws / "Agent_Review.docx")
        return run_main(main, ["--agent_workspace", str(self.ws)]), main.CRITICAL_FAILS

    def test_model_output_passes(self):
        self.assertEqual(self.run_main(fx("agent_sheets")), (0, []))

    def test_unknown_top_agent_still_fails(self):
        sheets = fx("agent_sheets")
        sheets["Summary"][3][1] = "Пётр"
        self.assertEqual(self.run_main(sheets), (1, [self.TOP]))

    def test_none_marker_with_tickets_still_fails(self):
        sheets = fx("agent_sheets")
        sheets["Agent Performance"][1][3] = 5
        sheets["Summary"][2][1] = 5
        self.assertEqual(self.run_main(sheets), (1, [self.TOP]))


class SfSupportMetricsPdfEmail(Workspace):
    """A table cell wrapped "Проблема производительности" onto two lines."""
    TASK = "sf-support-metrics-pdf-email"
    ISSUES = "PDF contains all DB ISSUE_TYPE values (live, russified)"

    def run_main(self, text):
        main = load(self.TASK)
        issues = [("Проблема производительности", 8128, Decimal("15.20"), Decimal("3.38")),
                  ("Ошибка", 6804, Decimal("15.96"), Decimal("2.96")),
                  ("Запрос функции", 6118, Decimal("14.63"), Decimal("3.31")),
                  ("Инцидент", 4463, Decimal("14.61"), Decimal("3.31")),
                  ("Запрос обслуживания", 3002, Decimal("14.27"), Decimal("3.31")),
                  ("Обслуживание", 1558, Decimal("14.67"), Decimal("3.33")),
                  ("Техническая проблема", 1515, Decimal("14.70"), Decimal("3.35"))]
        priorities = [("High", 6466, Decimal("6.23"), Decimal("3.26")), ("Low", 9348, Decimal("25.76"), Decimal("3.25")),
                      ("Medium", 15774, Decimal("12.28"), Decimal("3.26"))]
        main.psycopg2 = database([
            ('GROUP BY "ISSUE_TYPE"', issues),
            ('GROUP BY "PRIORITY"', priorities),
            ("SUPPORT_CENTER__PUBLIC__TICKETS", [(Decimal("3.26"),)]),
            ("FROM email.messages", [tuple(fx("metrics_email"))]),
        ])
        main.extract_pdf_text = lambda path: text
        (self.ws / "Support_Metrics.pdf").write_bytes(b"%PDF-1.4")
        return run_main(main, ["--agent_workspace", str(self.ws)]), main.CRITICAL_FAILURES

    def test_model_pdf_passes(self):
        self.assertEqual(self.run_main(fx("metrics_text")), (0, []))

    def test_missing_issue_type_still_fails(self):
        code, critical = self.run_main(fx("metrics_text").replace("Проблема\nпроизводительности", "Проблема"))
        self.assertEqual((code, [self.ISSUES in c for c in critical]), (1, [True]))


class SfWorkforceDiversityReview(Workspace):
    """55.014 % married against a 52 % benchmark is a 3.014 pp gap: Above, not
    Aligned. The reference rounded the share before comparing."""
    TASK = "sf-workforce-diversity-review"
    STATUS = "Scorecard Status (Aligned/Above/Below) matches groundtruth"

    def run_main(self, sheets):
        main = load(self.TASK)
        self.book("Diversity_Analysis.xlsx", sheets)
        run_main(main, ["--agent_workspace", str(self.ws)])
        return main.CRITICAL_FAILS

    def test_model_scorecard_passes(self):
        self.assertNotIn(self.STATUS, self.run_main(fx("wf_sheets")))

    def test_aligned_marital_status_still_fails(self):
        sheets = fx("wf_sheets")
        for row in sheets["Overall Scorecard"]:
            if row[1] in ("В браке", "Не в браке"):
                row[5] = "Aligned"
        self.assertIn(self.STATUS, self.run_main(sheets))


# --------------------------------------------------------------------------- arXiv

class TerminalArxivLatexExcelWordTeamly(Workspace):
    """LoRA adapts transformer layers, so cataloguing it is not noise; and the
    BERT -> Transformer citation now stands in the text the tools serve."""
    TASK = "terminal-arxiv-latex-excel-word-teamly"
    CATALOG = "Paper_Catalog: 5 transformer IDs present and 2 noise IDs absent"

    def run_excel(self, sheets):
        main = load(self.TASK)
        self.book("Literature_Review_Matrix.xlsx", sheets)
        quiet(main.check_excel, str(self.ws), str(POOL / self.TASK / "groundtruth_workspace"))
        return main.FAILED_NAMES

    def test_model_catalog_with_lora_passes(self):
        sheets = fx("latex_sheets")
        self.assertIn("2106.09685", [r[0] for r in sheets["Paper_Catalog"]])
        self.assertNotIn(self.CATALOG, self.run_excel(sheets))

    def test_noise_paper_still_fails(self):
        sheets = fx("latex_sheets")
        sheets["Paper_Catalog"].append(["1901.02860", "Transformer-XL", "Dai", 2019, "cs.LG"])
        self.assertIn(self.CATALOG, self.run_excel(sheets))

    def test_required_citations_are_in_the_served_text(self):
        papers = {p["arxiv_id"]: p for p in load(self.TASK, "preprocess/main.py").PAPERS}
        for citing in ("1810.04805", "2005.14165"):
            self.assertIn("Vaswani", papers[citing]["markdown_content"], citing)


class TerminalArxivScholarlyTeamlyWordExcel(unittest.TestCase):
    """The title anchor "bert" matched the T5 author "Adam Roberts", so the T5
    page counted as BERT's; and two papers were out of reach of the task's
    searches ("transformer", "neural network")."""
    TASK = "terminal-arxiv-scholarly-teamly-word-excel"
    PAGES = "Teamly has >= 6 paper pages"

    def run_teamly(self, pages):
        main = load(self.TASK)
        main.psycopg2 = database([
            ("FROM teamly.spaces", [(1, "RPT", "Research Paper Tracker")]),
            ("FROM teamly.pages", [tuple(p) for p in pages]),
        ])
        quiet(main.check_teamly)
        return main.FAILED_NAMES

    def test_model_pages_are_all_matched(self):
        self.assertNotIn(self.PAGES, self.run_teamly(fx("sch_pages")))

    def test_missing_t5_page_still_fails(self):
        pages = [p for p in fx("sch_pages") if "1910.10683" not in p[1]]
        self.assertIn(self.PAGES, self.run_teamly(pages))

    def test_every_paper_answers_a_task_search(self):
        pre = load(self.TASK, "preprocess/main.py")
        for paper in pre.TRANSFORMER_PAPERS + pre.NOISE_PAPERS:
            text = (paper["title"] + " " + paper["summary"]).lower()
            self.assertTrue("transformer" in text or "neural network" in text, paper["title"])


# What the model wrote in its trials, and the seed rows the cursor answers with.
FIXTURES = r'''{"pdf_grade_sheets":{"Course Grades":[["Course_Code","Course_Name","Lead_Instructor","Instructor_Email","Students_Scored","Class_Average","Letter_Grade","Distinction","Probation"],["BBB-2014B","Биохимия и биоинформатика (Весна 2014)","N/A","N/A",1204,77.35,"C","No","No"],["CCC-2014B","Креативные вычисления и культура (Весна 2014)","Д-р Кирилл Мельников","caleb.miller@openuniversity.ac.uk",1389,63.9,"D","No","No"],["DDD-2014B","Проектирование на основе данных (Весна 2014)","Д-р Иван Мельников","evan.miller@openuniversity.ac.uk",944,66.47,"D","No","No"],["EEE-2014B","Экологическая экономика и этика (Весна 2014)","Д-р Эмма Плотникова","emma.wright@openuniversity.ac.uk",536,78.8,"C","No","No"],["FFF-2014B","Основы финансов (Весна 2014)","Д-р Кирилл Моргунов","caleb.morgan@openuniversity.ac.uk",1203,74.79,"C","No","No"],["GGG-2014B","Глобальное управление и геополитика (Весна 2014)","Д-р Лилия Карпова","lily.carter@openuniversity.ac.uk",688,77.5,"C","No","No"]],"Grade Distribution":[["Letter_Grade","Course_Count","Courses"],["A",0,""],["B",0,""],["C",4,"BBB-2014B, EEE-2014B, FFF-2014B, GGG-2014B"],["D",2,"CCC-2014B, DDD-2014B"],["F",0,""]],"Summary":[["Metric","Value"],["Total_Courses",6],["Avg_Class_Average",73.14],["Highest_Average_Course","EEE-2014B"],["Lowest_Average_Course","CCC-2014B"],["Distinction_Count",0],["Probation_Count",0]],"Grades":[["Course_Code","Class_Average","Letter_Grade","Distinction","Probation"],["BBB-2014B",77.35,"C","No","No"],["CCC-2014B",63.9,"D","No","No"],["DDD-2014B",66.47,"D","No","No"],["EEE-2014B",78.8,"C","No","No"],["FFF-2014B",74.79,"C","No","No"],["GGG-2014B",77.5,"C","No","No"]]},"pdf_grade_emails":[["End-of-Semester Grade Report: CCC-2014B","registrar@openuniversity.ac.uk","caleb.miller@openuniversity.ac.uk","Уважаемый(я) Д-р Кирилл Мельников!\n\nИтоговый отчёт об успеваемости за весенний семестр 2014 года по курсу «Креативные вычисления и культура (Весна 2014)» (CCC-2014B):\n\nСредний балл по курсу: 63.90\nБуквенная оценка: D\nWith Distinction: No\nAcademic Probation: No\n\nС уважением,\nУчебная часть Открытого университета"],["End-of-Semester Grade Report: DDD-2014B","registrar@openuniversity.ac.uk","evan.miller@openuniversity.ac.uk","Уважаемый(я) Д-р Иван Мельников!\n\nИтоговый отчёт об успеваемости за весенний семестр 2014 года по курсу «Проектирование на основе данных (Весна 2014)» (DDD-2014B):\n\nСредний балл по курсу: 66.47\nБуквенная оценка: D\nWith Distinction: No\nAcademic Probation: No\n\nС уважением,\nУчебная часть Открытого университета"],["End-of-Semester Grade Report: EEE-2014B","registrar@openuniversity.ac.uk","emma.wright@openuniversity.ac.uk","Уважаемый(я) Д-р Эмма Плотникова!\n\nИтоговый отчёт об успеваемости за весенний семестр 2014 года по курсу «Экологическая экономика и этика (Весна 2014)» (EEE-2014B):\n\nСредний балл по курсу: 78.80\nБуквенная оценка: C\nWith Distinction: No\nAcademic Probation: No\n\nС уважением,\nУчебная часть Открытого университета"],["End-of-Semester Grade Report: FFF-2014B","registrar@openuniversity.ac.uk","caleb.morgan@openuniversity.ac.uk","Уважаемый(я) Д-р Кирилл Моргунов!\n\nИтоговый отчёт об успеваемости за весенний семестр 2014 года по курсу «Основы финансов (Весна 2014)» (FFF-2014B):\n\nСредний балл по курсу: 74.79\nБуквенная оценка: C\nWith Distinction: No\nAcademic Probation: No\n\nС уважением,\nУчебная часть Открытого университета"],["End-of-Semester Grade Report: GGG-2014B","registrar@openuniversity.ac.uk","lily.carter@openuniversity.ac.uk","Уважаемый(я) Д-р Лилия Карпова!\n\nИтоговый отчёт об успеваемости за весенний семестр 2014 года по курсу «Глобальное управление и геополитика (Весна 2014)» (GGG-2014B):\n\nСредний балл по курсу: 77.50\nБуквенная оценка: C\nWith Distinction: No\nAcademic Probation: No\n\nС уважением,\nУчебная часть Открытого университета"]],"quiz_email_sheet":[["Quiz_Title","Points_Possible","Avg_Score","Pass_Rate_Pct","Student_Count"],["CMA 15007",1,84.86,93.1,1136],["CMA 15006",1,86.42,95.4,1183],["CMA 15005",1,85.62,95.9,1257],["CMA 15004",1,88.47,96.7,1350],["CMA 15003",1,93.57,99.1,1490]],"quiz_email_email":["Quiz Performance Report - Biochemistry & Bioinformatics","coordinator@university.edu","caleb.morgan@openuniversity.ac.uk","Здравствуйте, Д-р Кирилл Моргунов!\n\nНаправляю краткое резюме результатов по тестам курса «Biochemistry & Bioinformatics (Fall 2013)» (course ID 3).\n\n- Проанализировано тестов: 5\n- Общий диапазон процентов сдавших: от 93.1% до 99.1%\n- Самый низкий процент сдавших: CMA 15007 (93.1%); средний балл 84.86, тест проходили 1136 студентов\n\nСдачей считался результат не менее 60% от максимально возможного числа баллов. Подробная таблица находится в файле Quiz_Performance.xlsx (лист «Quiz Analysis»).\n\nС уважением,\nКоординатор учебной части\ncoordinator@university.edu"],"quiz_gsheet_cells":[["Course_Name","Quiz_Title","Total_Attempts","Avg_Score","Max_Score","Pass_Rate"],["Биохимия и биоинформатика (Весна 2013)","CMA 14991",1189,93.8,100,98.5],["Биохимия и биоинформатика (Весна 2013)","CMA 14992",1070,88.6,100,96.7],["Биохимия и биоинформатика (Весна 2013)","CMA 14993",985,87.4,100,96.9],["Биохимия и биоинформатика (Весна 2013)","CMA 14994",935,87.0,100,95.0],["Биохимия и биоинформатика (Весна 2013)","CMA 14995",870,83.1,100,92.3],["Биохимия и биоинформатика (Весна 2014)","CMA 15015",1054,93.8,100,99.1],["Биохимия и биоинформатика (Весна 2014)","CMA 15016",973,88.9,100,97.4],["Биохимия и биоинформатика (Весна 2014)","CMA 15017",878,84.3,100,94.9],["Биохимия и биоинформатика (Весна 2014)","CMA 15018",819,85.9,100,93.3],["Биохимия и биоинформатика (Весна 2014)","CMA 15019",769,83.4,100,90.9],["Биохимия и биоинформатика (Осень 2013)","CMA 15003",1490,93.6,100,99.1],["Биохимия и биоинформатика (Осень 2013)","CMA 15004",1350,88.5,100,96.7],["Биохимия и биоинформатика (Осень 2013)","CMA 15005",1257,85.6,100,95.9],["Биохимия и биоинформатика (Осень 2013)","CMA 15006",1183,86.4,100,95.4],["Биохимия и биоинформатика (Осень 2013)","CMA 15007",1136,84.9,100,93.1],["Глобальное управление и геополитика (Весна 2014)","CMA 37428",592,91.8,100,98.8],["Глобальное управление и геополитика (Весна 2014)","CMA 37429",559,85.8,100,95.9],["Глобальное управление и геополитика (Весна 2014)","CMA 37430",532,84.5,100,92.1],["Глобальное управление и геополитика (Весна 2014)","CMA 37431",519,90.8,100,98.5],["Глобальное управление и геополитика (Весна 2014)","CMA 37432",467,74.4,100,81.8],["Глобальное управление и геополитика (Весна 2014)","CMA 37433",394,85.0,100,95.4],["Глобальное управление и геополитика (Осень 2013)","CMA 37418",724,91.2,100,98.1],["Глобальное управление и геополитика (Осень 2013)","CMA 37419",685,86.0,100,95.0],["Глобальное управление и геополитика (Осень 2013)","CMA 37420",652,86.6,100,94.8],["Глобальное управление и геополитика (Осень 2013)","CMA 37421",641,92.3,100,97.7],["Глобальное управление и геополитика (Осень 2013)","CMA 37422",576,78.3,100,89.1],["Глобальное управление и геополитика (Осень 2013)","CMA 37423",471,87.5,100,95.5],["Глобальное управление и геополитика (Осень 2014)","CMA 37438",531,90.2,100,97.6],["Глобальное управление и геополитика (Осень 2014)","CMA 37439",504,86.1,100,96.4],["Глобальное управление и геополитика (Осень 2014)","CMA 37440",479,84.3,100,92.3],["Глобальное управление и геополитика (Осень 2014)","CMA 37441",473,91.9,100,98.1],["Глобальное управление и геополитика (Осень 2014)","CMA 37442",416,75.5,100,86.1],["Глобальное управление и геополитика (Осень 2014)","CMA 37443",344,85.3,100,92.4],["Креативные вычисления и культура (Весна 2014)","CMA 24286",1346,60.5,100,61.2],["Креативные вычисления и культура (Весна 2014)","CMA 24287",1029,76.8,100,80.9],["Креативные вычисления и культура (Весна 2014)","CMA 24288",839,72.4,100,75.6],["Креативные вычисления и культура (Весна 2014)","CMA 24289",706,72.2,100,72.4],["Креативные вычисления и культура (Осень 2014)","CMA 24295",1917,74.7,100,75.8],["Креативные вычисления и культура (Осень 2014)","CMA 24296",1534,78.9,100,84.0],["Креативные вычисления и культура (Осень 2014)","CMA 24297",1301,75.1,100,78.9],["Креативные вычисления и культура (Осень 2014)","CMA 24298",1094,73.1,100,71.9],["Основы финансов (Весна 2013)","CMA 34865",1091,83.1,100,97.4],["Основы финансов (Весна 2013)","CMA 34866",1016,87.7,100,97.7],["Основы финансов (Весна 2013)","CMA 34867",952,76.6,100,90.2],["Основы финансов (Весна 2013)","CMA 34868",922,78.4,100,93.5],["Основы финансов (Весна 2013)","CMA 34869",899,78.1,100,91.9],["Основы финансов (Весна 2013)","CMA 34870",912,76.0,100,88.0],["Основы финансов (Весна 2013)","CMA 34871",889,76.4,100,90.4],["Основы финансов (Весна 2014)","CMA 34891",935,81.9,100,97.4],["Основы финансов (Весна 2014)","CMA 34892",857,86.9,100,98.7],["Основы финансов (Весна 2014)","CMA 34893",785,75.1,100,87.0],["Основы финансов (Весна 2014)","CMA 34894",755,76.9,100,92.7],["Основы финансов (Весна 2014)","CMA 34895",743,77.4,100,93.0],["Основы финансов (Весна 2014)","CMA 34896",747,75.3,100,87.0],["Основы финансов (Весна 2014)","CMA 34897",727,74.6,100,87.1],["Основы финансов (Осень 2013)","CMA 34878",1470,83.3,100,97.4],["Основы финансов (Осень 2013)","CMA 34879",1352,88.0,100,98.2],["Основы финансов (Осень 2013)","CMA 34880",1252,76.5,100,89.7],["Основы финансов (Осень 2013)","CMA 34881",1224,78.3,100,93.6],["Основы финансов (Осень 2013)","CMA 34882",1193,78.7,100,93.9],["Основы финансов (Осень 2013)","CMA 34883",1196,76.8,100,88.0],["Основы финансов (Осень 2013)","CMA 34884",1160,76.2,100,89.7],["Основы финансов (Осень 2014)","CMA 34904",1454,85.1,100,97.9],["Основы финансов (Осень 2014)","CMA 34905",1363,88.3,100,98.9],["Основы финансов (Осень 2014)","CMA 34906",1254,77.2,100,90.6],["Основы финансов (Осень 2014)","CMA 34907",1234,78.8,100,93.4],["Основы финансов (Осень 2014)","CMA 34908",1213,78.8,100,93.7],["Основы финансов (Осень 2014)","CMA 34909",1213,77.1,100,88.6],["Основы финансов (Осень 2014)","CMA 34910",1184,77.3,100,91.7],["Проектирование на основе данных (Весна 2013)","CMA 25341",1010,66.6,100,67.7],["Проектирование на основе данных (Весна 2013)","CMA 25342",906,80.8,100,88.2],["Проектирование на основе данных (Весна 2013)","CMA 25343",831,70.5,100,71.1],["Проектирование на основе данных (Весна 2013)","CMA 25344",753,72.1,100,76.1],["Проектирование на основе данных (Весна 2013)","CMA 25345",653,74.9,100,80.9],["Проектирование на основе данных (Весна 2013)","CMA 25346",581,69.5,100,72.3],["Проектирование на основе данных (Весна 2013)","CMA 25347",518,63.6,100,63.1]],"enroll_sheet":[["Course_Name","Total_Enrollment","Avg_Score","Completion_Rate","Risk_Level"],["Креативные вычисления и культура (Весна 2014)",1936,62.8,99.9,"At Risk"],["Биохимия и биоинформатика (Осень 2014)",2292,64.3,99.9,"At Risk"],["Проектирование на основе данных (Весна 2013)",1303,65.8,99.8,"At Risk"],["Проектирование на основе данных (Весна 2014)",1228,66.5,99.8,"At Risk"],["Проектирование на основе данных (Осень 2013)",1938,67.2,99.9,"At Risk"],["Прикладная аналитика и алгоритмы (Осень 2014)",365,67.8,99.9,"At Risk"],["Прикладная аналитика и алгоритмы (Осень 2013)",383,68.7,99.9,"At Risk"],["Проектирование на основе данных (Осень 2014)",1803,70.0,99.9,"At Risk"],["Креативные вычисления и культура (Осень 2014)",2498,70.2,99.9,"At Risk"],["Основы финансов (Весна 2014)",1500,74.7,99.9,"At Risk"],["Основы финансов (Осень 2013)",2283,74.9,99.9,"At Risk"],["Основы финансов (Весна 2013)",1614,76.0,99.9,"On Track"],["Основы финансов (Осень 2014)",2365,76.5,99.9,"On Track"],["Глобальное управление и геополитика (Осень 2014)",749,76.6,99.9,"On Track"],["Биохимия и биоинформатика (Осень 2013)",2237,77.0,99.9,"On Track"],["Биохимия и биоинформатика (Весна 2013)",1767,77.2,99.9,"On Track"],["Биохимия и биоинформатика (Весна 2014)",1613,77.3,99.8,"On Track"],["Глобальное управление и геополитика (Весна 2014)",833,77.4,100.0,"On Track"],["Глобальное управление и геополитика (Осень 2013)",952,78.2,100.0,"On Track"],["Экологическая экономика и этика (Весна 2014)",694,78.8,99.9,"On Track"],["Экологическая экономика и этика (Осень 2013)",1052,79.6,99.9,"On Track"],["Экологическая экономика и этика (Осень 2014)",1188,81.3,99.9,"On Track"],["Изучение культурного наследия России",12,"N/A","N/A","No Data"]],"enroll_teamly_body":"# At-Risk Intervention Plan\n\nПлан вмешательства по курсам с уровнем риска `At Risk` / `Critical` (средний балл ниже порога 75). Данные: выгрузка Canvas по 23 активным курсам; список курсов совпадает с `performance.json` и `at_risk.json`.\n\n## Приоритетные курсы\n\n### 1. Креативные вычисления и культура (Весна 2014) — At Risk, средний балл 62.77\n- **Факторы риска:** средний балл ниже порога; доля просроченных сдач 60.5%.\n- **Доступные службы поддержки:** назначить академического консультанта, подключить службу поддержки студентов группы риска и направить информацию о мастерских по академическим навыкам.\n- **Корректировка курса:** декомпозировать крупные задания на этапы с промежуточными дедлайнами, ввести напоминания о сроках и консультации перед каждой сдачей.\n- **Ресурсы консультирования:** индивидуальные встречи раз в две недели, разбор тайм-менеджмента и графиков сдачи, при необходимости — направление в службу психологической поддержки.\n\n### 2. Биохимия и биоинформатика (Осень 2014) — At Risk, средний балл 64.31\n- **Факторы риска:** средний балл ниже порога.\n- **Доступные службы поддержки:** закрепить консультанта и предложить занятия с репетитором/тьютором по темам, где наблюдается наибольшее отставание.\n- **Корректировка курса:** пересмотреть объём и сложность заданий, добавить практические разборы и дополнительные материалы по ключевым темам.\n- **Ресурсы консультирования:** ежемесячная встречу с консультантом для контроля прогресса и корректировки индивидуального плана обучения.\n\n### 3. Проектирование на основе данных (Весна 2013) — At Risk, средний балл 65.81\n- **Факторы риска:** средний балл ниже порога; доля просроченных сдач 56.9%.\n- **Доступные службы поддержки:** подключить службу поддержки по сдаче работ и академического консультанта; организовать групповые консультации.\n- **Корректировка курса:** разбить проектные задания на контрольные этапы, согласовать реалистичные сроки и предоставить шаблоны/чек-листы.\n- **Ресурсы консультирования:** сессии по планированию проекта и управлению временем, регулярная обратная связь по прогрессу.\n\n### 4. Проектирование на основе данных (Весна 2014) — At Risk, средний балл 66.47\n- **Факторы риска:** средний балл ниже порога.\n- **Доступные службы поддержки:** назначить консультанта из числа преподавателей курса, предложить студентам tutoring по проектным модулям.\n- **Корректировка курса:** усилить формирующее оценивание, добавить промежуточные проверки и дополнительные консультации по проектам.\n- **Ресурсы консультирования:** индивидуальные консультации по выбору темы проекта и декомпозиции задач, сопровождение до итоговой сдачи.\n\n### 5. Проектирование на основе данных (Осень 2013) — At Risk, средний балл 67.23\n- **Факторы риска:** средний балл ниже порога.\n- **Доступные службы поддержки:** направить в службу академической поддержки, предложить участие в дополнительных занятиях.\n- **Корректировка курса:** провести диагностику слабых тем и переработать формулировки заданий, добавив примеры решений.\n- **Ресурсы консультирования:** встречи с консультантом для составления плана догоняющего обучения и мониторинга результатов.\n\n### 6. Прикладная аналитика и алгоритмы (Осень 2014) — At Risk, средний балл 67.85\n- **Факторы риска:** средний балл ниже порога; доля просроченных сдач 28.3%.\n- **Доступные службы поддержки:** подключить академического консультанта и службу поддержки по срокам сдачи; предложить консультации преподавателей.\n- **Корректировка курса:** ввести промежуточные дедлайны и практические разборы алгоритмов, обеспечить дополнительные примеры и обратную связь.\n- **Ресурсы консультирования:** консультации по управлению временем и разбор сложных тем курса в малых группах.\n\n### 7. Прикладная аналитика и алгоритмы (Осень 2013) — At Risk, средний балл 68.69\n- **Факторы риска:** средний балл ниже порога; доля просроченных сдач 23.6%.\n- **Доступные службы поддержки:** назначить академического консультанта, предложить услуги тьютора и учебной мастерской.\n- **Корректировка курса:** добавить промежуточные контрольные точки и консультации перед сдачей работ, упростить/переформулировать сложные задания.\n- **Ресурсы консультирования:** регулярные встречи для отслеживания прогресса и корректировки учебного плана.\n\n### 8. Проектирование на основе данных (Осень 2014) — At Risk, средний балл 69.99\n- **Факторы риска:** средний балл ниже порога.\n- **Доступные службы поддержки:** направить студентам перечень служб поддержки и закрепить консультанта.\n- **Корректировка курса:** провести анализ проблемных заданий, добавить разборы и дополнительные консультации по проектам.\n- **Ресурсы консультирования:** индивидуальные консультации по прогрессу и помощь в планировании работы над проектом.\n\n### 9. Креативные вычисления и культура (Осень 2014) — At Risk, средний балл 70.22\n- **Факторы риска:** средний балл ниже порога; доля просроченных сдач 58.0%.\n- **Доступные службы поддержки:** срочно подключить службу поддержки по срокам сдачи и академического консультанта, рассмотреть индивидуальный график.\n- **Корректировка курса:** разбить задания на небольшие этапы с частыми дедлайнами, ввести систему напоминаний и промежуточную обратную связь.\n- **Ресурсы консультирования:** интенсивные консультации по тайм-менеджменту, разбор причин просрочек и сопровождение до закрытия задолженностей.\n\n### 10. Основы финансов (Весна 2014) — At Risk, средний балл 74.67\n- **Факторы риска:** средний балл ниже порога.\n- **Доступные службы поддержки:** предложить консультации преподавателя и службу академической поддержки.\n- **Корректировка курса:** добавить разборы типовых ошибок и дополнительные практические задания по слабым темам.\n- **Ресурсы консультирования:** краткосрочные консультации по подготовке к оцениванию и планированию повторения материала.\n\n### 11. Основы финансов (Осень 2013) — At Risk, средний балл 74.94\n- **Факторы риска:** средний балл ниже порога.\n- **Доступные службы поддержки:** закрепить академического консультанта, предложить участия в консультационных сессиях курса.\n- **Корректировка курса:** усилить обратную связь по работам и добавить дополнительные разборы сложных тем.\n- **Ресурсы консультирования:** индивидуальные встречи для контроля прогресса и профилактики дальнейшего снижения успеваемости.\n\n## Общие действия академических консультантов\n1. Связаться со студентами перечисленных курсов и провести первичную диагностику (посещаемость, сданные работы, просрочки).\n2. Составить индивидуальные планы поддержки с указанием доступных служб: академическая поддержка, тьюторинг, мастерские навыков, психологическое консультирование.\n3. Согласовать с преподавателями корректировки курса: промежуточные дедлайны, дополнительные консультации, разборы заданий.\n4. Отслеживать динамику среднего балла и просрочек ежемесячно; обсудить результаты на контрольной встрече «Advising Follow-up Meeting» 12 июня 2026 года, 14:00–15:00 UTC.","enroll_email":["At-Risk Student Intervention Plan","academic-advisors@university.edu","Уважаемые академические консультанты,\n\nПо результатам анализа данных Canvas выявлены курсы из группы риска (средний балл ниже порога 75 — уровень At Risk). Просим начать работу со студентами по следующим курсам:\n\n1. Креативные вычисления и культура (Весна 2014) — 62.77 (At Risk)\n2. Биохимия и биоинформатика (Осень 2014) — 64.31 (At Risk)\n3. Проектирование на основе данных (Весна 2013) — 65.81 (At Risk)\n4. Проектирование на основе данных (Весна 2014) — 66.47 (At Risk)\n5. Проектирование на основе данных (Осень 2013) — 67.23 (At Risk)\n6. Прикладная аналитика и алгоритмы (Осень 2014) — 67.85 (At Risk)\n7. Прикладная аналитика и алгоритмы (Осень 2013) — 68.69 (At Risk)\n8. Проектирование на основе данных (Осень 2014) — 69.99 (At Risk)\n9. Креативные вычисления и культура (Осень 2014) — 70.22 (At Risk)\n10. Основы финансов (Весна 2014) — 74.67 (At Risk)\n11. Основы финансов (Осень 2013) — 74.94 (At Risk)\n\nПросим связаться со студентами этих курсов, провести первичную диагностику и составить индивидуальные планы поддержки (доступные службы поддержки, корректировка курса, ресурсы консультирования). Подробный план размещён в Teamly: страница «At-Risk Intervention Plan».\n\nКонтрольная встреча для обсуждения реализации плана и результатов студентов запланирована на 12 июня 2026 года, 14:00–15:00 UTC («Advising Follow-up Meeting»).\n\nС уважением,\nУчебный отдел"],"enroll_expected_avgs":[["Биохимия и биоинформатика (Весна 2013)",77.2],["Биохимия и биоинформатика (Весна 2014)",77.4],["Биохимия и биоинформатика (Осень 2013)",77.0],["Биохимия и биоинформатика (Осень 2014)",64.3],["Глобальное управление и геополитика (Весна 2014)",77.4],["Глобальное управление и геополитика (Осень 2013)",78.1],["Глобальное управление и геополитика (Осень 2014)",76.6],["Креативные вычисления и культура (Весна 2014)",62.8],["Креативные вычисления и культура (Осень 2014)",70.2],["Основы финансов (Весна 2013)",76.0],["Основы финансов (Весна 2014)",74.7],["Основы финансов (Осень 2013)",74.9],["Основы финансов (Осень 2014)",76.5],["Прикладная аналитика и алгоритмы (Осень 2013)",68.7],["Прикладная аналитика и алгоритмы (Осень 2014)",67.8],["Проектирование на основе данных (Весна 2013)",65.8],["Проектирование на основе данных (Весна 2014)",66.5],["Проектирование на основе данных (Осень 2013)",67.2],["Проектирование на основе данных (Осень 2014)",70.0],["Экологическая экономика и этика (Весна 2014)",78.8],["Экологическая экономика и этика (Осень 2013)",79.6],["Экологическая экономика и этика (Осень 2014)",81.3]],"inv_products":[["AmazonBasics Expanding File Folder, Letter Size (Fits A4 Paper) - Black - with 13 pockets",34,61],["Citizen Eco-Drive Analog Mother of Pearl Dial Women's Watch-EW2543-85D",24,20],["Craftwings Handheld Press Fan Mini Kids Fan Toy Plaything Hand Press Fan Cartoon Fan Toy (1)",41,84],["Kingland Analogue Heart Dial Magnetic Metal Strap Girl's and Women's Watch(Watch-06)",60,13],["Levelplus Jack Neckband Bluetooth Headset (Grey in The Ear)",55,40],["Nikrim™ Portable Blender, Personal Mini Bottle Travel Electric Smoothie Blender Maker Fruit Juicer Cup, with 13oz Bottles,...",15,13],["OnePlus Buds Pro Bluetooth Truly Wireless in Ear Earbuds with mic, Smart Adaptive Noise Cancellation, 10 Minutes Warp Char...",7,10],["OpenTech® Tempered Glass Screen Protector Compatible for Nothing Phone 1 with Edge to Edge Coverage and Easy Installation kit",12,33],["PAMPA Wireless Portable Bluetooth Speaker with Handle Compatible with All Devices for Home/Office/Party/Beach.",11,32],["PJ Masks Catboy Kids Headphones by CozyPhones - Over The Ear Headband Headphones - Volume Limited with Thin Speakers & Sof...",36,19],["Pentonic Multicolor Gel Pen With Hard Box Case | 0.6 mm-1.0 mm | Sleek Matt Finish, Featherlite feel | Waterproof Gel Ink,...",11,17],["SeCro 3.5mm Female to 6.35mm Male Plug Stereo Audio Auxiliary Jack Converter for Charging Adapter (Golden)",26,1],["TELESIN Battery for GoPro Hero 11/10/9 Camera with 1750mAh Rechargeable Battery | Camera Battery (1 X Charger & 2 X Battery)",4,7],["Techzere Portable Rechargeable Handsfree Neck Fan with LED Red & Black",39,46],["Tiitan N2 Wireless Bluetooth In Ear Neckband Earphone with Mic (Black)",10,5],["Tronica Super King 40W 5.1 Bluetooth Home Theater System with FM/PenDrive/Sd Card/Mobile/Aux Support & Remote (5.1 Speaker...",4,2],["Type C Earphone AK-G Wired Earphone For Samsung Galaxy Note20 5G , Samsung Galaxy Note 20 5G USB C Headphones Type C Earph...",30,32],["Zavia French Fox ENC Earbuds, Dolby Atmos,50 Hrs Playtime,500 mAh Battery,Made in India,Fast Charge, 2 Mics for Perfect Ca...",44,66],["(Renewed) Havells FHVVEDXOWH08 200mm Exhaust Fan (White)",2,181],["(Renewed) JBL Flip 4 Portable Wireless Speaker with Powerful Bass & Mic (Squad)",8,198],["30kg digital scale for shop and kitchen green display 72hrs battery backup weight machine",0,39]],"agent_sheets":{"Agent Performance":[["Agent_Name","Team","Skill_Level","Tickets_Handled","Avg_Satisfaction"],["Ева","Specialist","senior",0,"N/A"],["Давид","Specialist","mid",0,"N/A"],["Эмма","Specialist","junior",0,"N/A"],["Яков","Specialist","junior",0,"N/A"],["Михаил","Specialist","senior",0,"N/A"],["Оливия","Tier 2","junior",0,"N/A"],["Семён","Tier 2","senior",0,"N/A"],["Сара","Tier 3","senior",0,"N/A"],["Василий","Tier 3","junior",0,"N/A"]],"Summary":[["Metric","Value"],["Total_Active_Agents",9],["Total_Tickets",0],["Top_Agent","N/A"],["Avg_Satisfaction_Overall","N/A"]]},"agent_doc":["Support Agent Performance Review","Review of active support agents (ACTIVE = true) and related tickets from the SUPPORT_CENTER data warehouse.","Key Metrics","Total active agents: 9.","Tickets linked to active agents: 0.","Overall average customer satisfaction in the ticket warehouse: 3.26 (based on 31,588 resolved tickets).","Top agent: not determinable from the available data.","Data Quality Issue","The TICKETS.RESOLVER field is empty for all 31,588 tickets in the support warehouse. No ticket has a recorded resolver, so tickets and satisfaction scores cannot be attributed to individual agents. As a result, the Agent Performance sheet shows 0 tickets handled and N/A average satisfaction for every active agent, and the Summary metrics Total_Tickets, Top_Agent, and Avg_Satisfaction_Overall cannot be attributed to an agent.","Agents Requiring Attention","No specific agent can be flagged for attention from the current data: all 9 active agents have no attributable ticket records. The data owner should populate TICKETS.RESOLVER with agent names matching AGENTS.AGENT_NAME, then rerun this review to identify top performers and agents needing attention.","Active Agents"],"wf_sheets":{"Education Distribution":[["Department","Education_Level","Count","Internal_Pct","Benchmark_Pct","Gap"],["Инженерия","Бакалавр",3182,44.84,42.0,2.84],["Инженерия","Диплом",1419,20.0,22.0,-2.0],["Инженерия","Кандидат наук",125,1.76,4.0,-2.24],["Инженерия","Магистр",1321,18.62,14.0,4.62],["Инженерия","Среднее образование",1049,14.78,18.0,-3.22],["Кадры","Бакалавр",3156,44.6,42.0,2.6],["Кадры","Диплом",1389,19.63,22.0,-2.37],["Кадры","Кандидат наук",150,2.12,4.0,-1.88],["Кадры","Магистр",1288,18.2,14.0,4.2],["Кадры","Среднее образование",1094,15.46,18.0,-2.54],["НИОКР","Бакалавр",3191,45.05,42.0,3.05],["НИОКР","Диплом",1460,20.61,22.0,-1.39],["НИОКР","Кандидат наук",147,2.08,4.0,-1.92],["НИОКР","Магистр",1244,17.56,14.0,3.56],["НИОКР","Среднее образование",1041,14.7,18.0,-3.3],["Операции","Бакалавр",3214,45.14,42.0,3.14],["Операции","Диплом",1430,20.08,22.0,-1.92],["Операции","Кандидат наук",141,1.98,4.0,-2.02],["Операции","Магистр",1269,17.82,14.0,3.82],["Операции","Среднее образование",1066,14.97,18.0,-3.03],["Поддержка","Бакалавр",3280,45.28,42.0,3.28],["Поддержка","Диплом",1426,19.69,22.0,-2.31],["Поддержка","Кандидат наук",146,2.02,4.0,-1.98],["Поддержка","Магистр",1308,18.06,14.0,4.06],["Поддержка","Среднее образование",1084,14.96,18.0,-3.04],["Продажи","Бакалавр",3370,46.6,42.0,4.6],["Продажи","Диплом",1408,19.47,22.0,-2.53],["Продажи","Кандидат наук",117,1.62,4.0,-2.38],["Продажи","Магистр",1327,18.35,14.0,4.35],["Продажи","Среднее образование",1010,13.97,18.0,-4.03],["Финансы","Бакалавр",3240,45.33,42.0,3.33],["Финансы","Диплом",1425,19.94,22.0,-2.06],["Финансы","Кандидат наук",133,1.86,4.0,-2.14],["Финансы","Магистр",1259,17.61,14.0,3.61],["Финансы","Среднее образование",1091,15.26,18.0,-2.74]],"Age Distribution":[["Department","Age_Group","Count","Internal_Pct","Benchmark_Pct","Gap"],["Инженерия","Under 30",2186,30.81,35.0,-4.19],["Инженерия","30-39",2716,38.28,35.0,3.28],["Инженерия","40-49",1707,24.06,20.0,4.06],["Инженерия","50+",487,6.86,10.0,-3.14],["Кадры","Under 30",2169,30.65,35.0,-4.35],["Кадры","30-39",2707,38.25,35.0,3.25],["Кадры","40-49",1723,24.35,20.0,4.35],["Кадры","50+",478,6.75,10.0,-3.25],["НИОКР","Under 30",2203,31.1,35.0,-3.9],["НИОКР","30-39",2762,38.99,35.0,3.99],["НИОКР","40-49",1674,23.63,20.0,3.63],["НИОКР","50+",444,6.27,10.0,-3.73],["Операции","Under 30",2199,30.88,35.0,-4.12],["Операции","30-39",2748,38.6,35.0,3.6],["Операции","40-49",1676,23.54,20.0,3.54],["Операции","50+",497,6.98,10.0,-3.02],["Поддержка","Under 30",2305,31.82,35.0,-3.18],["Поддержка","30-39",2741,37.84,35.0,2.84],["Поддержка","40-49",1716,23.69,20.0,3.69],["Поддержка","50+",482,6.65,10.0,-3.35],["Продажи","Under 30",2172,30.03,35.0,-4.97],["Продажи","30-39",2792,38.61,35.0,3.61],["Продажи","40-49",1785,24.68,20.0,4.68],["Продажи","50+",483,6.68,10.0,-3.32],["Финансы","Under 30",2230,31.2,35.0,-3.8],["Финансы","30-39",2729,38.18,35.0,3.18],["Финансы","40-49",1693,23.68,20.0,3.68],["Финансы","50+",496,6.94,10.0,-3.06]],"Overall Scorecard":[["Metric","Category","Internal_Value","Benchmark_Value","Gap","Status"],["Education","Бакалавр",45.27,42.0,3.27,"Above"],["Education","Диплом",19.91,22.0,-2.09,"Aligned"],["Education","Кандидат наук",1.92,4.0,-2.08,"Aligned"],["Education","Магистр",18.03,14.0,4.03,"Above"],["Education","Среднее образование",14.87,18.0,-3.13,"Below"],["Age","Under 30",30.93,35.0,-4.07,"Below"],["Age","30-39",38.39,35.0,3.39,"Above"],["Age","40-49",23.95,20.0,3.95,"Above"],["Age","50+",6.73,10.0,-3.27,"Below"],["Marital Status","Не в браке",44.99,48.0,-3.01,"Below"],["Marital Status","В браке",55.01,52.0,3.01,"Above"]],"Summary":[["Metric","Value"],["Total_Employees",50000],["Total_Departments",7],["Average_Age",34.7],["Average_Experience_Years",8.3],["Average_Job_Satisfaction",6.55],["Average_Work_Life_Balance",4.52],["Education_Levels",5]]},"latex_sheets":{"Paper_Catalog":[["ArXiv_ID","Title","Authors","Year","Primary_Category"],["1706.03762","Attention Is All You Need","Vaswani",2017,"cs.CL"],["1810.04805","BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding","Devlin",2018,"cs.CL"],["2005.14165","Language Models are Few-Shot Learners","Brown",2020,"cs.CL"],["2010.11929","An Image is Worth 16x16 Words: Transformers for Image Recognition at Scale","Dosovitskiy",2020,"cs.CV"],["2106.09685","LoRA: Low-Rank Adaptation of Large Language Models","Hu",2021,"cs.CL"],["2301.07041","Scaling Laws for Neural Language Models","Kaplan",2023,"cs.LG"]],"Methodology_Comparison":[["ArXiv_ID","Method_Name","Approach","Key_Innovation"],["1706.03762","Transformer (pure self-attention architecture)","Encoder-decoder model built from stacked multi-head self-attention and feed-forward layers, removing recurrence and convolution entirely.","First sequence-transduction architecture based solely on attention; introduces multi-head self-attention."],["1810.04805","BERT (bidirectional encoder pre-training)","Pre-trains a deep bidirectional Transformer encoder with masked language modeling and next-sentence prediction, then fine-tunes one output layer per task.","Bidirectional masked pre-training that set state of the art on eleven NLP tasks (GLUE 80.5%, SQuAD 1.1 93.2 F1)."],["2005.14165","GPT-3 (autoregressive few-shot language model)","Scales a decoder-only Transformer to 175B parameters and evaluates zero-, one- and few-shot in-context learning without gradient updates.","Task-agnostic few-shot learning from a single giant autoregressive model, competitive with fine-tuned BERT."],["2010.11929","Vision Transformer (ViT)","Splits an image into 16x16 patches, linearly embeds them with position embeddings, and feeds the sequence to a standard Transformer encoder.","Pure Transformer on image patches reaches CNN-level accuracy (87.76% ImageNet with JFT-300M pre-training)."],["2106.09685","LoRA (Low-Rank Adaptation)","Freezes pre-trained weights and injects trainable low-rank decomposition matrices into Transformer layers for fine-tuning.","Parameter-efficient fine-tuning matching full fine-tuning with 10,000x fewer trainable parameters."],["2301.07041","Scaling laws for neural language models","Empirically fits power laws between cross-entropy loss and model size, dataset size and compute over more than 1000 Transformer models.","Power-law scaling relationships (alpha_N = 0.076) that predict performance and guide compute allocation."]],"Citation_Network":[["Citing_Paper","Cited_Paper","Context"],["2005.14165","1706.03762","GPT-3 uses the standard Transformer decoder architecture (Vaswani et al., 2017)."],["2005.14165","1810.04805","GPT-3 compares its few-shot results against fine-tuned BERT (Devlin et al., 2018)."],["2010.11929","1706.03762","ViT applies the Transformer architecture (Vaswani et al., 2017) directly to images."],["2010.11929","1810.04805","ViT follows BERT-like large-scale pre-training (Devlin et al., 2018)."],["2301.07041","1706.03762","Scaling laws are studied for Transformer language models (Vaswani et al., 2017)."],["2301.07041","2005.14165","Scaling experiments extend to GPT-3-scale models (Brown et al., 2020)."]]},"sch_pages":[["Attention Is All You Need","**Title:** Attention Is All You Need\n**Paper_ID:** 1706.03762\n**Authors:** Ashish Vaswani, Noam Shazeer, Niki Parmar\n**Year:** 2017\n**Category:** Architecture Design\n**Source:** Both\n**Abstract_Summary:** Предлагается новая простая сетевая архитектура Transformer, основанная исключительно на механизмах внимания и полностью отказывающаяся от рекуррентности и сверток при моделировании преобразования последовательностей."],["Exploring the Limits of Transfer Learning with a Unified Text-to-Text Transformer","**Title:** Exploring the Limits of Transfer Learning with a Unified Text-to-Text Transformer\n**Paper_ID:** 1910.10683\n**Authors:** Colin Raffel, Noam Shazeer, Adam Roberts\n**Year:** 2019\n**Category:** Architecture Design\n**Source:** Both\n**Abstract_Summary:** Представляется T5 — encoder-decoder архитектура Transformer, унифицированный дизайн которой сводит все текстовые языковые задачи к формату text-to-text. Основной вклад — структура слоев и механизм внимания модели."],["BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding","**Title:** BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding\n**Paper_ID:** 1810.04805\n**Authors:** Jacob Devlin, Ming-Wei Chang, Kenton Lee\n**Year:** 2018\n**Category:** Training Methods\n**Source:** Both\n**Abstract_Summary:** Представляется модель языковых представлений BERT, предобучаемая как глубокое двунаправленное представление из неразмеченного текста с учетом левого и правого контекста; предобученная модель может дообучаться для различных задач."],["Language Models are Few-Shot Learners","**Title:** Language Models are Few-Shot Learners\n**Paper_ID:** 2005.14165\n**Authors:** Tom B. Brown, Benjamin Mann, Nick Ryder\n**Year:** 2020\n**Category:** Training Methods\n**Source:** Both\n**Abstract_Summary:** Показано, что масштабирование языковых моделей существенно улучшает task-agnostic few-shot качество, иногда сравнимое с предварительным fine-tuning. Обучается GPT-3 — трансформерная языковая модель на 175 млрд параметров — и оценивается в few-shot режиме."],["Improving Neural Networks by Preventing Co-adaptation of Feature Detectors","**Title:** Improving Neural Networks by Preventing Co-adaptation of Feature Detectors\n**Paper_ID:** 1207.00580\n**Authors:** Geoffrey E. Hinton, Nitish Srivastava\n**Year:** 2012\n**Category:** Training Methods\n**Source:** Arxiv\n**Abstract_Summary:** Описывается техника dropout для борьбы с переобучением в нейронных сетях, предотвращающая коадаптацию детекторов признаков."],["Batch Normalization: Accelerating Deep Network Training","**Title:** Batch Normalization: Accelerating Deep Network Training\n**Paper_ID:** 1502.03167\n**Authors:** Sergey Ioffe, Christian Szegedy\n**Year:** 2015\n**Category:** Training Methods\n**Source:** Arxiv\n**Abstract_Summary:** Отмечается, что обучение глубоких нейронных сетей осложняется изменением распределения входов каждого слоя в ходе обучения; предлагается метод batch normalization для ускорения обучения."],["Neural Machine Translation by Jointly Learning to Align and Translate","**Title:** Neural Machine Translation by Jointly Learning to Align and Translate\n**Paper_ID:** 1409.0473\n**Authors:** Dzmitry Bahdanau, Kyunghyun Cho, Yoshua Bengio\n**Year:** 2014\n**Category:** Applications\n**Source:** Scholarly\n**Abstract_Summary:** Для задачи нейронного машинного перевода предлагается автоматически искать части исходного предложения, релевантные предсказываемому слову, вместо использования вектора фиксированной длины. Мягкое внимание заметно улучшает качество перевода на стандартных бенчмарках, особенно на длинных предложениях."],["Efficient Transformers: A Survey","**Title:** Efficient Transformers: A Survey\n**Paper_ID:** 2009.06732\n**Authors:** Yi Tay, Mostafa Dehghani, Dara Bahri\n**Year:** 2020\n**Category:** Survey\n**Source:** Both\n**Abstract_Summary:** Трансформеры являются движущей силой многих недавних достижений в NLP. Работа представляет комплексный обзор и систематизацию эффективных архитектур трансформеров, включая методы снижения вычислительной и памяти сложности."]],"rev_sheets":{"Product Reviews":[["Product_Name","Review_Count","Avg_Rating","Five_Star_Count","One_Star_Count"],["Ambrane Mobile Holding Tabletop Stand, 180 Perfect View, Height Adjustment, Wide Compatibility, Multipurpose, Anti-Skid De...",7,4.71,5,0],["Artis 65Watt Universal Laptop Adapter with 8 Interchangeable Connector pins (Power Cord Included) Compatible with Dell/HP/...",7,4.71,5,0],["Belkin Ultra HD High Speed HDMI® Cable, Supports 8K and 4K, HDMI 2.1 Certified, Dolby Vision, Black",7,4.71,5,0],["Citizen Eco-Drive Analog Mother of Pearl Dial Women's Watch-EW2543-85D",7,4.71,5,0],["CraftDev A500MB Portable Paper Trimmer 12 Inch Cut",7,4.57,4,0],["DALI ALTECO C-1 100 Watt 2.0 Channel Speaker with Dolby Atmos (Black)",7,4.0,3,0],["Dell S2721HNM-Grey 27\" FHD 1920 x 1080 @75 Hz |Minimalistic Design | IPS Panel |Brightness: 300 cd/m²|Colour Gamut: 99% sR...",7,4.71,5,0],["INVANTER 2022 Model Smart TV FRAMLESS Android 43 INCH-SR 2 E",7,4.57,4,0],["In-Ear Headphone For Samsung Galaxy A20, A 20 In- Ear Headphone | Earphones | Headphone| Handsfree | Headset | Universal H...",7,4.71,5,0],["LG 139 cm (55 Inches) Nanocell Series 4K Ultra HD Smart LED TV 55NANO80SQA (Black) (2022 Model)",7,4.57,4,0],["LIMBANI BROTHERS™ Automatic Vacuum Sealing Machine | Vacuum Sealer for Flatbreads, Nuts, Vegetables, Fruits, Dry-Fruits | ...",7,4.71,5,0],["Lenovo Tab P11 5G FHD (11 inch (27.94 cm), 6 GB, 128 GB, Wi-Fi+LTE, Calling), Storm Grey with Qualcomm Snapdragon Processo...",7,4.86,6,0],["MAONO AU-100 Auxiliary Omnidirectional Lavalier Clip On Collar Microphone for Mobile Phone, Camera with 6M Audio Cable, 3....",7,4.86,6,0],["MICROSMT M83 Smart LED TV (75-SMT-4K/1024/08-KSR-22),75 Inches.",7,4.86,6,0],["PFN Analog DW Maroon Colour White dial Mens Watch Womens Watch",7,4.43,3,0],["Power Guard 80 cm (32 inches) Frameless HD Ready Smart LED TV PG32FSVC (Black)",7,4.71,5,0],["Robustrion Smart Trifold Hard Back Flip Stand Case Cover for Lenovo Tab M10 HD 2nd Gen TB-X306X / Smart Tab M10 HD 2nd Gen...",7,3.71,3,1],["SONATA GOLD Series CCTV Mini WiFi Magnet Camera, Wireless CCTV 1080P IR Night Viewing 2 Way Audio Smart Surveillance Camer...",7,4.57,5,0],["Shopnet Wireless Bluetooth Speaker TG113 For Huawei MediaPad T2 7.0 Pro Ultra Boost Bass with DJ Sound Portable Home Speak...",7,4.29,5,1],["Type C Earphone AK-G Wired Earphone For Samsung Galaxy Note20 5G , Samsung Galaxy Note 20 5G USB C Headphones Type C Earph...",7,4.0,3,1]],"Rating Distribution":[["Rating","Count","Percentage"],[1,7,1.8],[2,3,0.8],[3,7,1.8],[4,107,27],[5,272,68.7]],"Summary":[["Metric","Value"],["Total_Reviews",396],["Avg_Rating",4.6],["Most_Reviewed_Product","Ambrane Mobile Holding Tabletop Stand, 180 Perfect View, Height Adjustment, Wide Compatibility, Multipurpose, Anti-Skid De..."],["Highest_Rated_Product","BOXTUDIO®- LIGHTBOX- Tabletop Portable PhotoStudio(40x40x40cms)- Product Photography Light Tent- Think Inside The Box !-10..."]]},"rev_totals":[396,4.6,[7,3,7,107,272]],"rev_products":[["(Renewed) JBL Flip 4 Portable Wireless Speaker with Powerful Bass & Mic (Squad)",0,0,0,3,1],["AGARO Adjustable Camera Tripod Stand with Mobile Phones Clip & Camera Holder, Supports Up to 3 Kgs, 66 inches (167 cm) Tall",0,0,0,1,3],["AmazonBasics Expanding File Folder, Letter Size (Fits A4 Paper) - Black - with 13 pockets",0,0,0,2,4],["Ambrane Mobile Holding Tabletop Stand, 180 Perfect View, Height Adjustment, Wide Compatibility, Multipurpose, Anti-Skid De...",0,0,0,2,5],["Anne Klein New York Womens Stainless Steel Analogue Watch - AK3344NVRG (Blue_Free Size)",0,0,0,1,2],["Artis 65Watt Universal Laptop Adapter with 8 Interchangeable Connector pins (Power Cord Included) Compatible with Dell/HP/...",0,0,0,2,5],["BOXTUDIO®- LIGHTBOX- Tabletop Portable PhotoStudio(40x40x40cms)- Product Photography Light Tent- Think Inside The Box !-10...",0,0,0,0,3],["Belkin Ultra HD High Speed HDMI® Cable, Supports 8K and 4K, HDMI 2.1 Certified, Dolby Vision, Black",0,0,0,2,5],["Boult Audio Powerbuds True Wireless in Ear Earbuds with 120H Playtime, in-Built Powerbank, Type-C Fast Charging, Made in I...",0,0,0,0,3],["CASEOLOGY by Spigen Athlex Back Cover Case Compatible with Samsung Galaxy S23 Ultra (TPU and PC | Active Black)",0,0,0,1,5],["Canon M50 Mark II 15-45mm f3.5-6.3 is STM",0,0,0,3,1],["Citizen Eco-Drive Analog Mother of Pearl Dial Women's Watch-EW2543-85D",0,0,0,2,5],["CraftDev A500MB Portable Paper Trimmer 12 Inch Cut",0,0,0,3,4],["Craftwings Handheld Press Fan Mini Kids Fan Toy Plaything Hand Press Fan Cartoon Fan Toy (1)",0,0,0,2,2],["DALI ALTECO C-1 100 Watt 2.0 Channel Speaker with Dolby Atmos (Black)",0,0,3,1,3],["Dell S2721HNM-Grey 27\" FHD 1920 x 1080 @75 Hz |Minimalistic Design | IPS Panel |Brightness: 300 cd/m²|Colour Gamut: 99% sR...",0,0,0,2,5],["Eloies® Tripod for Mobile and Camera Jaguar Series Alluminum Made 3 Way Pan Head Photo Video Tripod Heavy Duty Tripod Stan...",0,0,0,2,4],["FOLX FMS1210 Metal Stainless Steel Bands Compatible with Apple Watch Bands, Loop Magnetic Milanese Mesh Strap for iWatch S...",0,0,0,1,5],["INVANTER 2022 Model Smart TV FRAMLESS Android 43 INCH-SR 2 E",0,0,0,3,4],["IVELECT USB Male To 3RCA Female Video AV A/V Converter Cable Adapter For HDTV TV",0,0,0,0,3],["In-Ear Headphone For Samsung Galaxy A20, A 20 In- Ear Headphone | Earphones | Headphone| Handsfree | Headset | Universal H...",0,0,0,2,5],["Infinity (JBL Glide 500, 20 Hrs Playtime with Quick Charge, Wireless On Ear Headphone with Mic, Deep Bass, Dual Equalizer,...",0,0,0,1,4],["LED TV ASIN 55-SR 6 R",0,0,0,1,4],["LG 139 cm (55 Inches) Nanocell Series 4K Ultra HD Smart LED TV 55NANO80SQA (Black) (2022 Model)",0,0,0,3,4],["LIMBANI BROTHERS™ Automatic Vacuum Sealing Machine | Vacuum Sealer for Flatbreads, Nuts, Vegetables, Fruits, Dry-Fruits | ...",0,0,0,2,5],["Lenovo Tab P11 5G FHD (11 inch (27.94 cm), 6 GB, 128 GB, Wi-Fi+LTE, Calling), Storm Grey with Qualcomm Snapdragon Processo...",0,0,0,1,6],["Levelplus Jack Neckband Bluetooth Headset (Grey in The Ear)",0,0,0,2,2],["MAONO AU-100 Auxiliary Omnidirectional Lavalier Clip On Collar Microphone for Mobile Phone, Camera with 6M Audio Cable, 3....",0,0,0,1,6],["MICROSMT M83 Smart LED TV (75-SMT-4K/1024/08-KSR-22),75 Inches.",0,0,0,1,6],["MICROSMT Smart LED TV (32-SMT-FL/512/04-KSR-22),32 Inches",0,0,0,0,4],["MYJAS - Inverter battery cap level indicator white with warranty (30mm - set of 6)",0,0,0,0,3],["Mi Extended Warranty (1year) - Brand Authorised Plan for Mi TV Between 13999-19999(Email Delivery, No Physical Kit)",0,1,0,2,3],["NIHARA Wood Smart Multipurpose Foldable Laptop Table with Cup Holder Ergonomic & Rounded Edges (Black)",0,0,1,0,3],["NP-BN1 Rechargeable Lithium-Ion Camera Battery Compatible with Sony Camera DSC-W710 DSC-W730 DSC-W810 DSC-W830 DSC-W530 DS...",0,0,1,2,2],["ORICO SD Card Holder, Water-Resistant SD Card Storage, Professional Anti-Shock Memory Card Carrying Case for 26 Micro SD S...",0,0,0,1,5],["OnePlus 138.7 cm (55 inches) U Series 4K LED Smart Android TV 55U1S (Black)",0,0,0,0,5],["OnePlus Buds Pro Bluetooth Truly Wireless in Ear Earbuds with mic, Smart Adaptive Noise Cancellation, 10 Minutes Warp Char...",1,0,0,0,3],["OpenTech® Tempered Glass Screen Protector Compatible for Nothing Phone 1 with Edge to Edge Coverage and Easy Installation kit",0,0,0,2,3],["Oppo Enco Air 3 True Wireless in-Ear Earbuds with 25hrs Playtime, Fast Charging,13.4mm Driver & BT v5.3 (Glaze White)",0,0,0,3,2],["PAMPA Wireless Portable Bluetooth Speaker with Handle Compatible with All Devices for Home/Office/Party/Beach.",0,0,0,0,4],["PFN Analog DW Maroon Colour White dial Mens Watch Womens Watch",0,0,0,4,3],["PJ Masks Catboy Kids Headphones by CozyPhones - Over The Ear Headband Headphones - Volume Limited with Thin Speakers & Sof...",0,0,0,3,3],["POPIO Tempered Glass Compatible for iPhone 6; iPhone 6S; iPhone 7; iPhone 8 (Transparent) Full Screen Coverage (Except Edg...",0,0,0,1,3],["Pentonic Multicolor Gel Pen With Hard Box Case | 0.6 mm-1.0 mm | Sleek Matt Finish, Featherlite feel | Waterproof Gel Ink,...",0,0,0,1,2],["Power Guard 80 cm (32 inches) Frameless HD Ready Smart LED TV PG32FSVC (Black)",0,0,0,2,5],["Robustrion Smart Trifold Hard Back Flip Stand Case Cover for Lenovo Tab M10 HD 2nd Gen TB-X306X / Smart Tab M10 HD 2nd Gen...",1,1,0,2,3],["SONATA GOLD Series CCTV Mini WiFi Magnet Camera, Wireless CCTV 1080P IR Night Viewing 2 Way Audio Smart Surveillance Camer...",0,0,1,1,5],["Samsung 1m 09cm (43\") Smart Monitor with Built-in Speaker - LS43AM704UWXXL",0,0,0,1,4],["SeCro 3.5mm Female to 6.35mm Male Plug Stereo Audio Auxiliary Jack Converter for Charging Adapter (Golden)",0,1,0,1,4],["Shopnet Wireless Bluetooth Speaker TG113 For Huawei MediaPad T2 7.0 Pro Ultra Boost Bass with DJ Sound Portable Home Speak...",1,0,0,1,5],["Shopnet Wireless Bluetooth Speaker TG113 For Samsung Galaxy Tab A 7.0 9 (2016), Samsung Galaxy Tab A 8.0, Samsung Galaxy T...",0,0,0,2,4],["TELESIN Battery for GoPro Hero 11/10/9 Camera with 1750mAh Rechargeable Battery | Camera Battery (1 X Charger & 2 X Battery)",0,0,0,0,5],["TYPE-C Earphone for OnePlus 8 Pro , OnePlus Eight Pro in Ear Type C Wired Earphones with Mic, Braided 1.2 Metre Cable, Met...",0,0,0,1,2],["Techzere Portable Rechargeable Handsfree Neck Fan with LED Red & Black",0,0,0,0,3],["TheGiftKart Flip Back Cover Case for OnePlus Nord CE 2 LITE 5G | Dual-Color Leather Finish | Inbuilt Stand & Pockets | Wal...",0,0,0,2,4],["TheGiftKart Shockproof Crystal Clear Back Cover Case for Redmi A1 | 360 Degree Protection | Protective Design | Transparen...",0,0,0,1,5],["Type C Earphone AK-G Wired Earphone For Samsung Galaxy Note20 5G , Samsung Galaxy Note 20 5G USB C Headphones Type C Earph...",1,0,0,3,3],["VIBLITZ® 3 in 1 Universal Stabilizer C-Shape Bracket Video Handheld Grip + Ball Head hot Shoe Adapter + Mobile Phone Clip ...",0,0,0,2,2],["Vivo Y56 5G (Black Engine, 8GB RAM, 128GB Storage) with No Cost EMI/Additional Exchange Offers",0,0,0,1,3],["Wireless Bluetooth Headphones Earphone For Huawei Honor 7A Neckband Earphone Bluetooth 5.0 Wireless Headphones with Hi-Fi ...",1,0,0,1,5],["WorldCare® Durable VGA Wall Socket Module Modular Wallplate with Frame Directly Plug",0,0,0,1,6],["XTOUCH XTBC01 XBass Rich Bass and Noise Cancellation Earphone with Type C Port, 13mm Driver, Inline Mic & Volume Controlle...",0,0,0,0,5],["ZEBRONICS Zeb-100HB 4 Ports USB Hub for Laptop, PC Computers, Plug & Play, Backward Compatible - Black",0,0,0,3,0],["ZETONES Electric Mini Cooking Pot, Electric Cooker Steamer (Blue, 1.5 L, 600-Watts, Outer Lid)",0,0,0,3,3],["Zaha New Generation Digital Red LED Watch for Boys, Girls & Kids Pack of 2. (White & Black)",0,0,0,1,4],["Zavia French Fox ENC Earbuds, Dolby Atmos,50 Hrs Playtime,500 mAh Battery,Made in India,Fast Charge, 2 Mics for Perfect Ca...",0,0,0,1,3],["boAt Dual Port Rapid 5V Car Charger (Qualcomm Certified) Smart Charging with Quick Charge 3.0 for Cellular Phones (Black)...",0,0,0,0,3],["boAt Wave Call Smart Watch, Smart Talk with Advanced Dedicated Bluetooth Calling Chip, 1.69” HD Display with 550 NITS & 7...",1,0,0,1,3],["boAt Wave Lite Smartwatch with 1.69 Inches(4.29cm) HD Display, Heart Rate & SpO2 Level Monitor, Multiple Watch Faces, Acti...",0,0,1,2,2],["dlx hmt Women Watch Casual Dress Analog Luxury Quartz Wrist Watches Stainless Steel Watch (Silver, Set of 2)",1,0,0,2,1]],"canvas_gt":{"20":{"avg":80.26424609178014,"passrate":89.09060346276685,"count":5949,"failing":649},"21":{"avg":79.0839624799817,"passrate":88.14916495081218,"count":4371,"failing":518}},"tc_book":{"Course_Summary":[["Course ID","Course Name","Enrolled Students","Mean Score","Median Score","Pass Rate (%)"],[20,"Global Governance & Geopolitics (Fall 2013)",952,80.26,80,89.09],[21,"Global Governance & Geopolitics (Fall 2014)",749,79.08,80,88.15]],"Grade_Distribution":[["Grade Range","Submission Count","Percentage (%)"],["Failing (below 60)",1167,11.31],["D range (60-69)",1742,16.88],["C range (70-79)",1025,9.93],["B range (80-89)",2524,24.46],["A range (90-100)",3862,37.42]],"Advising_Needs":[["Advising Category","Estimated Students","Action Required"],["Urgent Intervention",1167,"Immediate meeting with advisor and academic dean"],["Academic Support",1742,"Schedule tutoring and study skills workshop"],["Progress Monitoring",1025,"Bi-weekly check-in with advisor"],["No Action Required",6386,"Standard semester review only"]],"Appointment_Schedule":[["Date","Time","Available Slots"],["2026-03-16","09:00",1],["2026-03-16","11:00",1],["2026-03-16","14:00",1],["2026-03-17","09:00",1],["2026-03-17","11:00",1],["2026-03-17","14:00",1],["2026-03-18","09:00",1],["2026-03-18","11:00",1],["2026-03-18","14:00",1],["2026-03-19","09:00",1],["2026-03-19","11:00",1],["2026-03-19","14:00",1],["2026-03-20","09:00",1],["2026-03-20","11:00",1],["2026-03-20","14:00",1]]},"metrics_text":"PDF total pages: 1\nExtracted page range: 1-1\n\n=== Page 1 ===\nSupport Metrics Report\nSupport Center performance summary\nOverview\nTOTAL TICKETS\nAVERAGE RESPONSE TIME (HRS)\nAVERAGE CUSTOMER\nSATISFACTION\n31 588\n15.03\n3.26\nMetrics by Issue Type\nIssue Type\n Tickets\n Avg Response\n (hrs)\n Avg Satisfaction\nПроблема\nпроизводительности\n 8 128\n 15.20\n 3.38\n \nОшибка\n 6 804\n 15.96\n 2.96\n \nЗапрос функции\n 6 118\n 14.63\n 3.31\n \nИнцидент\n 4 463\n 14.61\n 3.31\n \nЗапрос обслуживания\n 3 002\n 14.27\n 3.31\n \nОбслуживание\n 1 558\n 14.67\n 3.33\n \nТехническая проблема\n 1 515\n 14.70\n 3.35\n \nMetrics by Priority\nPriority\n Tickets\n Avg Response\n (hrs)\n Avg Satisfaction\nHigh\n 6 466\n 6.23\n 3.26\n \nLow\n 9 348\n 25.76\n 3.25\n \nMedium\n 15 774\n 12.28\n 3.26\n \nPeriod: 1 January 2023 – 31 December 2023. Values rounded to 2 decimal places.\n","metrics_email":["Monthly Support Metrics Report","manager@supportcenter.com","Hello,\n\nPlease find attached the monthly Support Metrics Report.\n\nKey figures for the period:\n- Total Tickets: 31 588\n- Average Customer Satisfaction: 3.26\n- Average Response Time: 15.03 hours\n\nThe report includes a full breakdown by issue type and priority.\n\nBest regards,\nSupport Analytics Team"],"sales_text":"Regional Sales Report\nDelivered Orders by Region\nRegion\nOrders\nCustomers\nRevenue\nAvg Order Value\nRevenue Share %\nАзиатско-Тихоокеанский регион\n2,946\n416\n467,815.61\n158.80\n21.5%\nБлижний Восток\n2,738\n393\n444,761.21\n162.44\n20.4%\nЕвропа\n2,892\n409\n458,045.46\n158.38\n21.0%\nЛатинская Америка\n2,603\n368\n395,713.16\n152.02\n18.2%\nСеверная Америка\n2,854\n412\n410,814.22\n143.94\n18.9%\nTotal\n14,033\n1,998\n2,177,149.66\n155.14\n100.0%\nSummary\nTotal Regions\n5\nTotal Delivered Orders\n14,033\nTotal Revenue\n2,177,149.66 RUB\nTop Region by Revenue\nАзиатско-Тихоокеанский регион\nSource: SALES_DW (ORDERS, CUSTOMERS), STATUS = 'Доставлен'. Revenue in RUB.","clv_pages":[{"body":"Email: avery.carter@x.dummyjson.com\nTier: Gold\nTotal_Spent: 1011.95\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Авдотья Карташов"},{"body":"Email: avery.perez@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 27.00\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Авдотья Петров"},{"body":"Email: alexander.jones@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 0.00\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Александр Жуков"},{"body":"Email: addison.wright@x.dummyjson.com\nTier: Platinum\nTotal_Spent: 3069.08\nAt_Risk: No","space_key":"CUSTCRM","title":"Алиса Рыжов"},{"body":"Email: hannah.robinson@x.dummyjson.com\nTier: Silver\nTotal_Spent: 724.83\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Анна Родионов"},{"body":"Email: aria.roberts@x.dummyjson.com\nTier: Silver\nTotal_Spent: 207.85\nAt_Risk: No","space_key":"CUSTCRM","title":"Арина Романов"},{"body":"Email: ethan.martinez@x.dummyjson.com\nTier: Platinum\nTotal_Spent: 3053.80\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Артём Мартынов"},{"body":"Email: william.gonzalez@x.dummyjson.com\nTier: Platinum\nTotal_Spent: 4586.91\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Василий Гончаров"},{"body":"Email: benjamin.foster@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 98.95\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Вениамин Фомин"},{"body":"Email: abigail.rivera@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 11.18\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Виктория Рыбаков"},{"body":"Email: gabriel.adams@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 182.54\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Гавриил Адамов"},{"body":"Email: henry.hill@x.dummyjson.com\nTier: Gold\nTotal_Spent: 1380.71\nAt_Risk: No","space_key":"CUSTCRM","title":"Генрих Холмов"},{"body":"Email: daniel.cook@x.dummyjson.com\nTier: Gold\nTotal_Spent: 1180.86\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Даниил Кокорев"},{"body":"Email: harper.kelly@x.dummyjson.com\nTier: Silver\nTotal_Spent: 264.85\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Дарья Ковалёв"},{"body":"Email: harper.turner@x.dummyjson.com\nTier: Silver\nTotal_Spent: 759.43\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Дарья Третьяков"},{"body":"Email: james.davis@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 0.00\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Джеймс Давыдов"},{"body":"Email: ava.taylor@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 62.00\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Ева Тихонов"},{"body":"Email: evelyn.gonzalez@x.dummyjson.com\nTier: Silver\nTotal_Spent: 774.71\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Евгения Гончаров"},{"body":"Email: evelyn.sanchez@x.dummyjson.com\nTier: Gold\nTotal_Spent: 1141.59\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Евгения Савельев"},{"body":"Email: jackson.evans@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 0.00\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Захар Евдокимов"},{"body":"Email: evan.reed@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 45.00\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Иван Рябинин"},{"body":"Email: isabella.anderson@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 63.97\nAt_Risk: No","space_key":"CUSTCRM","title":"Изабелла Андреев"},{"body":"Email: elijah.stewart@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 0.00\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Илья Степанов"},{"body":"Email: carter.baker@x.dummyjson.com\nTier: Gold\nTotal_Spent: 1482.45\nAt_Risk: No","space_key":"CUSTCRM","title":"Кирилл Бакланов"},{"body":"Email: lincoln.kelly@x.dummyjson.com\nTier: Silver\nTotal_Spent: 418.51\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Леонид Ковалёв"},{"body":"Email: liam.garcia@x.dummyjson.com\nTier: Silver\nTotal_Spent: 459.51\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Лиам Григорьев"},{"body":"Email: lily.lee@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 51.07\nAt_Risk: No","space_key":"CUSTCRM","title":"Лилия Леонов"},{"body":"Email: logan.torres@x.dummyjson.com\nTier: Silver\nTotal_Spent: 476.14\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Логан Тарасов"},{"body":"Email: lucas.gray@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 13.61\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Лука Громов"},{"body":"Email: luna.russell@x.dummyjson.com\nTier: Silver\nTotal_Spent: 361.63\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Луна Русаков"},{"body":"Email: madison.collins@x.dummyjson.com\nTier: Gold\nTotal_Spent: 929.14\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Мадина Колосов"},{"body":"Email: mason.parker@x.dummyjson.com\nTier: Gold\nTotal_Spent: 1413.99\nAt_Risk: No","space_key":"CUSTCRM","title":"Максим Панкратов"},{"body":"Email: mateo.nguyen@x.dummyjson.com\nTier: Silver\nTotal_Spent: 821.39\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Матвей Никитин"},{"body":"Email: michael.williams@x.dummyjson.com\nTier: Silver\nTotal_Spent: 275.23\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Михаил Васильев"},{"body":"Email: mia.rodriguez@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 28.03\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Мия Рогов"},{"body":"Email: natalie.harris@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 120.64\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Наталья Харитонов"},{"body":"Email: nicholas.bailey@x.dummyjson.com\nTier: Silver\nTotal_Spent: 474.14\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Николай Беляев"},{"body":"Email: noah.hernandez@x.dummyjson.com\nTier: Silver\nTotal_Spent: 595.58\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Ной Герасимов"},{"body":"Email: olivia.wilson@x.dummyjson.com\nTier: Platinum\nTotal_Spent: 2942.96\nAt_Risk: No","space_key":"CUSTCRM","title":"Оливия Виноградов"},{"body":"Email: scarlett.wright@x.dummyjson.com\nTier: Platinum\nTotal_Spent: 3362.01\nAt_Risk: No","space_key":"CUSTCRM","title":"Скарлетт Рыжов"},{"body":"Email: sophia.brown@x.dummyjson.com\nTier: Gold\nTotal_Spent: 1620.99\nAt_Risk: No","space_key":"CUSTCRM","title":"София Борисов"},{"body":"Email: sofia.mitchell@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 0.00\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Софья Михайлов"},{"body":"Email: stella.hughes@x.dummyjson.com\nTier: Silver\nTotal_Spent: 447.46\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Стелла Гуляев"},{"body":"Email: chloe.morales@x.dummyjson.com\nTier: Gold\nTotal_Spent: 1163.24\nAt_Risk: No","space_key":"CUSTCRM","title":"Хлоя Морозов"},{"body":"Email: charlotte.lopez@x.dummyjson.com\nTier: Gold\nTotal_Spent: 2359.28\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Шарлотта Логинов"},{"body":"Email: ella.adams@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 119.78\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Элла Адамов"},{"body":"Email: emily.johnson@x.dummyjson.com\nTier: Silver\nTotal_Spent: 759.11\nAt_Risk: No","space_key":"CUSTCRM","title":"Эмилия Иванов"},{"body":"Email: emma.miller@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 0.00\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Эмма Мельников"},{"body":"Email: jack.ward@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 75.07\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Яков Воронов"},{"body":"Email: jacob.cooper@x.dummyjson.com\nTier: Bronze\nTotal_Spent: 0.00\nAt_Risk: Yes","space_key":"CUSTCRM","title":"Яков Куприянов"}],"clv_customers":[["Авдотья Карташов","avery.carter@x.dummyjson.com",3,1011.95,"2025-08-14 23:02:37.781806+00"],["Авдотья Петров","avery.perez@x.dummyjson.com",1,27.0,"2025-04-24 23:02:37.781806+00"],["Александр Жуков","alexander.jones@x.dummyjson.com",0,0.0,null],["Алиса Рыжов","addison.wright@x.dummyjson.com",5,3069.08,"2026-02-24 23:02:37.781806+00"],["Анна Родионов","hannah.robinson@x.dummyjson.com",2,724.83,"2025-10-25 23:02:37.781806+00"],["Арина Романов","aria.roberts@x.dummyjson.com",2,207.85,"2026-01-17 23:02:37.781806+00"],["Артём Мартынов","ethan.martinez@x.dummyjson.com",3,3053.8,"2025-09-24 23:02:37.781806+00"],["Василий Гончаров","william.gonzalez@x.dummyjson.com",4,4586.91,"2026-01-26 23:02:37.781806+00"],["Вениамин Фомин","benjamin.foster@x.dummyjson.com",1,98.95,"2026-02-28 23:02:37.781806+00"],["Виктория Рыбаков","abigail.rivera@x.dummyjson.com",1,11.18,"2025-04-21 23:02:37.781806+00"],["Гавриил Адамов","gabriel.adams@x.dummyjson.com",3,182.54,"2025-07-02 23:02:37.781806+00"],["Генрих Холмов","henry.hill@x.dummyjson.com",6,1380.71,"2026-02-22 23:02:37.781806+00"],["Даниил Кокорев","daniel.cook@x.dummyjson.com",3,1180.86,"2025-08-13 23:02:37.781806+00"],["Дарья Ковалёв","harper.kelly@x.dummyjson.com",1,264.85,"2025-03-20 23:02:37.781806+00"],["Дарья Третьяков","harper.turner@x.dummyjson.com",3,759.43,"2026-03-04 23:02:37.781806+00"],["Джеймс Давыдов","james.davis@x.dummyjson.com",0,0.0,null],["Ева Тихонов","ava.taylor@x.dummyjson.com",1,62.0,"2025-10-20 23:02:37.781806+00"],["Евгения Гончаров","evelyn.gonzalez@x.dummyjson.com",3,774.71,"2025-10-13 23:02:37.781806+00"],["Евгения Савельев","evelyn.sanchez@x.dummyjson.com",5,1141.59,"2026-01-04 23:02:37.781806+00"],["Захар Евдокимов","jackson.evans@x.dummyjson.com",0,0.0,null],["Иван Рябинин","evan.reed@x.dummyjson.com",1,45.0,"2025-05-01 23:02:37.781806+00"],["Изабелла Андреев","isabella.anderson@x.dummyjson.com",2,63.97,"2026-03-04 23:02:37.781806+00"],["Илья Степанов","elijah.stewart@x.dummyjson.com",0,0.0,null],["Кирилл Бакланов","carter.baker@x.dummyjson.com",2,1482.45,"2026-02-10 23:02:37.781806+00"],["Леонид Ковалёв","lincoln.kelly@x.dummyjson.com",1,418.51,"2026-02-08 23:02:37.781806+00"],["Лиам Григорьев","liam.garcia@x.dummyjson.com",1,459.51,"2025-05-16 23:02:37.781806+00"],["Лилия Леонов","lily.lee@x.dummyjson.com",2,51.07,"2026-01-25 23:02:37.781806+00"],["Логан Тарасов","logan.torres@x.dummyjson.com",1,476.14,"2025-10-29 23:02:37.781806+00"],["Лука Громов","lucas.gray@x.dummyjson.com",1,13.61,"2025-08-19 23:02:37.781806+00"],["Луна Русаков","luna.russell@x.dummyjson.com",2,361.63,"2025-09-10 23:02:37.781806+00"],["Мадина Колосов","madison.collins@x.dummyjson.com",2,929.14,"2025-11-24 23:02:37.781806+00"],["Максим Панкратов","mason.parker@x.dummyjson.com",3,1413.99,"2026-02-22 23:02:37.781806+00"],["Матвей Никитин","mateo.nguyen@x.dummyjson.com",2,821.39,"2025-12-04 23:02:37.781806+00"],["Михаил Васильев","michael.williams@x.dummyjson.com",1,275.23,"2025-11-11 23:02:37.781806+00"],["Мия Рогов","mia.rodriguez@x.dummyjson.com",2,28.03,"2025-12-23 23:02:37.781806+00"],["Наталья Харитонов","natalie.harris@x.dummyjson.com",1,120.64,"2026-02-28 23:02:37.781806+00"],["Николай Беляев","nicholas.bailey@x.dummyjson.com",3,474.14,"2025-12-22 23:02:37.781806+00"],["Ной Герасимов","noah.hernandez@x.dummyjson.com",3,595.58,"2025-11-24 23:02:37.781806+00"],["Оливия Виноградов","olivia.wilson@x.dummyjson.com",3,2942.96,"2026-02-26 23:02:37.781806+00"],["Скарлетт Рыжов","scarlett.wright@x.dummyjson.com",4,3362.01,"2026-01-18 23:02:37.781806+00"],["София Борисов","sophia.brown@x.dummyjson.com",2,1620.99,"2026-02-07 23:02:37.781806+00"],["Софья Михайлов","sofia.mitchell@x.dummyjson.com",0,0.0,null],["Стелла Гуляев","stella.hughes@x.dummyjson.com",3,447.46,"2025-12-24 23:02:37.781806+00"],["Хлоя Морозов","chloe.morales@x.dummyjson.com",3,1163.24,"2026-02-06 23:02:37.781806+00"],["Шарлотта Логинов","charlotte.lopez@x.dummyjson.com",1,2359.28,"2026-01-08 23:02:37.781806+00"],["Элла Адамов","ella.adams@x.dummyjson.com",3,119.78,"2025-11-25 23:02:37.781806+00"],["Эмилия Иванов","emily.johnson@x.dummyjson.com",3,759.11,"2026-01-19 23:02:37.781806+00"],["Эмма Мельников","emma.miller@x.dummyjson.com",0,0.0,"2025-04-24 23:02:37.781806+00"],["Яков Воронов","jack.ward@x.dummyjson.com",1,75.07,"2026-01-19 23:02:37.781806+00"],["Яков Куприянов","jacob.cooper@x.dummyjson.com",0,0.0,"2025-03-10 23:02:37.781806+00"]]}'''


if __name__ == "__main__":
    unittest.main()
