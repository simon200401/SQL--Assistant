import os
import re
from pathlib import Path
from typing import Dict, List

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse

from app.errors import SQLAgentError
from app.generator import SQLAgentService
from app.llm_adapter import LLMAnalyzer
from app.metric_formulas import MetricFormulaStore
from app.security_policy import SecurityPolicyStore
from app.models import (
    AnalysisAnswer,
    AnalysisChatError,
    AnalysisChatRequest,
    AnalysisChatResponse,
    AnalysisChatSuccess,
    AnalysisExplanation,
    AnalysisGovernance,
    AnalysisMeta,
    GenerateSQLError,
    GenerateSQLRequest,
    GenerateSQLResponse,
    MetricFormula,
    SecurityPolicy,
    UpsertMetricFormulaRequest,
)
from app.prompting import build_prompt_bundle


def _load_local_env(env_path: Path) -> None:
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"").strip("'")
        if key:
            # .env should be the source of truth for local runs.
            os.environ[key] = value


ROOT_DIR = Path(__file__).resolve().parent.parent
_load_local_env(ROOT_DIR / ".env")

app = FastAPI(title="SQL Assistant", version="1.0.0")
formula_store = MetricFormulaStore(ROOT_DIR / "data" / "metric_formulas.json")
security_policy_store = SecurityPolicyStore(ROOT_DIR / "data" / "security_policy.json")
service = SQLAgentService(formula_store=formula_store, security_policy_store=security_policy_store)
llm_analyzer = LLMAnalyzer()
STATIC_DIR = Path(__file__).resolve().parent / "static"

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _model_dump(model):
    if hasattr(model, "model_dump"):
        return model.model_dump()  # type: ignore[attr-defined]
    return model.dict()


def _is_safe_fallback_sql(sql: str) -> bool:
    s = (sql or "").strip()
    if not s:
        return False
    lower = s.lower()
    if not (lower.startswith("select") or lower.startswith("with")):
        return False
    if re.search(r"\b(insert|update|delete|drop|truncate|alter|create)\b", lower):
        return False
    if re.search(r";\s*\w", s):
        return False
    return True


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/")
def web_console():
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/v1/sql/generate", response_model=GenerateSQLResponse)
def generate_sql(request: GenerateSQLRequest):
    _ = build_prompt_bundle(request)

    try:
        response = service.generate(request)
        return response
    except SQLAgentError as e:
        error = GenerateSQLError(
            request_id=request.request_id,
            error_code=e.code,
            message=e.message,
            required_fields_hint=e.required_fields_hint,
        )
        return JSONResponse(status_code=400, content=_model_dump(error))
    except Exception:
        error = GenerateSQLError(
            request_id=request.request_id,
            error_code="INTERNAL_ERROR",
            message="内部错误，请检查输入 schema 与 query",
        )
        return JSONResponse(status_code=500, content=_model_dump(error))


@app.post("/v1/analysis/chat", response_model=AnalysisChatResponse)
def analysis_chat(request: AnalysisChatRequest):
    _ = build_prompt_bundle(request)

    try:
        sql_result = service.generate(request)
        runtime_warnings = list(sql_result.warnings)
        analysis_text, llm_info = llm_analyzer.analyze(
            user_query=request.user_query,
            sql_result=sql_result,
            schema_dict=_model_dump(request.schema_data),
            analysis_goal=request.analysis_goal,
        )

        llm_fallback = None
        answer_main_sql = sql_result.sql.main_sql
        answer_alternative_sql = list(sql_result.sql.alternative_sql)
        answer_intent_summary = sql_result.intent_summary
        answer_followups = list(sql_result.followup_questions)
        if any("未识别明确指标" in w for w in sql_result.warnings):
            llm_fallback, fallback_warning = llm_analyzer.suggest_sql_fallback(
                user_query=request.user_query,
                schema_dict=_model_dump(request.schema_data),
                dialect=request.dialect,
                max_rows=request.constraints.max_rows,
            )
            if llm_fallback:
                suggested_sql = str(llm_fallback.get("suggested_sql", "")).strip()
                if _is_safe_fallback_sql(suggested_sql):
                    llm_fallback["applied"] = True
                    llm_fallback["reason"] = "规则未识别指标，已由 LLM 兜底生成 main_sql"
                    answer_main_sql = suggested_sql
                    if sql_result.sql.main_sql not in answer_alternative_sql:
                        answer_alternative_sql = [sql_result.sql.main_sql] + answer_alternative_sql
                    llm_intent = str(llm_fallback.get("intent_summary", "")).strip()
                    if llm_intent:
                        answer_intent_summary = llm_intent
                    needs_confirm = llm_fallback.get("needs_confirmation", [])
                    if isinstance(needs_confirm, list):
                        answer_followups = list(dict.fromkeys(answer_followups + [str(x) for x in needs_confirm if str(x).strip()]))
                    runtime_warnings.append("规则未识别指标，已切换到 LLM 兜底 SQL 作为主答案")
                else:
                    llm_fallback["applied"] = False
                    runtime_warnings.append("LLM 兜底 SQL 未通过只读安全检查，未替换主答案")
            elif fallback_warning:
                runtime_warnings.append(fallback_warning)

        return AnalysisChatSuccess(
            request_id=request.request_id,
            answer=AnalysisAnswer(
                intent_summary=answer_intent_summary,
                main_sql=answer_main_sql,
                alternative_sql=answer_alternative_sql,
                metric_formula=sql_result.metric_formula,
                analysis_text=analysis_text,
                followup_questions=answer_followups,
                llm_fallback=llm_fallback,
            ),
            explanation=AnalysisExplanation(
                mapping_details=sql_result.mapping_details,
                assumptions=sql_result.assumptions,
            ),
            governance=AnalysisGovernance(
                validation_checklist=sql_result.validation_checklist,
                security_review=sql_result.security_review,
                warnings=list(dict.fromkeys(runtime_warnings)),
                confidence=sql_result.confidence,
            ),
            meta=AnalysisMeta(
                llm=llm_info,
                sql_request_id=sql_result.request_id,
                sql_status=sql_result.status,
            ),
        )
    except SQLAgentError as e:
        error = AnalysisChatError(
            request_id=request.request_id,
            error_code=e.code,
            message=e.message,
        )
        return JSONResponse(status_code=400, content=_model_dump(error))
    except Exception:
        error = AnalysisChatError(
            request_id=request.request_id,
            error_code="INTERNAL_ERROR",
            message="分析失败，请检查输入或 LLM 配置",
        )
        return JSONResponse(status_code=500, content=_model_dump(error))


@app.get("/v1/metrics/formulas", response_model=List[MetricFormula])
def list_metric_formulas():
    return formula_store.list()


@app.get("/v1/metrics/formulas/{metric_key}", response_model=MetricFormula)
def get_metric_formula(metric_key: str):
    record = formula_store.get(metric_key)
    if not record:
        raise HTTPException(status_code=404, detail=f"metric formula not found: {metric_key}")
    return record


@app.post("/v1/metrics/formulas", response_model=MetricFormula)
def upsert_metric_formula(payload: UpsertMetricFormulaRequest):
    return formula_store.upsert(payload)


@app.delete("/v1/metrics/formulas/{metric_key}", response_model=Dict[str, bool])
def delete_metric_formula(metric_key: str):
    deleted = formula_store.delete(metric_key)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"metric formula not found: {metric_key}")
    return {"deleted": True}


@app.get("/v1/security/policy", response_model=SecurityPolicy)
def get_security_policy():
    return security_policy_store.get()


@app.post("/v1/security/policy", response_model=SecurityPolicy)
def save_security_policy(policy: SecurityPolicy):
    try:
        return security_policy_store.save(policy)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/v1/security/policy/reset", response_model=SecurityPolicy)
def reset_security_policy():
    return security_policy_store.reset()
