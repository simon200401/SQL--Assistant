import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.generator import SQLAgentService
from app.metric_formulas import MetricFormulaStore
from app.models import Constraints, GenerateSQLRequest, SchemaSpec

DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "experiment.db"
SCHEMA_JSON = DATA_DIR / "experiment_schema.json"


def ensure_db() -> None:
    if DB_PATH.exists():
        return
    from scripts.build_experiment_db import main as build_db

    build_db()


def run_query(conn: sqlite3.Connection, sql: str):
    cur = conn.cursor()
    cur.execute(sql)
    cols = [x[0] for x in cur.description] if cur.description else []
    rows = cur.fetchall()
    return cols, rows


def main() -> None:
    ensure_db()

    with SCHEMA_JSON.open("r", encoding="utf-8") as f:
        schema_data = json.load(f)

    if hasattr(SchemaSpec, "model_validate"):
        schema = SchemaSpec.model_validate(schema_data)  # type: ignore[attr-defined]
    else:
        schema = SchemaSpec.parse_obj(schema_data)
    service = SQLAgentService(formula_store=MetricFormulaStore(DATA_DIR / "metric_formulas.json"))

    experiments = [
        "统计最近30天各渠道下单用户数，按用户数降序",
        "查询2026年2月各省份GMV前5",
        "统计本月新增用户",
        "统计最近30天支付订单数，按渠道降序",
        "统计最近30天各渠道客单价，按客单价降序",
    ]

    conn = sqlite3.connect(DB_PATH)

    try:
        for idx, query in enumerate(experiments, start=1):
            request = GenerateSQLRequest(
                request_id=f"exp_{idx}",
                user_query=query,
                dialect="sqlite",
                schema=schema,
                constraints=Constraints(
                    safe_mode=True,
                    read_only=True,
                    max_rows=100,
                    default_timezone="Asia/Shanghai",
                    allow_cte=True,
                    need_alternatives=True,
                ),
            )

            response = service.generate(request)

            print(f"\n=== Experiment {idx} ===")
            print(f"Query: {query}")
            print("Main SQL:")
            print(response.sql.main_sql)
            print(f"Security: {response.security_review.decision} (score={response.security_review.risk_score})")
            if response.metric_formula:
                print(
                    "Formula:"
                    f" {response.metric_formula.metric_name}"
                    f" = {response.metric_formula.numerator} / {response.metric_formula.denominator}"
                )

            cols, rows = run_query(conn, response.sql.main_sql)
            print("Result:")
            print(cols)
            for row in rows[:10]:
                print(row)
            if len(rows) > 10:
                print(f"... ({len(rows)} rows)")

            if response.sql.alternative_sql:
                print("Alternative SQL:")
                for alt in response.sql.alternative_sql:
                    print(alt)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
