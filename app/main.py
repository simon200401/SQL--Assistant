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
    QueryExecuteRequest,
    QueryExecuteResponse,
    QueryExecuteSuccess,
    QueryExecuteError,
    QueryResultColumn,
    QueryResultRow,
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


# ==================== 自然语言直接查询并返回结果 ====================

import sqlite3
import time
from typing import Any, Tuple
from urllib.parse import urlparse


def _get_column_type(py_type: Any) -> str:
    """将 Python/DB 类型映射为 SQL 类型描述"""
    if py_type is None:
        return "string"
    py_type_str = str(py_type).upper()
    if any(t in py_type_str for t in ("INT", "SERIAL", "BIGINT", "SMALLINT")):
        return "integer"
    if any(t in py_type_str for t in ("REAL", "FLOAT", "DOUBLE", "DECIMAL", "NUMERIC")):
        return "float"
    if any(t in py_type_str for t in ("BOOL", "BOOLEAN")):
        return "boolean"
    if any(t in py_type_str for t in ("BLOB", "BINARY", "BYTEA")):
        return "binary"
    if any(t in py_type_str for t in ("DATE", "TIME", "TIMESTAMP")):
        return "datetime"
    return "string"


def _execute_sql_on_sqlite(sql: str, db_path: Path) -> Tuple[list[QueryResultColumn], list[QueryResultRow], int, float]:
    """在 SQLite 数据库上执行 SQL"""
    start_time = time.time()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(sql)
        
        columns = []
        if cursor.description:
            for col in cursor.description:
                col_name = col[0]
                col_type = _get_column_type(col[1] if len(col) > 1 else "TEXT")
                columns.append(QueryResultColumn(name=col_name, type=col_type))
        
        rows = []
        for row in cursor.fetchall():
            row_values = [dict(row)[col.name] for col in columns]
            rows.append(QueryResultRow(values=row_values))
        
        row_count = len(rows)
        execution_time_ms = (time.time() - start_time) * 1000
        
        return columns, rows, row_count, execution_time_ms
    finally:
        conn.close()


def _execute_sql_on_postgresql(sql: str, conn_string: str) -> Tuple[list[QueryResultColumn], list[QueryResultRow], int, float]:
    """在 PostgreSQL 数据库上执行 SQL"""
    import psycopg2
    from psycopg2.extras import RealDictCursor
    
    start_time = time.time()
    conn = psycopg2.connect(conn_string)
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(sql)
        
        columns = []
        if cursor.description:
            for col in cursor.description:
                col_name = col[0]
                col_type = _get_column_type(col[1])
                columns.append(QueryResultColumn(name=col_name, type=col_type))
        
        rows = []
        for row in cursor.fetchall():
            row_dict = dict(row)
            row_values = [row_dict.get(col.name) for col in columns]
            rows.append(QueryResultRow(values=row_values))
        
        row_count = len(rows)
        execution_time_ms = (time.time() - start_time) * 1000
        
        return columns, rows, row_count, execution_time_ms
    finally:
        conn.close()


def _execute_sql_on_mysql(sql: str, conn_string: str) -> Tuple[list[QueryResultColumn], list[QueryResultRow], int, float]:
    """在 MySQL 数据库上执行 SQL"""
    import pymysql
    from pymysql.cursors import DictCursor
    
    # 解析连接字符串: mysql://user:pass@host:port/dbname
    parsed = urlparse(conn_string)
    conn_params = {
        'host': parsed.hostname or 'localhost',
        'port': parsed.port or 3306,
        'user': parsed.username or 'root',
        'password': parsed.password or '',
        'database': parsed.path.lstrip('/') if parsed.path else '',
        'cursorclass': DictCursor,
    }
    
    start_time = time.time()
    conn = pymysql.connect(**conn_params)
    try:
        cursor = conn.cursor()
        cursor.execute(sql)
        
        columns = []
        if cursor.description:
            for col in cursor.description:
                col_name = col[0]
                col_type = _get_column_type(col[1])
                columns.append(QueryResultColumn(name=col_name, type=col_type))
        
        rows = []
        for row in cursor.fetchall():
            row_values = [row.get(col.name) for col in columns]
            rows.append(QueryResultRow(values=row_values))
        
        row_count = len(rows)
        execution_time_ms = (time.time() - start_time) * 1000
        
        return columns, rows, row_count, execution_time_ms
    finally:
        conn.close()


def _detect_db_type(conn_string: str) -> str:
    """根据连接字符串检测数据库类型"""
    conn_lower = conn_string.lower()
    if conn_lower.startswith("postgresql://") or conn_lower.startswith("postgres://"):
        return "postgresql"
    if conn_lower.startswith("mysql://"):
        return "mysql"
    if conn_lower.startswith("sqlite://"):
        return "sqlite"
    # 如果没有协议前缀，可能是纯 SQLite 路径或 PostgreSQL DSN
    if ".db" in conn_lower or conn_lower.startswith("/") or conn_lower.startswith("./"):
        return "sqlite"
    return "unknown"


@app.post("/v1/query/execute", response_model=QueryExecuteResponse)
def execute_query(request: QueryExecuteRequest):
    """
    自然语言查询直接返回执行结果
    
    完整流程：
    1. SQL 生成（规则引擎）
    2. LLM 兜底（规则未识别时）
    3. 安全审查
    4. 执行 SQL
    5. 返回结果
    """
    _ = build_prompt_bundle(request)
    
    generated_sql = None
    llm_fallback_applied = False
    runtime_warnings = []
    
    try:
        # 1. 生成 SQL（规则引擎）
        sql_result = service.generate(request)
        runtime_warnings = list(sql_result.warnings)
        
        # 2. LLM 兜底：当规则未识别指标时
        answer_main_sql = sql_result.sql.main_sql
        answer_intent_summary = sql_result.intent_summary
        
        if any("未识别明确指标" in w for w in sql_result.warnings):
            llm_fallback, fallback_warning = llm_analyzer.suggest_sql_fallback(
                user_query=request.user_query,
                schema_dict=_model_dump(request.schema_data),
                dialect=request.dialect,
                max_rows=request.constraints.max_rows,
            )
            if fallback_warning:
                runtime_warnings.append(fallback_warning)
            
            if llm_fallback:
                suggested_sql = str(llm_fallback.get("suggested_sql", "")).strip()
                if _is_safe_fallback_sql(suggested_sql):
                    llm_fallback["applied"] = True
                    llm_fallback["reason"] = "规则未识别指标，已由 LLM 兜底生成 main_sql"
                    answer_main_sql = suggested_sql
                    llm_fallback_applied = True
                    
                    llm_intent = str(llm_fallback.get("intent_summary", "")).strip()
                    if llm_intent:
                        answer_intent_summary = llm_intent
                    
                    runtime_warnings.append("规则未识别指标，已切换到 LLM 兜底 SQL 作为主答案")
                else:
                    llm_fallback["applied"] = False
                    runtime_warnings.append("LLM 兜底 SQL 未通过只读安全检查，未替换主答案")
        
        generated_sql = answer_main_sql
        
        # 3. 安全检查 - 如果是 LLM 兜底且未通过检查，拒绝执行
        if sql_result.security_review.decision == "BLOCK":
            error = QueryExecuteError(
                request_id=request.request_id,
                error_code="SECURITY_BLOCKED",
                message=f"SQL 安全审查未通过: {'; '.join(sql_result.security_review.blocked_reasons)}",
                generated_sql=generated_sql,
            )
            return JSONResponse(status_code=403, content=_model_dump(error))
        
        # 4. 确定数据库连接并执行
        if request.db_connection_string:
            db_type = _detect_db_type(request.db_connection_string)
            
            if db_type == "postgresql":
                columns, rows, row_count, execution_time_ms = _execute_sql_on_postgresql(
                    sql=generated_sql,
                    conn_string=request.db_connection_string
                )
            elif db_type == "mysql":
                columns, rows, row_count, execution_time_ms = _execute_sql_on_mysql(
                    sql=generated_sql,
                    conn_string=request.db_connection_string
                )
            elif db_type == "sqlite":
                db_path = request.db_connection_string.replace("sqlite://", "")
                columns, rows, row_count, execution_time_ms = _execute_sql_on_sqlite(
                    sql=generated_sql,
                    db_path=Path(db_path)
                )
            else:
                error = QueryExecuteError(
                    request_id=request.request_id,
                    error_code="UNSUPPORTED_DB",
                    message=f"不支持的数据库类型，连接字符串: {request.db_connection_string[:30]}...",
                    generated_sql=generated_sql,
                )
                return JSONResponse(status_code=400, content=_model_dump(error))
        else:
            # 使用默认实验数据库
            db_path = ROOT_DIR / "data" / "experiment.db"
            if not db_path.exists():
                error = QueryExecuteError(
                    request_id=request.request_id,
                    error_code="DB_NOT_FOUND",
                    message=f"实验数据库不存在: {db_path}，请先运行 scripts/build_experiment_db.py",
                    generated_sql=generated_sql,
                )
                return JSONResponse(status_code=500, content=_model_dump(error))
            
            columns, rows, row_count, execution_time_ms = _execute_sql_on_sqlite(
                sql=generated_sql,
                db_path=db_path
            )
        
        # 5. 构建成功响应
        if sql_result.security_review.decision == "WARN":
            runtime_warnings.append(f"安全审查警告: 风险评分 {sql_result.security_review.risk_score}")
        
        return QueryExecuteSuccess(
            request_id=request.request_id,
            user_query=request.user_query,
            generated_sql=generated_sql,
            intent_summary=answer_intent_summary,
            columns=columns,
            rows=rows,
            row_count=row_count,
            execution_time_ms=round(execution_time_ms, 2),
            metric_formula=sql_result.metric_formula,
            assumptions=list(sql_result.assumptions),
            warnings=list(dict.fromkeys(runtime_warnings)),
            security_review=sql_result.security_review,
            confidence=sql_result.confidence,
        )
        
    except SQLAgentError as e:
        error = QueryExecuteError(
            request_id=request.request_id,
            error_code=e.code,
            message=e.message,
            generated_sql=generated_sql,
            required_fields_hint=e.required_fields_hint,
        )
        return JSONResponse(status_code=400, content=_model_dump(error))
    except Exception as e:
        error = QueryExecuteError(
            request_id=request.request_id,
            error_code="INTERNAL_ERROR",
            message=f"内部错误: {str(e)}",
            generated_sql=generated_sql,
        )
        return JSONResponse(status_code=500, content=_model_dump(error))
