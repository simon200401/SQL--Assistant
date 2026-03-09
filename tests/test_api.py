from fastapi.testclient import TestClient

from app.main import app
from app.models import AnalysisLLMInfo

client = TestClient(app)


def test_health():
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"


def test_web_console():
    res = client.get("/")
    assert res.status_code == 200
    assert "SQL Assistant Console" in res.text


def test_generate_sql_success():
    payload = {
        "request_id": "t1",
        "user_query": "统计最近30天各渠道下单用户数，按用户数降序",
        "dialect": "postgresql",
        "schema": {
            "tables": [
                {
                    "name": "orders",
                    "columns": [
                        {"name": "order_id", "type": "bigint"},
                        {"name": "user_id", "type": "bigint"},
                        {"name": "channel", "type": "varchar"},
                        {"name": "created_at", "type": "timestamp"}
                    ]
                }
            ],
            "relations": []
        }
    }

    res = client.post("/v1/sql/generate", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert "COUNT(DISTINCT" in data["sql"]["main_sql"]
    assert "GROUP BY" in data["sql"]["main_sql"]
    assert "security_review" in data
    assert "risk_score" in data["security_review"]
    assert data["metric_formula"] is not None
    assert data["metric_formula"]["metric_key"] == "order_user_count"


def test_analysis_chat_success():
    payload = {
        "request_id": "a1",
        "user_query": "统计最近30天各渠道下单用户数，按用户数降序",
        "dialect": "postgresql",
        "schema": {
            "tables": [
                {
                    "name": "orders",
                    "columns": [
                        {"name": "order_id", "type": "bigint"},
                        {"name": "user_id", "type": "bigint"},
                        {"name": "channel", "type": "varchar"},
                        {"name": "created_at", "type": "timestamp"}
                    ]
                }
            ],
            "relations": []
        },
        "analysis_goal": "解释SQL和风险"
    }
    res = client.post("/v1/analysis/chat", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert "answer" in data
    assert "explanation" in data
    assert "governance" in data
    assert "meta" in data
    assert len(data["answer"]["analysis_text"]) > 0
    assert "llm" in data["meta"]


def test_analysis_chat_with_llm_fallback(monkeypatch):
    from app import main as main_module

    def fake_analyze(user_query, sql_result, schema_dict, analysis_goal):
        return "analysis ok", AnalysisLLMInfo(provider="openai", model="dummy", enabled=True, warning="")

    def fake_fallback(user_query, schema_dict, dialect, max_rows=1000):
        return (
            {
                "applied": False,
                "reason": "test fallback",
                "intent_summary": "按注册日统计7日留存率",
                "metric_name": "retention_7d_rate",
                "suggested_sql": "SELECT 1;",
                "assumptions": [],
                "needs_confirmation": [],
                "confidence": 0.7,
            },
            "",
        )

    monkeypatch.setattr(main_module.llm_analyzer, "analyze", fake_analyze)
    monkeypatch.setattr(main_module.llm_analyzer, "suggest_sql_fallback", fake_fallback)

    payload = {
        "request_id": "a2",
        "user_query": "统计用户七日留存率",
        "dialect": "postgresql",
        "schema": {
            "tables": [
                {
                    "name": "orders",
                    "columns": [
                        {"name": "order_id", "type": "bigint"},
                        {"name": "user_id", "type": "bigint"},
                        {"name": "created_at", "type": "timestamp"}
                    ]
                }
            ],
            "relations": []
        },
        "analysis_goal": "解释SQL和风险"
    }
    res = client.post("/v1/analysis/chat", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["answer"]["llm_fallback"] is not None
    assert data["answer"]["llm_fallback"]["metric_name"] == "retention_7d_rate"
    assert data["answer"]["llm_fallback"]["applied"] is True
    assert data["answer"]["main_sql"] == "SELECT 1;"
    assert len(data["answer"]["alternative_sql"]) >= 1


def test_paid_order_count_metric():
    payload = {
        "request_id": "t2",
        "user_query": "统计最近30天支付订单数，按渠道降序",
        "dialect": "postgresql",
        "schema": {
            "tables": [
                {
                    "name": "orders",
                    "columns": [
                        {"name": "order_id", "type": "bigint"},
                        {"name": "user_id", "type": "bigint"},
                        {"name": "channel", "type": "varchar"},
                        {"name": "status", "type": "varchar"},
                        {"name": "paid_at", "type": "timestamp"}
                    ]
                }
            ],
            "relations": []
        }
    }
    res = client.post("/v1/sql/generate", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert "paid_order_cnt" in data["sql"]["main_sql"]
    assert "LOWER(t0.status) IN ('paid', 'success', 'completed')" in data["sql"]["main_sql"]


def test_security_review_warn_for_order_count_without_where():
    payload = {
        "request_id": "t3",
        "user_query": "统计订单数",
        "dialect": "postgresql",
        "schema": {
            "tables": [
                {
                    "name": "orders",
                    "columns": [
                        {"name": "order_id", "type": "bigint"},
                        {"name": "created_at", "type": "timestamp"}
                    ]
                }
            ],
            "relations": []
        }
    }
    res = client.post("/v1/sql/generate", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["security_review"]["decision"] == "WARN"
    assert data["security_review"]["risk_score"] <= 90


def test_metric_formula_crud():
    list_res = client.get("/v1/metrics/formulas")
    assert list_res.status_code == 200
    assert len(list_res.json()) >= 1

    payload = {
        "metric_key": "custom_ctr",
        "metric_name": "点击率",
        "description": "点击率指标",
        "numerator": "COUNT(DISTINCT click_id)",
        "denominator": "COUNT(DISTINCT impression_id)",
        "expression": "COUNT(DISTINCT click_id)/COUNT(DISTINCT impression_id)",
        "unit": "%",
        "tags": ["广告", "转化"]
    }
    upsert_res = client.post("/v1/metrics/formulas", json=payload)
    assert upsert_res.status_code == 200
    upsert_data = upsert_res.json()
    assert upsert_data["metric_key"] == "custom_ctr"
    assert upsert_data["denominator"] == "COUNT(DISTINCT impression_id)"

    get_res = client.get("/v1/metrics/formulas/custom_ctr")
    assert get_res.status_code == 200
    assert get_res.json()["metric_name"] == "点击率"

    delete_res = client.delete("/v1/metrics/formulas/custom_ctr")
    assert delete_res.status_code == 200
    assert delete_res.json()["deleted"] is True


def test_security_policy_update_and_reset():
    get_res = client.get("/v1/security/policy")
    assert get_res.status_code == 200
    base_policy = get_res.json()
    assert "rules" in base_policy

    updated_policy = dict(base_policy)
    updated_policy["pass_threshold"] = 95
    updated_policy["warn_threshold"] = 90
    updated_policy["max_join_count"] = 0

    save_res = client.post("/v1/security/policy", json=updated_policy)
    assert save_res.status_code == 200
    assert save_res.json()["max_join_count"] == 0

    payload = {
        "request_id": "t4",
        "user_query": "查询2026年2月各省份GMV前5",
        "dialect": "postgresql",
        "schema": {
            "tables": [
                {
                    "name": "orders",
                    "columns": [
                        {"name": "order_id", "type": "bigint"},
                        {"name": "user_id", "type": "bigint"},
                        {"name": "status", "type": "varchar"},
                        {"name": "pay_amount", "type": "numeric"},
                        {"name": "paid_at", "type": "timestamp"}
                    ]
                },
                {
                    "name": "users",
                    "columns": [
                        {"name": "user_id", "type": "bigint"},
                        {"name": "province", "type": "varchar"}
                    ]
                }
            ],
            "relations": [
                {
                    "left_table": "orders",
                    "left_column": "user_id",
                    "right_table": "users",
                    "right_column": "user_id",
                    "type": "explicit"
                }
            ]
        }
    }
    gen_res = client.post("/v1/sql/generate", json=payload)
    assert gen_res.status_code == 200
    assert gen_res.json()["security_review"]["decision"] in {"WARN", "BLOCK"}

    reset_res = client.post("/v1/security/policy/reset")
    assert reset_res.status_code == 200
    assert reset_res.json()["max_join_count"] == 5
