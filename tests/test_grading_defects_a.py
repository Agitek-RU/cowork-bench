"""Grading defects found in the DeepSeek Flash run (set A): each repaired checker
is fed the model's real output, taken from its trial transcript, and must pass
it; a wrong variant must still fail. PostgreSQL is replaced by fixed rows."""
import contextlib
import functools
import gzip
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import types
import unittest
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from unittest.mock import patch

import openpyxl
from docx import Document
from pptx import Presentation
from pptx.util import Inches

from tests.test_canvas_integrity import CanvasIntegrityTests

ROOT = Path(__file__).resolve().parents[1]
POOL = ROOT / "tasks/finalpool"
UTC = timezone.utc


class Cursor:
    """Answers each query with the first canned result whose key is in the SQL."""

    def __init__(self, answers):
        self.answers, self.result, self.queries = answers, [], []

    def execute(self, sql, params=None):
        self.queries.append(sql)
        for key, rows in self.answers:
            if key in sql:
                self.result = rows(sql) if callable(rows) else rows
                return
        self.result = []

    def fetchall(self):
        return self.result

    def fetchone(self):
        return self.result[0] if self.result else None

    def close(self):
        pass


def database(answers=()):
    cursor = Cursor(list(answers))
    connection = types.SimpleNamespace(cursor=lambda: cursor, close=lambda: None,
                                       commit=lambda: None, rollback=lambda: None)
    return cursor, types.SimpleNamespace(connect=lambda **kw: connection)


def load(task, part="evaluation/main.py", answers=()):
    """Import a task module with PostgreSQL replaced; returns (module, cursor)."""
    cursor, fake = database(answers)
    spec = importlib.util.spec_from_file_location(f"defect_{task}", POOL / task / part)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"psycopg2": fake}), contextlib.redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module, cursor


def run(fn, *args, answers=()):
    """Run a checker step with PostgreSQL replaced; returns its printed report."""
    _, fake = database(answers)
    out = io.StringIO()
    with patch.dict(sys.modules, {"psycopg2": fake}), patch.dict(fn.__globals__, {"psycopg2": fake}), \
            contextlib.redirect_stdout(out):
        fn(*args)
    return out.getvalue()


def failed(report, name):
    return any("[FAIL" in line and name in line for line in report.splitlines())


@functools.lru_cache(maxsize=None)
def seed(*tables):
    """Rows of the named tables from the seed dump, as dicts of strings."""
    found, current = {}, None
    with gzip.open(ROOT / "db/init.sql.gz", "rt", encoding="utf-8") as dump:
        for line in dump:
            if current is None:
                for table in tables:
                    if line.startswith(f"COPY {table} ("):
                        columns = [c.strip().strip('"') for c in
                                   line[len(f"COPY {table} ("):line.index(") FROM")].split(",")]
                        current = (table, columns, [])
                        break
            elif line.startswith("\\."):
                found[current[0]] = [dict(zip(current[1], row)) for row in current[2]]
                current = None
                if len(found) == len(tables):
                    break
            else:
                current[2].append([None if v == "\\N" else v.replace("\\\\", "\\")
                                   for v in line.rstrip("\n").split("\t")])
    return found


def workbook(path, sheets):
    book = openpyxl.Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    book.save(path)


class Workspace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)


# --- terminal-insales-pdf-excel-ppt-email -----------------------------------

RECALLED = (16, 72, 74)


def recall_rows(sql):
    """What PostgreSQL answers the checker's recall queries, from the seed:
    the status filter applies only when the query asks for it."""
    rows = []
    for order in seed("wc.orders")["wc.orders"]:
        if "status NOT IN" in sql and order["status"] in ("cancelled", "refunded", "failed"):
            continue
        for item in json.loads(order["line_items"]):
            if int(item["product_id"]) in RECALLED:
                rows.append((order, item))
    if "GROUP BY" in sql:
        per = defaultdict(Decimal)
        for _, item in rows:
            per[item["product_id"]] += Decimal(str(item["total"]))
        return [(max(per.values()),)]
    return [(sum(Decimal(str(i["total"])) for _, i in rows), sum(int(i["quantity"]) for _, i in rows),
             len({o["id"] for o, _ in rows}),
             len({json.loads(o["billing"])["email"].lower() for o, _ in rows}))]


class RecallTests(Workspace):
    task = "terminal-insales-pdf-excel-ppt-email"

    def test_every_order_status_counts_and_model_workbook_passes(self):
        module, cursor = load(self.task, answers=[("jsonb_array_elements", recall_rows)])
        self.assertFalse(any("status" in q for q in cursor.queries))
        self.assertEqual((module.EXPECTED["total_units"], module.EXPECTED["total_orders"],
                          round(module.EXPECTED["total_revenue"], 2), module.EXPECTED["unique_customers"]),
                         (51, 22, 12050.42, 15))
        # The model's figures (transcript: 51 units, 22 orders, $12,050.42, 15
        # customers) are the reference workbook's.
        shutil.copy(POOL / self.task / "groundtruth_workspace/Recall_Impact_Assessment.xlsx", self.workspace)
        report = run(module.check_excel, str(self.workspace))
        self.assertNotIn("[FAIL][CRITICAL]", report)

    def test_cancelled_orders_left_out_still_fail(self):
        module, _ = load(self.task, answers=[("jsonb_array_elements", recall_rows)])
        path = self.workspace / "Recall_Impact_Assessment.xlsx"
        shutil.copy(POOL / self.task / "groundtruth_workspace/Recall_Impact_Assessment.xlsx", path)
        book = openpyxl.load_workbook(path)
        summary = book["Financial_Summary"]
        for row, value in ((2, 44), (3, 19), (4, 11443.38)):
            summary.cell(row, 2).value = value
        book.save(path)
        report = run(module.check_excel, str(self.workspace))
        self.assertTrue(failed(report, "Financial_Summary total units"))
        self.assertTrue(failed(report, "Financial_Summary revenue"))


# --- terminal-insales-yf-ppt-notion-email -----------------------------------

MARKET_CORRELATION = {  # the model's market_correlation.json, as its script wrote it
    "method": "Pearson correlation between monthly e-commerce revenue ...",
    "overlapping_months": ["2026-02", "2026-03"],
    "correlations": {"MGNT.ME": -1.0, "SBER.ME": -1.0, "EQUAL_WEIGHT_BENCHMARK": -1.0},
    "recommendation": "market-aligned pricing",
    "recommendation_logic": {
        "abs_correlation_with_MGNT_MVE_gt_0.5": "market-aligned pricing",
        "correlation_with_MGNT_MVE_lt_-0.3": "counter-cyclical promotions",
        "otherwise": "independent pricing strategy",
        "applied": "MGNT.ME correlation = -1.0",
    },
}
CATEGORY_ANALYSIS = {  # the model's category_market_analysis.json (ranking as it printed it)
    "methodology": "category revenue is the sum of order line totals ...",
    "ranking": ["ТВ и домашний кинотеатр", "Электроника", "Аудио", "Колонки", "Наушники",
                "Часы", "Камеры", "Бытовая техника"],
    "top3": [{"rank": 1, "category": "ТВ и домашний кинотеатр", "revenue": 20713.32},
             {"rank": 2, "category": "Электроника", "revenue": 17524.84},
             {"rank": 3, "category": "Аудио", "revenue": 12398.0}],
}


class MarketStrategyTests(Workspace):
    task = "terminal-insales-yf-ppt-notion-email"

    def run_scripts(self, correlation, categories):
        module, _ = load(self.task)
        module.EXPECTED = {"expected_rec": "market-aligned pricing", "top_category": "электроника",
                           "consumer_corr": -1.0, "consumer_pct_change": None}
        for name, data in (("market_correlation.json", correlation), ("category_market_analysis.json", categories)):
            (self.workspace / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return run(module.check_scripts, str(self.workspace))

    def test_model_json_passes(self):
        report = self.run_scripts(MARKET_CORRELATION, CATEGORY_ANALYSIS)
        self.assertFalse(failed(report, "recommendation matches recomputed correlation rule"))
        self.assertFalse(failed(report, "top category == DB-computed top category"))

    def test_wrong_recommendation_and_missing_category_fail(self):
        wrong = dict(MARKET_CORRELATION, recommendation="independent pricing strategy")
        categories = {"ranking": ["ТВ и домашний кинотеатр", "Аудио"]}
        report = self.run_scripts(wrong, categories)
        self.assertTrue(failed(report, "recommendation matches recomputed correlation rule"))
        self.assertTrue(failed(report, "top category == DB-computed top category"))

    def test_rules_listed_without_an_answer_are_no_recommendation(self):
        module, _ = load(self.task)
        rules = {"recommendation_logic": MARKET_CORRELATION["recommendation_logic"]}
        text = json.dumps(rules, ensure_ascii=False).lower()
        self.assertIsNone(module._recommendation(rules, text))


# --- terminal-moex-sf-gsheet-word-gcal ---------------------------------------

class BonusKeyTests(unittest.TestCase):
    def test_bonus_amount_is_read_not_bonus_percentage(self):
        module, _ = load("terminal-moex-sf-gsheet-word-gcal")
        # A row of the model's current_bonuses.json.
        row = {"name": "Аиша Андреев", "region": "Азиатско-Тихоокеанский регион",
               "salary": 39661.0, "bonus_percentage": 10.0, "bonus_amount": 3966.1}
        self.assertEqual(module._get(row, "bonus amount", "bonus", "current bonus", "current_bonus"), 3966.1)
        self.assertEqual(module._get({"Bonus Amount": 1.0}, "bonus amount"), 1.0)
        # Without an amount the percentage is still what comes back, and C4 fails on it.
        row.pop("bonus_amount")
        self.assertEqual(module._get(row, "bonus amount", "bonus", "current bonus", "current_bonus"), 10.0)


# --- terminal-sf-hr-excel-word-gcal-email ------------------------------------

HR_EMAIL = ("Dear HR Leadership,\n\nPlease find below the key findings of the annual performance review cycle "
            "for all seven departments (50,000 employees):\n\n- Overall average performance rating: 3.20\n"
            "- Highest-rated department: Инженерия (avg 3.21)\n- Total underperformers (rating below 2): "
            "2,553 employees (5.1% of the workforce)\n\nFor reference, 17,472 employees (34.9%) are high "
            "performers with a rating of 4 or above.")
HR_DEPTS = ["Инженерия", "Кадры", "НИОКР", "Операции", "Поддержка", "Продажи", "Финансы"]
HR_SLOTS = [(9, 14), (10, 14), (11, 14), (12, 14), (12, 16), (13, 14), (13, 16)]


class HrReviewTests(unittest.TestCase):
    task = "terminal-sf-hr-excel-word-gcal-email"

    def exp(self):
        return {"overall_avg": 3.2, "total_under": 2553, "depts": {d: {} for d in HR_DEPTS}}

    def email(self, body):
        row = (1, "Annual Performance Review Cycle - Department Summary", '["hr_leadership@company.com"]', body)
        return [("email.messages", [row])]

    def test_model_events_and_email_pass(self):
        module, _ = load(self.task)
        # The events the model created (no zone given: stored as written).
        events = [(f"Performance Review - {d}", "", datetime(2026, 3, day, hour, tzinfo=UTC),
                   datetime(2026, 3, day, hour + 1, tzinfo=UTC)) for d, (day, hour) in zip(HR_DEPTS, HR_SLOTS)]
        report = run(module.check_gcal, self.exp(), answers=[("gcal.events", events)])
        self.assertNotIn("[FAIL", report)
        report = run(module.check_email, self.exp(), answers=self.email(HR_EMAIL))
        self.assertFalse(failed(report, "underperformer count"))
        self.assertFalse(failed(report, "overall avg rating"))

    def test_wrong_count_fails(self):
        module, _ = load(self.task)
        report = run(module.check_email, self.exp(), answers=self.email(HR_EMAIL.replace("2,553", "2,535")))
        self.assertTrue(failed(report, "underperformer count"))

    def test_grouped_numbers(self):
        module, _ = load(self.task)
        self.assertEqual(module._integers("2 553 и 2 553, 2 553; 1 449 805,20"), {2553})


# --- yt-fireship-scholarly-excel-teamly --------------------------------------

FIRESHIP_MAPPING = [  # the model's Video_Paper_Mapping, as written to the workbook
    ["Video_Rank", "Video_Title", "Video_Views", "Tech_Topic", "Paper_Count", "Top_Paper_Title",
     "Top_Paper_Year", "Top_Paper_Citations"],
    [1, "Big Tech in panic mode... Did DeepSeek R1 just pop the AI bubble?", 3878491, "AI and Large Language Models", 2,
     "DeepSeek R1: Incentivizing Reasoning Capability in LLMs via Reinforcement Learning", 2024, 1204],
    [2, "This free Chinese AI just crushed OpenAI's $200 o1 model...", 3115193, "AI and Large Language Models", 2,
     "DeepSeek R1: Incentivizing Reasoning Capability in LLMs via Reinforcement Learning", 2024, 1204],
    [3, "100+ Linux Things you Need to Know", 2891861, "Linux and Systems", 2,
     "Performance Analysis of Linux Kernel Scheduler Algorithms in Cloud Environments", 2024, 245],
    [4, "25 crazy software bugs explained", 2496715, "Software Engineering", 2,
     "Automated Detection and Classification of Software Bugs Using Deep Learning", 2024, 312],
    [5, "Some bad code just broke a billion Windows machines", 2467547, "Security", 2,
     "Supply Chain Security Vulnerabilities in Open Source Software: A Systematic Review", 2024, 334],
    [6, "DeepSeek stole our tech... says OpenAI", 2436569, "AI and Large Language Models", 2,
     "DeepSeek R1: Incentivizing Reasoning Capability in LLMs via Reinforcement Learning", 2024, 1204],
    [7, "Microsoft’s new chip looks like science fiction…", 2329914, "Hardware and Computing", 2,
     "Next-Generation Quantum-Classical Hybrid Computing Architectures", 2024, 423],
    [8, "Hackers are destroying the Internet's history book right now", 1927279, "Security", 2,
     "Supply Chain Security Vulnerabilities in Open Source Software: A Systematic Review", 2024, 334],
]
TITLES_IN_ORDER = "Video_Paper_Mapping has all 8 expected video titles in order"


class FireshipTitleTests(Workspace):
    task = "yt-fireship-scholarly-excel-teamly"

    def check(self, rows):
        module, _ = load(self.task)
        workbook(self.workspace / "Tech_Research_Map.xlsx", {"Video_Paper_Mapping": rows, "All_Papers": [["Tech_Topic"]]})
        return run(module.check_excel, str(self.workspace))

    def test_curly_apostrophe_title_passes(self):
        self.assertFalse(failed(self.check(FIRESHIP_MAPPING), TITLES_IN_ORDER))

    def test_swapped_titles_fail(self):
        rows = [list(r) for r in FIRESHIP_MAPPING]
        rows[7][1], rows[8][1] = rows[8][1], rows[7][1]
        self.assertTrue(failed(self.check(rows), TITLES_IN_ORDER))


# --- canvas-at-risk-intervention ---------------------------------------------

AT_RISK_EMAIL = ("Dear Academic Support Team,\n\nPlease find attached the At_Risk_Report.xlsx workbook with the "
                 "at-risk student intervention analysis for all 22 courses.\n\nSUMMARY\n- At-risk students "
                 "identified: 2,204 unique students (2,297 at-risk course enrollments) with a current score "
                 "below 50.\n- Risk levels: 1,065 Critical (score below 40) and 1,232 Warning (score 40 to "
                 "below 50).")
AT_RISK_CHECK = "Email to academic-support@uni.edu with correct subject and at-risk total in body"


class AtRiskEmailTests(unittest.TestCase):
    def check(self, body):
        module, _ = load("canvas-at-risk-intervention")
        module.db_at_risk_total = lambda: 2297
        row = (1, "At-Risk Student Intervention Report", '["academic-support@uni.edu"]', body)
        return run(module.check_email, answers=[("email.messages", [row])])

    def test_grouped_total_passes(self):
        self.assertFalse(failed(self.check(AT_RISK_EMAIL), AT_RISK_CHECK))

    def test_unique_students_only_fails(self):
        body = AT_RISK_EMAIL.replace(" (2,297 at-risk course enrollments)", "")
        self.assertTrue(failed(self.check(body), AT_RISK_CHECK))


# --- canvas-enrollment-ppt-gsheet --------------------------------------------

ENROLLMENT_SLIDES = {  # the model's slide bodies, as it printed them back
    1: "Total Courses: 22\nTotal Enrollments: 32663\nTotal Students: 32593\nAverage Enrollments per Course: 1484.68\n"
       "Largest Course: Креативные вычисления и культура (Осень 2014) (2501 enrollments)\n"
       "Smallest Course: Прикладная аналитика и алгоритмы (Осень 2014) (369 enrollments)",
    2: "1. Креативные вычисления и культура (Осень 2014) (CCC-2014J) - 2501 enrollments\n"
       "2. Основы финансов (Осень 2014) (FFF-2014J) - 2369 enrollments\n"
       "3. Биохимия и биоинформатика (Осень 2014) (BBB-2014J) - 2296 enrollments\n"
       "4. Основы финансов (Осень 2013) (FFF-2013J) - 2285 enrollments\n"
       "5. Биохимия и биоинформатика (Осень 2013) (BBB-2013J) - 2241 enrollments",
    3: "By Enrollment Type\nStudents: 32593 (99.8%)\nTeachers: 41 (0.1%)\nTeaching Assistants: 29 (0.1%)\n"
       "By Enrollment Status\nActive: 22591 (69.2%)\nCompleted: 10072 (30.8%)",
}


class EnrollmentTests(Workspace):
    task = "canvas-enrollment-ppt-gsheet"
    prepare = CanvasIntegrityTests.prepare
    run_evaluator = CanvasIntegrityTests.run_evaluator

    def deck(self, slides):
        self.prepare(self.task)
        path = self.workspace / "Enrollment_Overview.pptx"
        presentation = Presentation(path)
        for index, text in slides.items():
            body = [s for s in presentation.slides[index].shapes if s.has_text_frame][1]
            body.text_frame.text = text
        presentation.save(path)

    def test_plural_average_label_passes(self):
        self.deck(ENROLLMENT_SLIDES)
        self.assertEqual(self.run_evaluator(self.task), 0)

    def test_wrong_average_fails(self):
        slides = dict(ENROLLMENT_SLIDES)
        slides[1] = slides[1].replace("1484.68", "1484.86")
        self.deck(slides)
        self.assertEqual(self.run_evaluator(self.task), 1)


# --- canvas-exam-prep-scheduler ----------------------------------------------

GOV, FIN = "Глобальное управление и геополитика", "Основы финансов"
BELOW_80 = [  # 100-point quizzes under the threshold: ROUND(AVG(score), 1) over the seed
    (f"{GOV} (Осень 2014)", "CMA 37442", Decimal("75.5")), (f"{GOV} (Весна 2014)", "CMA 37432", Decimal("74.4")),
    (f"{GOV} (Осень 2013)", "CMA 37422", Decimal("78.3")),
    (f"{FIN} (Осень 2014)", "CMA 34909", Decimal("77.1")), (f"{FIN} (Осень 2014)", "CMA 34906", Decimal("77.2")),
    (f"{FIN} (Весна 2014)", "CMA 34897", Decimal("74.6")), (f"{FIN} (Весна 2014)", "CMA 34893", Decimal("75.1")),
    (f"{FIN} (Осень 2013)", "CMA 34884", Decimal("76.2")), (f"{FIN} (Осень 2013)", "CMA 34880", Decimal("76.5")),
    (f"{FIN} (Весна 2013)", "CMA 34870", Decimal("76.0")), (f"{FIN} (Весна 2013)", "CMA 34867", Decimal("76.6")),
]
EXAM_SESSIONS = [  # the model's Review Schedule rows and its event descriptions
    (f"{GOV} (Весна 2014)", "2026-03-16", "74.43"), (f"{GOV} (Осень 2013)", "2026-03-17", "78.33"),
    (f"{GOV} (Осень 2014)", "2026-03-18", "75.48"), (f"{FIN} (Весна 2013)", "2026-03-19", "76.0"),
    (f"{FIN} (Весна 2014)", "2026-03-20", "74.6"), (f"{FIN} (Осень 2013)", "2026-03-23", "76.16"),
    (f"{FIN} (Осень 2014)", "2026-03-24", "77.1"),
]
SCHEDULE_CHECK = "Review Schedule: по одной сессии на нужный курс"
CALENDAR_CHECK = "Calendar: события на нужные курсы с упоминанием среднего балла"


class ExamPrepTests(Workspace):
    task = "canvas-exam-prep-scheduler"

    def courses(self):
        return sorted({c for c, _, _ in BELOW_80})

    def schedule(self, sessions):
        module, _ = load(self.task)
        rows = [["Course", "Topic", "Date", "Time", "Room"]]
        for course, day, _ in sessions:
            rows.append([course, f"Quiz Review: {course.split(' (')[0]}", day, "16:00-17:30", "101"])
        workbook(self.workspace / "Exam_Prep.xlsx", {"Review Schedule": rows})
        return run(module.check_excel, str(self.workspace), BELOW_80, BELOW_80, self.courses())

    def calendar(self, sessions):
        module, _ = load(self.task)
        events = [(f"{course} - Quiz Review Session",
                   f"Quiz: CMA. Average score: {score}/100 (below focus threshold of 80).",
                   datetime.fromisoformat(f"{day}T16:00:00+00:00")) for course, day, score in sessions]
        by_course = defaultdict(list)
        for course, _, avg in BELOW_80:
            by_course[course].append(avg)
        return run(module.check_calendar, self.courses(), dict(by_course), answers=[("gcal.events", events)])

    def test_model_schedule_and_events_pass(self):
        self.assertFalse(failed(self.schedule(EXAM_SESSIONS), SCHEDULE_CHECK))
        self.assertFalse(failed(self.calendar(EXAM_SESSIONS), CALENDAR_CHECK))

    def test_weekend_session_and_wrong_score_fail(self):
        weekend = list(EXAM_SESSIONS)
        weekend[-1] = (weekend[-1][0], "2026-03-21", weekend[-1][2])
        self.assertTrue(failed(self.schedule(weekend), SCHEDULE_CHECK))
        wrong = list(EXAM_SESSIONS)
        wrong[2] = (wrong[2][0], wrong[2][1], "73.48")
        self.assertTrue(failed(self.calendar(wrong), CALENDAR_CHECK))

    def test_reference_workbook_passes(self):
        module, _ = load(self.task)
        shutil.copy(POOL / self.task / "groundtruth_workspace/Exam_Prep.xlsx", self.workspace)
        book = openpyxl.load_workbook(self.workspace / "Exam_Prep.xlsx")
        courses = sorted({r[0] for r in book["Review Schedule"].iter_rows(min_row=2, values_only=True) if r[0]})
        report = run(module.check_excel, str(self.workspace), [], [], courses)
        self.assertFalse(failed(report, SCHEDULE_CHECK))


# --- canvas-grade-distribution-word ------------------------------------------

class GradeDistributionWordTests(Workspace):
    task = "canvas-grade-distribution-word"
    bands = {"A": 9477, "B": 2802, "C": 2196, "D": 1113, "F": 640}

    def report(self, paragraph):
        module, _ = load(self.task)
        doc = Document()
        doc.add_heading("Grade Distribution Report: FFF-2013J", 1)
        table = doc.add_table(rows=0, cols=3)
        for row in [["Grade Band", "Count", "Percentage"], ["A", "9477", "58.40%"], ["B", "2802", "17.27%"],
                    ["C", "2196", "13.53%"], ["D", "1113", "6.86%"], ["F", "640", "3.94%"]]:
            cells = table.add_row().cells
            for cell, text in zip(cells, row):
                cell.text = text
        doc.add_paragraph(paragraph)
        doc.save(self.workspace / "Grade_Report.docx")
        return run(module.check_word, str(self.workspace), 16228, self.bands)

    def test_russian_grouping_passes(self):
        # The model's paragraph.
        text = ("Всего оценено 16 228 работ. Наиболее распространённая категория оценок — A (9 477 работ, "
                "58,40%). Общая тенденция успеваемости группы высокая.")
        self.assertFalse(failed(self.report(text), "Word doc mentions total submissions"))

    def test_wrong_total_fails(self):
        self.assertTrue(failed(self.report("Всего оценено 16 282 работ."), "Word doc mentions total submissions"))


# --- canvas-grade-equity-excel-word-gcal -------------------------------------

EQUITY_CHECK = "CRITICAL: GCal — встреча Action Required курса"


class GradeEquityCalendarTests(unittest.TestCase):
    def check(self, summary, start):
        module, _ = load("canvas-grade-equity-excel-word-gcal")
        description = ("Проверка справедливости оценивания (faculty review) по курсу «Биохимия и биоинформатика» "
                       "(BBB-2013J / BBB-2014J). Детали: средний балл упал с 77,0 до 64,3 — разница −12,7.")
        event = (summary, description, start, start.replace(minute=45))
        return run(module.check_calendar, answers=[("gcal.events", [event])])

    def test_russian_course_name_passes(self):
        # The model's event: 10:00-10:45 on 18 March, given in Europe/London.
        report = self.check("Биохимия и биоинформатика Grade Equity Review", datetime(2026, 3, 18, 10, tzinfo=UTC))
        self.assertFalse(failed(report, EQUITY_CHECK))

    def test_outside_the_week_or_other_course_fails(self):
        report = self.check("Биохимия и биоинформатика Grade Equity Review", datetime(2026, 3, 23, 10, tzinfo=UTC))
        self.assertTrue(failed(report, EQUITY_CHECK))
        report = self.check("Основы финансов Grade Equity Review", datetime(2026, 3, 18, 10, tzinfo=UTC))
        self.assertTrue(failed(report, EQUITY_CHECK))


# --- canvas-grade-report-ppt-email -------------------------------------------

GRADE_DIST = [("Distinction", 9, 87.37), ("Fail", 6, 33.49), ("Merit", 185, 76.48), ("Pass", 164, 60.18)]
DIST_CHECK = "Slide 'Grade Distribution': all categories with correct count+average"


class GradeReportSlideTests(Workspace):
    def check(self, table):
        module, _ = load("canvas-grade-report-ppt-email")
        presentation = Presentation()
        for title in ("Grade Analysis Report", "Grade Distribution"):
            slide = presentation.slides.add_slide(presentation.slide_layouts[5])
            slide.shapes.title.text = title
        slide.shapes.add_table(len(table), 3, Inches(0.8), Inches(1.6), Inches(8.4), Inches(3.2))
        for r, row in enumerate(table):
            for c, text in enumerate(row):
                slide.shapes[-1].table.cell(r, c).text = text
        presentation.save(self.workspace / "Grade_Report.pptx")
        return run(module.check_pptx, str(self.workspace), "course", GRADE_DIST, (364, 364, 68.69))

    def test_table_on_slide_is_read(self):
        # The model's add_table call.
        table = [["Grade Category", "Number of Students", "Average Score"], ["Distinction", "9", "87.37"],
                 ["Fail", "6", "33.49"], ["Merit", "185", "76.48"], ["Pass", "164", "60.18"]]
        self.assertFalse(failed(self.check(table), DIST_CHECK))

    def test_wrong_average_in_table_fails(self):
        table = [["Grade Category", "Number of Students", "Average Score"], ["Distinction", "9", "87.73"],
                 ["Fail", "6", "33.49"], ["Merit", "185", "76.48"], ["Pass", "164", "60.18"]]
        self.assertTrue(failed(self.check(table), DIST_CHECK))


# --- scholarly-arxiv-ppt-gsheet ----------------------------------------------

class ScholarlySetupTests(unittest.TestCase):
    def test_setup_clears_seeded_scholar_papers(self):
        # The seed's Google Scholar table holds on-topic papers the model found.
        titles = [r["title"] for r in seed("scholarly.scholar_papers")["scholarly.scholar_papers"]]
        self.assertTrue(any("Reasoning" in t for t in titles))
        module, cursor = load("scholarly-arxiv-ppt-gsheet", "preprocess/main.py")
        _, fake = database()
        connection = fake.connect()
        connection.cursor = lambda: contextlib.nullcontext(cursor)
        module.clear_schemas(connection)
        self.assertIn("DELETE FROM scholarly.scholar_papers", cursor.queries)


# --- sf-insales-order-reconciliation-excel-word-email ------------------------

RECON_SHEETS = {  # the model's write_data_to_excel calls
    "DW_Summary": [["Region", "Total_Orders", "Total_Revenue", "Avg_Order_Value"],
                   ["Азиатско-Тихоокеанский регион", 4198, 642644.81, 153.08], ["Ближний Восток", 3872, 602107.55, 155.5],
                   ["Европа", 4100, 648798.47, 158.24], ["Латинская Америка", 3697, 549129.15, 148.53],
                   ["Северная Америка", 4133, 606318.35, 146.7]],
    "Store_Summary": [["Status", "Order_Count", "Total_Amount"], ["cancelled", 8, 4547.42], ["completed", 72, 30296.82],
                      ["failed", 5, 2130.43], ["on-hold", 15, 6845.7], ["pending", 13, 4514.01],
                      ["processing", 28, 9121.35], ["refunded", 9, 4256.31]],
    "Cross_Reference": [["Metric", "DW_Value", "Store_Value", "Difference"],
                        ["Total_Revenue", 3048998.33, 61712.04, 2987286.29], ["Total_Orders", 20000, 150, 19850],
                        ["Avg_Order_Value", 152.45, 411.41, -258.96]],
    "Audit_Notes": [["Finding", "Detail"],
                    ["Significant total revenue discrepancy", "DW total revenue is 3,048,998.33 versus 61,712.04"],
                    ["Order count mismatch", "DW contains 20,000 orders while the store contains 150 orders"],
                    ["Average order value divergence", "DW average order value is 152.45 versus 411.41"]],
}


class ReconciliationTests(Workspace):
    task = "sf-insales-order-reconciliation-excel-word-email"

    def evaluate(self, sheets):
        module, _ = load(self.task)
        workbook(self.workspace / "Order_Reconciliation_Report.xlsx", sheets)
        doc = Document()
        doc.add_heading("Q1 Order Reconciliation Audit Report", 0)
        for heading in ("Data Warehouse Analysis", "Online Store Analysis", "Reconciliation Findings"):
            doc.add_heading(heading, 1)
            doc.add_paragraph("Сверка данных.")
        doc.save(self.workspace / "Reconciliation_Audit.docx")
        (self.workspace / "reconciler.py").write_text("print()\n")
        answers = [("subject ILIKE '%reconciliation%'", [("Q1 Order Reconciliation Complete", '["finance@company.com"]')]),
                   ("COUNT(*)", [(0,)])]
        _, fake = database(answers)
        with patch.dict(sys.modules, {"psycopg2": fake}), contextlib.redirect_stdout(io.StringIO()):
            return module.run_evaluation(str(self.workspace), str(POOL / self.task / "groundtruth_workspace"),
                                         "2026-03-07 10:00:00", None)

    def test_model_workbook_passes(self):
        success, message = self.evaluate(RECON_SHEETS)
        self.assertTrue(success, message)

    def test_placeholder_numbers_fail(self):
        sheets = dict(RECON_SHEETS, Cross_Reference=[RECON_SHEETS["Cross_Reference"][0],
                                                     ["Total_Revenue", 1622000, 115500, 1506500],
                                                     ["Total_Orders", 19500, 150, 19350],
                                                     ["Avg_Order_Value", 83.18, 770, -686.82]])
        success, message = self.evaluate(sheets)
        self.assertFalse(success)
        self.assertIn("Cross_Reference", message)

    def test_reference_is_the_seed(self):
        tables = seed('sf_data."SALES_DW__PUBLIC__CUSTOMERS"', 'sf_data."SALES_DW__PUBLIC__ORDERS"', "wc.orders")
        region = {c["CUSTOMER_ID"]: c["REGION"] for c in tables['sf_data."SALES_DW__PUBLIC__CUSTOMERS"']}
        dw = defaultdict(lambda: [0, Decimal(0)])
        for order in tables['sf_data."SALES_DW__PUBLIC__ORDERS"']:
            dw[region[order["CUSTOMER_ID"]]][0] += 1
            dw[region[order["CUSTOMER_ID"]]][1] += Decimal(order["TOTAL_AMOUNT"])
        store = defaultdict(lambda: [0, Decimal(0)])
        for order in tables["wc.orders"]:
            store[order["status"]][0] += 1
            store[order["status"]][1] += Decimal(order["total"])
        book = openpyxl.load_workbook(POOL / self.task / "groundtruth_workspace/Order_Reconciliation_Report.xlsx")
        self.assertEqual([tuple(r) for r in book["DW_Summary"].iter_rows(min_row=2, values_only=True)],
                         [(k, n, float(s), float(round(s / n, 2))) for k, (n, s) in sorted(dw.items())])
        self.assertEqual([tuple(r) for r in book["Store_Summary"].iter_rows(min_row=2, values_only=True)],
                         [(k, n, float(s)) for k, (n, s) in sorted(store.items())])


# --- sf-sales-customer-loyalty -----------------------------------------------

LOYALTY_ROWS = [  # the model's rows: per-customer mean LTV
    ("Государственный", "Ближний Восток", 94, 1498.65, 902), ("Государственный", "Северная Америка", 95, 1470.05, 975),
    ("Государственный", "Латинская Америка", 85, 1462.4, 836),
    ("Государственный", "Азиатско-Тихоокеанский регион", 103, 1381.88, 1023), ("Государственный", "Европа", 97, 1350.96, 943),
    ("Корпоративный", "Азиатско-Тихоокеанский регион", 107, 1587.31, 1098), ("Корпоративный", "Европа", 104, 1570.11, 1018),
    ("Корпоративный", "Латинская Америка", 93, 1515.69, 932), ("Корпоративный", "Ближний Восток", 92, 1400.96, 913),
    ("Корпоративный", "Северная Америка", 117, 1271.73, 1097),
    ("Малый и средний бизнес", "Ближний Восток", 101, 1565.65, 976), ("Малый и средний бизнес", "Европа", 99, 1522.52, 1007),
    ("Малый и средний бизнес", "Азиатско-Тихоокеанский регион", 101, 1434.06, 1009),
    ("Малый и средний бизнес", "Северная Америка", 88, 1261.67, 927),
    ("Малый и средний бизнес", "Латинская Америка", 92, 1161.79, 921),
    ("Частные клиенты", "Латинская Америка", 98, 1585.79, 1008), ("Частные клиенты", "Европа", 110, 1565.44, 1132),
    ("Частные клиенты", "Северная Америка", 113, 1534.77, 1134),
    ("Частные клиенты", "Азиатско-Тихоокеанский регион", 105, 1486.14, 1068),
    ("Частные клиенты", "Ближний Восток", 106, 1437.42, 1081),
]


class LoyaltyTests(Workspace):
    task = "sf-sales-customer-loyalty"

    def check(self, rows, highest, overall):
        module, _ = load(self.task)
        path = self.workspace / "Customer_Loyalty_Report.xlsx"
        workbook(path, {"Customer Loyalty": [["Segment_Region", "Customers", "Avg_LTV", "Total_Orders"]]
                        + [[f"{s} - {r}", n, ltv, o] for s, r, n, ltv, o in rows],
                        "Summary": [["Total_Combinations", len(rows)], ["Highest_LTV_Group", highest],
                                    ["Overall_Avg_LTV", overall]]})
        agent = openpyxl.load_workbook(path)
        reference = openpyxl.load_workbook(POOL / self.task / "groundtruth_workspace/Customer_Loyalty_Report.xlsx")
        return run(module.check_loyalty_sheet, agent, reference) + run(module.check_summary_sheet, agent, reference)

    def test_model_report_passes(self):
        report = self.check(LOYALTY_ROWS, "Корпоративный - Азиатско-Тихоокеанский регион", 1455.52)
        self.assertNotIn("[FAIL", report)

    def test_order_weighted_ltv_fails(self):
        fanned = [(s, r, n, 1820.62 if (s, r) == ("Частные клиенты", "Латинская Америка") else ltv, o)
                  for s, r, n, ltv, o in LOYALTY_ROWS]
        report = self.check(fanned, "Частные клиенты - Латинская Америка", 1602.48)
        self.assertTrue(failed(report, "Avg_LTV"))
        self.assertTrue(failed(report, "Highest_LTV_Group"))
        self.assertTrue(failed(report, "Overall_Avg_LTV"))

    def test_reference_is_the_seed(self):
        tables = seed('sf_data."SALES_DW__PUBLIC__CUSTOMERS"', 'sf_data."SALES_DW__PUBLIC__ORDERS"')
        orders = Counter(o["CUSTOMER_ID"] for o in tables['sf_data."SALES_DW__PUBLIC__ORDERS"'])
        groups = defaultdict(list)
        for customer in tables['sf_data."SALES_DW__PUBLIC__CUSTOMERS"']:
            groups[(customer["SEGMENT"], customer["REGION"])].append(customer)
        expected = {f"{s} - {r}": (len(cs), float((sum(Decimal(c["LIFETIME_VALUE"]) for c in cs) / len(cs))
                                                 .quantize(Decimal("0.01"), ROUND_HALF_UP)),
                                   sum(orders[c["CUSTOMER_ID"]] for c in cs)) for (s, r), cs in groups.items()}
        book = openpyxl.load_workbook(POOL / self.task / "groundtruth_workspace/Customer_Loyalty_Report.xlsx")
        got = {r[0]: tuple(r[1:]) for r in book["Customer Loyalty"].iter_rows(min_row=2, values_only=True)}
        self.assertEqual(got, expected)


if __name__ == "__main__":
    unittest.main()
