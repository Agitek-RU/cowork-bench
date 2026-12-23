"""Grading defects found in the DeepSeek Flash run (fix set B).

Each test feeds the repaired checker what the model really wrote in its trial
(rows, text, slides) and asserts it passes, then a wrong variant that must still
fail. Only PostgreSQL is replaced, by a cursor that answers the checker's query.
"""
import contextlib
import importlib.util
import io
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import openpyxl
from docx import Document
from pptx import Presentation
from pptx.util import Inches

ROOT = Path(__file__).resolve().parents[1]
POOL = ROOT / "tasks/finalpool"


def no_database(**kwargs):
    raise RuntimeError("no database in this test")


def connection_to(cursor):
    return types.SimpleNamespace(cursor=lambda: cursor, close=lambda: None, commit=lambda: None)


def load(task, filename="evaluation/main.py", connect=no_database):
    path = POOL / task / filename
    spec = importlib.util.spec_from_file_location(f"defects_b_{task.replace('-', '_')}", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"psycopg2": types.SimpleNamespace(connect=connect)}):
        spec.loader.exec_module(module)
    return module


def quiet(function, *args):
    with contextlib.redirect_stdout(io.StringIO()):
        return function(*args)


class RowsCursor:
    """Answers every query with the same rows."""
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=None):
        self.sql = sql

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def close(self):
        pass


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


# ---------------------------------------------------------------- portfolio
PORTFOLIO_TABLE = [
    ["Тикер", "Сектор", "Количество", "Текущая цена, руб.", "Текущая стоимость, руб."],
    ["SBER.ME", "Financial Services", "12000", "120,82", "1 449 805,20"],
    ["GAZP.ME", "Energy", "8000", "208,63", "1 669 044,80"],
    ["LKOH.ME", "Energy", "400", "3 727,10", "1 490 838,60"],
    ["TCSG.ME", "Financial Services", "600", "1 824,57", "1 094 743,38"],
    ["MGNT.ME", "Consumer Defensive", "300", "4 182,19", "1 254 657,69"],
    ["MTSS.ME", "Communication Services", "5000", "255,06", "1 275 311,50"],
]
PORTFOLIO_PRICES = {"SBER.ME": 120.8171, "GAZP.ME": 208.6306, "LKOH.ME": 3727.0965,
                    "TCSG.ME": 1824.5723, "MGNT.ME": 4182.1923, "MTSS.ME": 255.0623}


class PortfolioTests(Workspace):
    def run_word(self, table, total_text):
        module = load("portfolio-diversification-analysis-engine")
        doc = Document()
        doc.add_heading("Отчёт о диверсификации портфеля", 1)
        doc.add_heading("Состав портфеля", 2)
        t = doc.add_table(rows=len(table), cols=5)
        for r, row in enumerate(table):
            for c, value in enumerate(row):
                t.cell(r, c).text = value
        doc.add_heading("Анализ диверсификации", 2)
        doc.add_paragraph(f"Общая стоимость портфеля (Total_Portfolio_Value) по последним ценам "
                          f"закрытия составляет {total_text} руб.")
        doc.add_heading("Рекомендации", 2)
        doc.save(self.ws / "Portfolio_Diversification_Report.docx")
        qty = module.load_holdings()
        total = sum(PORTFOLIO_PRICES[s] * qty[s] for s in PORTFOLIO_PRICES)
        quiet(module.check_word, str(self.ws), PORTFOLIO_PRICES, qty, total)
        return module.CRITICAL_FAILS

    def test_space_grouped_comma_decimal_values_pass(self):
        self.assertEqual(self.run_word(PORTFOLIO_TABLE, "8 234 401,17"), [])

    def test_wrong_values_still_fail(self):
        wrong = [row[:4] + ["1 000,00"] for row in PORTFOLIO_TABLE]
        fails = self.run_word(wrong, "7 000 000,00")
        self.assertEqual(len(fails), 2)

    def test_number_forms(self):
        parse = load("portfolio-diversification-analysis-engine").parse_numbers
        self.assertEqual(parse("1 449 805,20"), [1449805.2])
        self.assertEqual(parse("1,449,805.20"), [1449805.2])
        self.assertEqual(parse("8 234 401,17"), [8234401.17])
        self.assertEqual(parse("12000 120.8171"), [12000.0, 120.8171])


# ---------------------------------------------------------------- ppt-insales
class InsalesSalesReviewTests(Workspace):
    SUMMARY = {"Total_Orders": 150, "Total_Revenue": 61712.04}

    def deck(self, revenue_text):
        prs = Presentation()
        prs.slides.add_slide(prs.slide_layouts[0]).shapes.title.text = "Monthly Sales Review"
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = "Обзор продаж"
        slide.placeholders[1].text_frame.text = "\n".join([
            "Общее количество заказов: 150",
            "Выполненные заказы (completed): 72 (48% от всех заказов)",
            f"Суммарная выручка по всем заказам: {revenue_text} USD",
            "Средний чек: 411,41 USD",
        ])
        for _ in range(3):
            prs.slides.add_slide(prs.slide_layouts[1]).shapes.title.text = "MOEX SBER.ME рекомендации"
        prs.save(self.ws / "Sales_Review_Presentation.pptx")

    def email_fails(self, module, revenue_text):
        body = ("Коллеги, добрый день!\n\n- Всего заказов: 150\n- Выполненных заказов (completed): 72\n"
                f"- Суммарная выручка по всем заказам: {revenue_text} USD\n- Средний чек: 411,41 USD")
        rows = [(1, "Monthly Sales Review", ["sales@company.com"], body, "me@company.com")]
        module.psycopg2 = types.SimpleNamespace(connect=lambda **kw: connection_to(RowsCursor(rows)))
        quiet(module.check_email, self.SUMMARY)
        return module.CRITICAL_FAILS

    def test_model_revenue_in_russian_format_passes(self):
        module = load("ppt-insales-sales-review")
        self.deck("61 712,04")
        quiet(module.check_pptx, str(self.ws), self.SUMMARY)
        self.assertEqual(self.email_fails(module, "61 712,04"), [])

    def test_wrong_revenue_still_fails(self):
        module = load("ppt-insales-sales-review")
        self.deck("6 171,20")
        quiet(module.check_pptx, str(self.ws), self.SUMMARY)
        self.assertIn("PPTX contains total revenue", module.CRITICAL_FAILS)
        self.assertIn("Email body mentions revenue", self.email_fails(module, "617 120,40"))


# ---------------------------------------------------------------- pw-teamly survey
class SurveyMetricsTests(Workspace):
    def fails(self, avg_gap):
        self.book("Survey_Report.xlsx", {
            "Data_Analysis": [["Item", "Internal_Value", "External_Benchmark", "Gap"],
                              ["Ежедневный стендап", 15, 15, 0], ["Личная встреча 1-на-1", 28, 30, -2],
                              ["Обучение", 95, 120, -25], ["Общее собрание", 68, 60, 8],
                              ["Стратегическая встреча", 78, 90, -12]],
            "Metrics": [["Metric", "Value"], ["Total_Items", 5], ["Avg_Gap", avg_gap],
                        ["Avg_Abs_Gap", 9.4], ["Avg_Gap_Pct", -5.5], ["Min_Gap", -25.0], ["Max_Gap", 8.0]],
            "Recommendations": [["Priority", "Action"], [1, "Пересмотреть «Обучение»"]],
        })
        module = load("pw-teamly-forms-survey-excel-word")
        quiet(module.run_evaluation, str(self.ws), ".", "", None)
        return module.CRITICAL_FAILED

    def test_avg_gap_is_not_overwritten_by_avg_gap_pct(self):
        self.assertNotIn("Metrics: Total_Items и Avg_Gap корректны", self.fails(-6.2))

    def test_wrong_avg_gap_still_fails(self):
        self.assertIn("Metrics: Total_Items и Avg_Gap корректны", self.fails(-5.5))


# ---------------------------------------------------------------- rzd roadshow
class RoadshowTravelSlideTests(Workspace):
    def deck(self, trains=("752А (Сапсан)", "818А (Ласточка)")):
        prs = Presentation()
        blank = prs.slide_layouts[6]

        def text(slide, value):
            slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(9), Inches(1)).text_frame.text = value

        def table(slide, rows):
            shape = slide.shapes.add_table(len(rows), len(rows[0]), Inches(0.5), Inches(2), Inches(9), Inches(2))
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    shape.table.cell(r, c).text = value

        s = prs.slides.add_slide(blank)
        text(s, "Investor Roadshow 2026")
        text(s, "Маршрут: Москва → Санкт-Петербург (2026-03-10)  |  Москва → Великий Новгород (2026-03-12)")
        s = prs.slides.add_slide(blank)
        text(s, "Travel Overview")
        table(s, [["Город", "Дата", "Поезд", "Отправление", "Прибытие", "Класс"],
                  ["Санкт-Петербург", "2026-03-10", trains[0], "06:50", "10:50", "Бизнес"],
                  ["Великий Новгород", "2026-03-12", trains[1], "13:50", "20:30", "Бизнес"]])
        s = prs.slides.add_slide(blank)
        text(s, "Financial Highlights — ПАО Сбербанк (SBER.ME)")
        table(s, [["Показатель", "2024", "2025"], ["Revenue, ₽ млрд", "3 578.25", "3 889.40"],
                  ["Net Income, ₽ млрд", "954.34", "1 084.48"], ["EPS, ₽", "44.35", "50.40"]])
        s = prs.slides.add_slide(blank)
        text(s, "Stock Performance: SBER.ME vs GAZP.ME")
        s = prs.slides.add_slide(blank)
        text(s, "Analyst Consensus — SBER.ME: 20 Buy / 5 Hold / 1 Sell | Консенсус: Buy")
        prs.save(self.ws / "Investor_Roadshow.pptx")

    def fails(self):
        module = load("rzd-sber-gazp-investor-roadshow-spb-nvg-excel-ppt-email")
        quiet(module.check_pptx, str(self.ws))
        return module.CRITICAL_FAILS

    def test_title_slide_naming_the_route_is_not_the_travel_slide(self):
        self.deck()
        self.assertEqual(self.fails(), [])

    def test_travel_slide_without_train_numbers_still_fails(self):
        self.deck(trains=("Сапсан", "Ласточка"))
        self.assertIn("PPTX (travel slide): оба номера поездов (752/818) и оба города (СПб + В.Новгород)",
                      self.fails())


# ---------------------------------------------------------------- tax compliance
class TaxComplianceWordTests(Workspace):
    def report(self, codes=("FL", "NY")):
        doc = Document()
        doc.add_heading("Quarterly Tax Compliance Report", 1)
        doc.add_paragraph("Review Date: 2026-03-07")
        doc.add_heading("Overall Compliance Status", 2)
        doc.add_paragraph("A total of 5 state-level tax rates were reviewed against the official rates. "
                          "Of these, 3 rates were compliant and 2 rates were non-compliant.")
        doc.add_heading("Discrepancies", 2)
        t = doc.add_table(rows=3, cols=4)
        for r, row in enumerate([["State", "Store Rate (%)", "Official Rate (%)", "Difference (pp)"],
                                 [codes[0], "6.0000", "6.5000", "0.5000"],
                                 [codes[1], "8.0000", "8.8750", "0.8750"]]):
            for c, value in enumerate(row):
                t.cell(r, c).text = value
        doc.add_heading("Recommendations", 2)
        doc.add_paragraph(f"{codes[0]}: Immediately update the store tax rate from 6.0000% to 6.5000%.")
        doc.add_paragraph(f"{codes[1]}: Immediately update the store tax rate from 8.0000% to 8.8750%.")
        doc.save(self.ws / "Tax_Compliance_Report.docx")

    def test_state_codes_in_table_and_with_colon_pass(self):
        self.report()
        module = load("insales-tax-compliance-review")
        self.assertTrue(quiet(module.check_word, str(self.ws)))
        text = module._doc_text(Document(self.ws / "Tax_Compliance_Report.docx"))
        self.assertTrue(module._names_state(text, ("florida", "флорида"), "fl"))
        self.assertTrue(module._names_state(text, ("new york", "нью-йорк"), "ny"))

    def test_report_without_the_states_still_fails(self):
        self.report(codes=("CA", "TX"))
        module = load("insales-tax-compliance-review")
        self.assertFalse(quiet(module.check_word, str(self.ws)))
        self.assertFalse(module._names_state("flights and floor", ("florida",), "fl"))


# ---------------------------------------------------------------- commodity pricing
class CommoditySummaryRowTests(Workspace):
    TASK = "insales-yf-commodity-pricing-impact"

    def workbook(self, summary_rows):
        shutil.copy(POOL / self.TASK / "groundtruth_workspace/Commodity_Report.docx", self.ws)
        wb = openpyxl.load_workbook(POOL / self.TASK / "groundtruth_workspace/Commodity_Impact.xlsx")
        ws = wb["Correlation Summary"]
        ws.delete_rows(1, ws.max_row)
        for row in summary_rows:
            ws.append(row)
        wb.save(self.ws / "Commodity_Impact.xlsx")

    def run_checks(self):
        module = load(self.TASK)
        return quiet(module.run_critical_checks, str(self.ws)), quiet(module.check_excel, str(self.ws))

    def model_row(self, price):
        return [["Current_Gold_Price", "Moving_Avg_30d", "Overall_Trend", "Categories_Analyzed",
                 "Most_Sensitive_Categories"],
                [price, 4980.5915, "Up", 7, "Часы (30%), Бытовая техника (18%)"]]

    def test_one_summary_row_passes(self):
        self.workbook(self.model_row(5093.3))
        self.assertEqual(self.run_checks(), ([], []))

    def test_metric_value_layout_still_passes(self):
        wb = openpyxl.load_workbook(POOL / self.TASK / "groundtruth_workspace/Commodity_Impact.xlsx")
        self.workbook([list(r) for r in wb["Correlation Summary"].values])
        self.assertEqual(self.run_checks(), ([], []))

    def test_wrong_gold_price_in_summary_row_fails(self):
        self.workbook(self.model_row(4000.0))
        critical, errors = self.run_checks()
        self.assertIn("CRITICAL: Correlation Summary current gold price not ~5093.30", critical)


# ---------------------------------------------------------------- inventory forecast
INVENTORY_ROWS = [
    ["(Renewed) Havells FHVVEDXOWH08 200mm Exhaust Fan (White)", 2, 181, 2.01, 1.0, "Yes"],
    ["(Renewed) JBL Flip 4 Portable Wireless Speaker with Powerful Bass & Mic (Squad)", 8, 198, 2.2, 3.6, "Yes"],
    ["30kg digital scale for shop and kitchen green display 72hrs battery backup weight machine", 0, 39, 0.43, 0.0, "Yes"],
    ["AmazonBasics Expanding File Folder, Letter Size (Fits A4 Paper) - Black - with 13 pockets", 34, 61, 0.68, 50.2, "No"],
    ["Boult Audio Powerbuds True Wireless in Ear Earbuds with 120H Playtime, in-Built Powerbank, Type-C Fast Charging, Made in I...", 35, 27, 0.3, 116.7, "No"],
    ["Citizen Eco-Drive Analog Mother of Pearl Dial Women's Watch-EW2543-85D", 24, 20, 0.22, 108.0, "No"],
    ["Craftwings Handheld Press Fan Mini Kids Fan Toy Plaything Hand Press Fan Cartoon Fan Toy (1)", 41, 84, 0.93, 43.9, "No"],
    ["Kingland Analogue Heart Dial Magnetic Metal Strap Girl's and Women's Watch(Watch-06)", 60, 13, 0.14, 415.4, "No"],
    ["Levelplus Jack Neckband Bluetooth Headset (Grey in The Ear)", 55, 40, 0.44, 123.8, "No"],
]


class InventoryDaysRemainingTests(Workspace):
    NAME = "CRITICAL: Stock_Status formulas (Daily_Rate/Days_Remaining/Needs_Restock)"

    def fails(self, rows):
        self.book("Inventory_Forecast_Report.xlsx", {"Stock_Status": [
            ["Product", "Current_Stock", "Total_Sales", "Daily_Rate", "Days_Remaining", "Needs_Restock"]] + rows})
        module = load("inventory-supply-chain-optimization")
        quiet(module.run_evaluation, str(self.ws), ".", "", None)
        return module.CRITICAL_FAILED

    def test_full_precision_daily_rate_passes(self):
        self.assertNotIn(self.NAME, self.fails(INVENTORY_ROWS))

    def test_wrong_days_remaining_still_fails(self):
        rows = [list(r) for r in INVENTORY_ROWS]
        rows[3][4] = 60.0
        self.assertIn(self.NAME, self.fails(rows))


# ---------------------------------------------------------------- event menu
class EventMenuBudgetTests(Workspace):
    def fails(self, cost_per_person):
        total = round(cost_per_person * 50, 2)
        budget = 2500
        self.book("Event_Menu.xlsx", {
            "Menu Plan": [["Course", "Recipe_Name", "Serves", "Cost_Per_Person", "Dietary_Tags"],
                          ["appetizer", "Селёдка с луком", 50, 68.02, "Gluten-Free, Nut-Free"],
                          ["appetizer", "Грибы маринованные", 50, 75.4, "Vegetarian, Gluten-Free, Nut-Free"],
                          ["main", "Жаркое в горшочках", 50, 92.32, "Gluten-Free, Nut-Free"],
                          ["main", "Голубцы (вегетарианская версия)", 50, 73.03, "Vegetarian, Gluten-Free, Nut-Free"],
                          ["dessert", "Медовик", 50, 56.54, "Vegetarian, Nut-Free"],
                          ["dessert", "Кисель ягодный", 50, 28.25, "Vegetarian, Gluten-Free, Nut-Free"]],
            "Ingredient List": [["Ingredient", "Quantity_For_50", "Unit", "Estimated_Cost"]]
                               + [[f"Ингредиент {i}", 1, "kg", 100] for i in range(6)],
            "Cost Summary": [["Item", "Amount"], ["Total_Food_Cost", total], ["Cost_Per_Person", cost_per_person],
                             ["Budget_Per_Person", budget], ["Budget_Variance", round(budget - cost_per_person, 2)],
                             ["Service_Fee_Estimate", round(total * 0.15, 2)]],
            "Dietary Accommodations": [["Restriction", "Guest_Count", "Menu_Options", "Notes"],
                                       ["Vegetarian", 10, "", ""], ["Gluten-Free", 5, "", ""],
                                       ["Nut allergy", 3, "", ""]],
        })
        module = load("kulinar-event-menu-planner")
        quiet(module.check_excel, str(self.ws))
        return [n for n in module.FAILED_NAMES if n in module.CRITICAL_CHECKS]

    def test_budget_is_in_roubles(self):
        details = (POOL / "kulinar-event-menu-planner/files/mock_pages/api/event_details.json").read_text()
        self.assertIn('"currency": "RUB"', details)
        self.assertIn('"budget_per_person": 2500', details)

    def test_model_menu_cost_fits_the_rouble_budget(self):
        # The model's real costs (19 677,69 ₽, 393,55 ₽ a head), with the budget the fixture now gives.
        self.assertEqual(self.fails(393.55), [])

    def test_menu_over_budget_still_fails(self):
        self.assertIn("Cost_Per_Person <= 2500", self.fails(3100.0))


# ---------------------------------------------------------------- health study
class HealthRatingDensityTests(Workspace):
    DISHES = [["Борщ", "суп", 363, 30.0, 15.3, 25.0, "Low", 110], ["Винегрет", "салат", 183, 3.2, 10.3, 20.9, "Low", 75],
              ["Гречневая каша", "гарнир", 351, 10.0, 12.9, 53.7, "Medium", 148],
              ["Блины тонкие", "выпечка", 481, 14.7, 20.5, 60.6, "Medium", 194],
              ["Бефстроганов", "горячее", 661, 42.5, 47.9, 10.4, "High", 222]]
    NAME = "Health_Rating ∈ {Low,Medium,High} and correlates with calorie density"

    def fails(self, dishes):
        papers = [["Традиционная русская кухня и сердечно-сосудистое здоровье", "Мария Гаврилова", 2020, 800, "…"],
                  ["Структура рациона питания и риск хронических заболеваний", "Светлана Иванова", 2020, 500, "…"],
                  ["Калорийная плотность блюд и контроль массы тела", "Алексей Жданов", 2021, 420, "…"],
                  ["Растительные рационы питания: обзор доказательной базы", "Яков Чернов", 2021, 350, "…"]]
        self.book("Health_Diet_Analysis.xlsx", {
            "Recipe Nutrition": [["Dish_Name", "Category", "Estimated_Calories", "Protein_g", "Fat_g", "Carbs_g",
                                  "Health_Rating"]] + [d[:7] for d in dishes],
            "Research Summary": [["Paper_Title", "Authors", "Year", "Citation_Count", "Key_Finding"]] + papers,
            "Combined Analysis": [["Dish_Name", "Health_Rating", "Supporting_Research"]] + [
                [d[0], d[6], f"Калорийная плотность ({d[7]} ккал/100 г). Согласуется с выводами о рационе питания."]
                for d in dishes],
        })
        module = load("kulinar-scholarly-health-study")
        quiet(module.check_excel, str(self.ws))
        return module.CRITICAL_FAILS

    def test_rating_by_stated_kcal_per_100g_passes(self):
        self.assertNotIn(self.NAME, self.fails(self.DISHES))

    def test_rating_against_the_stated_density_still_fails(self):
        dishes = [list(d) for d in self.DISHES]
        dishes[1][6], dishes[4][6] = "High", "Low"   # Винегрет 75 ккал/100 г rated High
        self.assertIn(self.NAME, self.fails(dishes))


# ---------------------------------------------------------------- weekly menu
class WeeklyMenuFridayBlockTests(Workspace):
    def menu(self, notes_as_heading=True):
        doc = Document()
        doc.add_heading("Меню обедов на неделю", 1)
        doc.add_heading("Пятница", 2)
        for line in ["Блюдо: Уха", "Категория: суп", "Уровень сложности: 2", "Ингредиенты:"]:
            doc.add_paragraph(line)
        for line in ["Рыба свежая (судак/окунь/сёмга) 1000 г", "Картофель 4 шт", "Лук репчатый 1 шт",
                     "Морковь 1 шт", "Лавровый лист 2 шт", "Перец чёрный горошком (5 шт)",
                     "Зелень укропа (пучок)", "Соль (по вкусу)"]:
            doc.add_paragraph(line, style="List Bullet")
        title = "Пищевые предпочтения, учтённые при выборе"
        doc.add_heading(title, 2) if notes_as_heading else doc.add_paragraph(title)
        doc.add_paragraph("Никаких блюд со сложностью выше 3: все выбранные блюда имеют уровень сложности 1–3 "
                          "(рецепты со сложностью 4, например плов узбекский, отфильтрованы).", style="List Bullet")
        doc.save(self.ws / "Weekly_Menu.docx")
        module = load("kulinar-terminal-menu-generator")
        lines = module.document_lines(Document(self.ws / "Weekly_Menu.docx"))
        friday = module.day_blocks(lines)["friday"]
        return module.reported_recipe_matches(friday, module.KULINAR_BY_NAME["уха"])

    def test_notes_heading_ends_friday(self):
        self.assertTrue(self.menu())

    def test_notes_inside_friday_still_contradict_its_difficulty(self):
        self.assertFalse(self.menu(notes_as_heading=False))


# ---------------------------------------------------------------- peer comparison
class PeerGrowthFixtureTests(unittest.TestCase):
    def test_statement_growth_ranks_match_the_reference(self):
        updates, inserts = {}, []

        class Cursor(RowsCursor):
            def execute(self, sql, params=None):
                if "jsonb_set" in sql:
                    updates[params[1]] = params[0]
                inserts.append(sql)

        module = load("moex-peer-comparison-excel-ppt-email", "preprocess/main.py",
                      connect=lambda **kw: connection_to(Cursor([(1,)])))
        with patch.object(sys, "argv", ["main.py"]), contextlib.redirect_stdout(io.StringIO()):
            module.psycopg2 = types.SimpleNamespace(connect=lambda **kw: connection_to(Cursor([(1,)])))
            module.main()
        revenue_2025 = {"SBER.ME": 3889400119296, "GAZP.ME": 9770671013888, "LKOH.ME": 7889689772032,
                        "TCSG.ME": 613723996160, "MGNT.ME": 3509225521152, "MTSS.ME": 807186006016}
        growth = {s: (revenue_2025[s] - updates[s]) / updates[s] for s in revenue_2025}
        order = sorted(growth, key=growth.get)
        ranks = {s: round(1 + 4 * i / 5, 2) for i, s in enumerate(order)}
        reference = openpyxl.load_workbook(
            POOL / "moex-peer-comparison-excel-ppt-email/groundtruth_workspace/Peer_Comparison.xlsx")["Scoring"]
        expected = {r[0]: r[2] for r in reference.iter_rows(min_row=2, values_only=True)}
        self.assertEqual(ranks, expected)
        self.assertEqual(len(set(round(g, 4) for g in growth.values())), 6)


# ---------------------------------------------------------------- learning analytics
class LearningAnalyticsThresholdTests(unittest.TestCase):
    def expected(self, avg):
        class Cursor(RowsCursor):
            def execute(self, sql, params=None):
                if "FROM canvas.courses" in sql:
                    self.rows = [(10, "Проектирование на основе данных (Осень 2014)")]
                elif "FILTER" in sql:
                    self.rows = [(8001, 8013)]
                elif "current_score" in sql:
                    self.rows = [(avg,)]
                else:
                    self.rows = [(11.99,)]

        module = load("canvas-learning-analytics")
        module.psycopg2 = types.SimpleNamespace(connect=lambda **kw: connection_to(Cursor([])))
        return module.get_expected_kpis()["проектирование на основе данных (осень 2014)"]

    def test_average_of_69_99_is_below_70(self):
        exp = self.expected(69.9900770847932726)
        self.assertEqual(exp["avg_grade"], 70.0)
        self.assertFalse(exp["grade_ok"])
        self.assertFalse(exp["meets"])

    def test_average_of_70_meets(self):
        self.assertTrue(self.expected(70.0)["meets"])


# ---------------------------------------------------------------- module tracker
class ModuleTrackerCountTests(unittest.TestCase):
    LIVE = {"Введение": 15, "Неделя 1": 2, "Неделя 3": 1, "Неделя 5": 1, "Неделя 8": 1}
    NAME = "Item_Count values match live Canvas module item counts"

    def fails(self, intro_count):
        body = ("# CCC Fall 2014 - Module Tracker\n\n| Module_Name | Item_Count | Type_Summary | Status |\n"
                "|---|---|---|---|\n"
                f"| Introduction | {intro_count} | 9 Files, 3 Pages, 2 Quizzes, 1 Discussion | Not Started |\n"
                "| Week 1 | 2 | 2 Files | Not Started |\n| Week 3 | 1 | 1 File | Not Started |\n"
                "| Week 5 | 1 | 1 File | Not Started |\n| Week 8 | 1 | 1 File | Not Started |")
        module = load("canvas-module-completion-teamly-gcal")
        cursor = RowsCursor([(1, "CCC Fall 2014 - Module Tracker", body)])
        module.psycopg2 = types.SimpleNamespace(connect=lambda **kw: connection_to(cursor))
        quiet(module.check_teamly, self.LIVE)
        return module.FAILED_NAMES

    def test_english_names_match_russian_live_modules(self):
        self.assertNotIn(self.NAME, self.fails(15))

    def test_wrong_count_still_fails(self):
        self.assertIn(self.NAME, self.fails(14))


if __name__ == "__main__":
    unittest.main()
