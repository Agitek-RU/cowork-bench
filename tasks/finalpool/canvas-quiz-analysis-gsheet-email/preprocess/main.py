"""
Скрипт предобработки для задачи canvas-quiz-analysis-gsheet-email.
Идемпотентно очищает данные Google Sheets и почты. Canvas — общая
read-only фикстура (источник данных) с одной правкой: сид хранит баллы попыток
тестов по шкале 0–100, а у части тестов points_possible равен 1–8, отчего
«60 % от максимально возможного балла» теряет смысл. Таким тестам
points_possible ставится 100 — шкала, в которой записаны баллы.
Ответы (таблица/документ/письмо) НЕ пред-засеваются — их создаёт агент.
"""
import os
import argparse
import psycopg2

DB_CONFIG = {
    "host": os.environ.get("PGHOST", "localhost"),
    "port": 5432,
    "dbname": "cowork_gym",
    "user": "eigent",
    "password": "camel",
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent_workspace", required=False)
    parser.add_argument("--launch_time", required=False)
    args = parser.parse_args()

    conn = psycopg2.connect(**DB_CONFIG)
    cur = conn.cursor()

    try:
        cur.execute("""
            UPDATE canvas.quizzes q SET points_possible = 100
            WHERE q.points_possible < 100
              AND EXISTS (SELECT 1 FROM canvas.quiz_submissions s
                          WHERE s.quiz_id = q.id AND s.score > q.points_possible)
        """)
        print(f"[preprocess] points_possible = 100 для тестов со шкалой 0–100: {cur.rowcount}.")

        # Идемпотентно очищаем данные Google Sheets
        cur.execute("DELETE FROM gsheet.cells")
        cur.execute("DELETE FROM gsheet.sheets")
        cur.execute("DELETE FROM gsheet.permissions")
        cur.execute("DELETE FROM gsheet.spreadsheets")
        print("[preprocess] Данные Google Sheets очищены.")

        # Идемпотентно очищаем данные почты
        cur.execute("DELETE FROM email.attachments")
        cur.execute("DELETE FROM email.sent_log")
        cur.execute("DELETE FROM email.messages")
        print("[preprocess] Данные почты очищены.")

        conn.commit()
        print("[preprocess] Готово.")
    except Exception as e:
        conn.rollback()
        print(f"[preprocess] Error: {e}")
        raise
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    main()
