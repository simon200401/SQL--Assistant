from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field

try:
    from pydantic import ConfigDict  # type: ignore
except Exception:  # pragma: no cover
    ConfigDict = None


class ColumnSchema(BaseModel):
    name: str
    type: str = ""
    comment: str = ""


class TableSchema(BaseModel):
    name: str
    comment: str = ""
    columns: List[ColumnSchema]


class RelationSchema(BaseModel):
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    type: str = "inferred"


class SchemaSpec(BaseModel):
    tables: List[TableSchema]
    relations: List[RelationSchema] = Field(default_factory=list)


class Constraints(BaseModel):
    safe_mode: bool = True
    read_only: bool = True
    max_rows: int = 1000
    default_timezone: str = "UTC"
    allow_cte: bool = True
    need_alternatives: bool = True


class GenerateSQLRequest(BaseModel):
    request_id: Optional[str] = None
    user_query: str
    dialect: str = "postgresql"
    schema_data: SchemaSpec = Field(alias="schema")
    constraints: Constraints = Field(default_factory=Constraints)
    meta: Dict[str, Any] = Field(default_factory=dict)

    if ConfigDict is not None:  # pydantic v2
        model_config = ConfigDict(populate_by_name=True)
    else:  # pydantic v1
        class Config:
            allow_population_by_field_name = True


class MappingDetail(BaseModel):
    business_term: str
    table: str
    column: str
    rule: str


class ValidationItem(BaseModel):
    item: str
    passed: bool
    detail: str = ""


class SecurityCheckItem(BaseModel):
    rule: str
    passed: bool
    severity: str = "low"
    detail: str = ""


class SecurityRulePolicy(BaseModel):
    enabled: bool = True
    severity: Literal["low", "medium", "high"] = "medium"
    penalty: int = 10


class SecurityPolicy(BaseModel):
    policy_version: str = "1.0.0"
    pass_threshold: int = 90
    warn_threshold: int = 70
    max_join_count: int = 5
    pii_keywords: List[str] = Field(default_factory=list)
    sensitive_field_names: List[str] = Field(default_factory=list)
    big_table_keywords: List[str] = Field(default_factory=list)
    block_on_high_violation_in_safe_mode: bool = True
    rules: Dict[str, SecurityRulePolicy] = Field(default_factory=dict)


class SecurityReview(BaseModel):
    risk_score: int
    decision: Literal["PASS", "WARN", "BLOCK"]
    blocked_reasons: List[str] = Field(default_factory=list)
    checklist: List[SecurityCheckItem] = Field(default_factory=list)


class MetricFormula(BaseModel):
    metric_key: str
    metric_name: str
    description: str = ""
    numerator: str
    denominator: str = "1"
    expression: str = ""
    unit: str = ""
    tags: List[str] = Field(default_factory=list)
    updated_at: str = ""


class UpsertMetricFormulaRequest(BaseModel):
    metric_key: str
    metric_name: str
    description: str = ""
    numerator: str
    denominator: str = "1"
    expression: str = ""
    unit: str = ""
    tags: List[str] = Field(default_factory=list)


class SQLBlock(BaseModel):
    dialect: str
    main_sql: str
    alternative_sql: List[str] = Field(default_factory=list)


class GenerateSQLSuccess(BaseModel):
    request_id: Optional[str] = None
    status: Literal["ok"] = "ok"
    intent_summary: str
    mapping_details: List[MappingDetail]
    assumptions: List[str]
    sql: SQLBlock
    metric_formula: Optional[MetricFormula] = None
    validation_checklist: List[ValidationItem]
    security_review: SecurityReview
    warnings: List[str]
    followup_questions: List[str]
    confidence: float


class GenerateSQLError(BaseModel):
    request_id: Optional[str] = None
    status: Literal["error"] = "error"
    error_code: str
    message: str
    required_fields_hint: List[str] = Field(default_factory=list)


GenerateSQLResponse = Union[GenerateSQLSuccess, GenerateSQLError]


class AnalysisChatRequest(GenerateSQLRequest):
    analysis_goal: str = "解释SQL并给出结论建议"


class AnalysisLLMInfo(BaseModel):
    provider: str
    model: str
    enabled: bool
    warning: str = ""


class AnalysisAnswer(BaseModel):
    intent_summary: str
    main_sql: str
    alternative_sql: List[str] = Field(default_factory=list)
    metric_formula: Optional[MetricFormula] = None
    analysis_text: str
    followup_questions: List[str] = Field(default_factory=list)
    llm_fallback: Optional[Dict[str, Any]] = None


class AnalysisExplanation(BaseModel):
    mapping_details: List[MappingDetail] = Field(default_factory=list)
    assumptions: List[str] = Field(default_factory=list)


class AnalysisGovernance(BaseModel):
    validation_checklist: List[ValidationItem] = Field(default_factory=list)
    security_review: SecurityReview
    warnings: List[str] = Field(default_factory=list)
    confidence: float


class AnalysisMeta(BaseModel):
    llm: AnalysisLLMInfo
    sql_request_id: Optional[str] = None
    sql_status: str = "ok"


class AnalysisChatSuccess(BaseModel):
    request_id: Optional[str] = None
    status: Literal["ok"] = "ok"
    answer: AnalysisAnswer
    explanation: AnalysisExplanation
    governance: AnalysisGovernance
    meta: AnalysisMeta


class AnalysisChatError(BaseModel):
    request_id: Optional[str] = None
    status: Literal["error"] = "error"
    error_code: str
    message: str


AnalysisChatResponse = Union[AnalysisChatSuccess, AnalysisChatError]


# ==================== 自然语言直接查询并返回结果 ====================

class QueryExecuteRequest(GenerateSQLRequest):
    """自然语言查询并执行请求"""
    db_connection_string: Optional[str] = Field(
        default=None,
        description="数据库连接字符串，不传则使用默认实验数据库 (SQLite)"
    )


class QueryResultColumn(BaseModel):
    """结果集列定义"""
    name: str
    type: str = "string"


class QueryResultRow(BaseModel):
    """结果集行数据"""
    values: List[Any]


class QueryExecuteSuccess(BaseModel):
    """查询执行成功响应"""
    request_id: Optional[str] = None
    status: Literal["ok"] = "ok"
    user_query: str
    generated_sql: str
    intent_summary: str
    columns: List[QueryResultColumn]
    rows: List[QueryResultRow]
    row_count: int
    execution_time_ms: float
    metric_formula: Optional[MetricFormula] = None
    assumptions: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    security_review: Optional[SecurityReview] = None
    confidence: float = 0.0


class QueryExecuteError(BaseModel):
    """查询执行失败响应"""
    request_id: Optional[str] = None
    status: Literal["error"] = "error"
    error_code: str
    message: str
    generated_sql: Optional[str] = None
    required_fields_hint: List[str] = Field(default_factory=list)


QueryExecuteResponse = Union[QueryExecuteSuccess, QueryExecuteError]
