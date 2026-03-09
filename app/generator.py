import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from app.errors import SQLAgentError
from app.metric_formulas import MetricFormulaStore
from app.security_policy import SecurityPolicyStore, default_security_policy
from app.models import (
    GenerateSQLRequest,
    GenerateSQLSuccess,
    MappingDetail,
    MetricFormula,
    SecurityPolicy,
    SecurityRulePolicy,
    SecurityCheckItem,
    SecurityReview,
    SQLBlock,
    TableSchema,
    ValidationItem,
)


@dataclass
class TimeFilter:
    kind: str = "none"
    days: Optional[int] = None
    year: Optional[int] = None
    month: Optional[int] = None


@dataclass
class Intent:
    metric: str
    metric_term: str
    dimensions: List[str] = field(default_factory=list)
    top_n: Optional[int] = None
    time_filter: TimeFilter = field(default_factory=TimeFilter)
    sort_desc: bool = False
    retention_days: Optional[int] = None


class SchemaIndex:
    def __init__(self, tables: List[TableSchema]):
        self.tables = tables
        self.table_map: Dict[str, TableSchema] = {t.name.lower(): t for t in tables}

    def find_table_by_name_or_column(self, table_keywords: List[str], column_keywords: List[str]) -> Optional[TableSchema]:
        for table in self.tables:
            lname = table.name.lower()
            if any(k in lname for k in table_keywords):
                return table
        for table in self.tables:
            cols = [c.name.lower() for c in table.columns]
            if any(any(ck in col for ck in column_keywords) for col in cols):
                return table
        return self.tables[0] if self.tables else None

    def find_column(self, table: TableSchema, candidates: List[str]) -> Optional[str]:
        lower_to_original = {c.name.lower(): c.name for c in table.columns}
        for candidate in candidates:
            if candidate.lower() in lower_to_original:
                return lower_to_original[candidate.lower()]
        for candidate in candidates:
            for lower_name, original in lower_to_original.items():
                if candidate.lower() in lower_name:
                    return original
        return None

    def tables_with_column_candidates(self, candidates: List[str]) -> List[Tuple[TableSchema, str]]:
        hits: List[Tuple[TableSchema, str]] = []
        for table in self.tables:
            col = self.find_column(table, candidates)
            if col:
                hits.append((table, col))
        return hits


class SQLAgentService:
    def __init__(
        self,
        formula_store: Optional[MetricFormulaStore] = None,
        security_policy_store: Optional[SecurityPolicyStore] = None,
    ):
        self.formula_store = formula_store
        self.security_policy_store = security_policy_store

    def generate(self, request: GenerateSQLRequest) -> GenerateSQLSuccess:
        if not request.schema_data.tables:
            raise SQLAgentError("INSUFFICIENT_SCHEMA", "schema.tables 不能为空")

        schema_index = SchemaIndex(request.schema_data.tables)
        intent = self._parse_intent(request.user_query)

        base_table = self._choose_base_table(schema_index, intent)
        if not base_table:
            raise SQLAgentError("NO_CANDIDATE_TABLE", "无法从 schema 中定位主表")

        mapping_details: List[MappingDetail] = []
        assumptions: List[str] = []
        warnings: List[str] = []
        followup_questions: List[str] = []
        used_columns: List[Tuple[str, str]] = []

        joins: List[str] = []
        alias_map: Dict[str, str] = {base_table.name: "t0"}
        alias_cursor = 1

        # 1) metric mapping
        metric_expr, metric_alias, metric_mapping, metric_warnings, metric_assumptions, metric_required_cols, metric_where_clauses = self._build_metric(
            schema_index=schema_index,
            base_table=base_table,
            intent=intent,
            alias_map=alias_map,
            dialect=request.dialect,
        )
        mapping_details.extend(metric_mapping)
        warnings.extend(metric_warnings)
        assumptions.extend(metric_assumptions)
        used_columns.extend(metric_required_cols)

        # 2) dimension mapping + joins
        select_dims: List[str] = []
        group_by_dims: List[str] = []
        dim_order_expr: List[str] = []
        inferred_join_used = False

        for dim in intent.dimensions:
            dim_candidates = self._dimension_candidates(dim)
            base_hit = schema_index.find_column(base_table, dim_candidates)
            if base_hit:
                raw_expr = f"t0.{base_hit}"
                expr = self._date_expr(request.dialect, raw_expr) if dim == "日期" else raw_expr
                alias = self._dimension_alias(dim)
                select_dims.append(f"{expr} AS {alias}")
                group_by_dims.append(expr)
                dim_order_expr.append(alias)
                mapping_details.append(
                    MappingDetail(
                        business_term=dim,
                        table=base_table.name,
                        column=base_hit,
                        rule=f"GROUP BY {base_hit}",
                    )
                )
                used_columns.append((base_table.name, base_hit))
                continue

            hits = schema_index.tables_with_column_candidates(dim_candidates)
            if not hits:
                warnings.append(f"未找到维度 {dim} 的字段，已忽略")
                continue

            target_table, target_col = hits[0]
            if target_table.name == base_table.name:
                expr = f"t0.{target_col}"
            else:
                if target_table.name not in alias_map:
                    join_clause, inferred = self._resolve_join_clause(
                        request=request,
                        schema_index=schema_index,
                        base_table=base_table,
                        target_table=target_table,
                        base_alias="t0",
                        target_alias=f"t{alias_cursor}",
                    )
                    if not join_clause:
                        warnings.append(f"维度 {dim} 无法建立关联，已忽略")
                        continue
                    joins.append(join_clause)
                    alias_map[target_table.name] = f"t{alias_cursor}"
                    alias_cursor += 1
                    inferred_join_used = inferred_join_used or inferred
                    if inferred:
                        warnings.append(f"{base_table.name} 与 {target_table.name} 使用命名规则推断关联")
                        assumptions.append(f"假设 {base_table.name} 与 {target_table.name} 可通过 *_id 关联")

                raw_expr = f"{alias_map[target_table.name]}.{target_col}"
                expr = self._date_expr(request.dialect, raw_expr) if dim == "日期" else raw_expr

            alias = self._dimension_alias(dim)
            select_dims.append(f"{expr} AS {alias}")
            group_by_dims.append(expr)
            dim_order_expr.append(alias)
            mapping_details.append(
                MappingDetail(
                    business_term=dim,
                    table=target_table.name,
                    column=target_col,
                    rule=f"GROUP BY {target_col}",
                )
            )
            used_columns.append((target_table.name, target_col))

        # 3) time filter
        time_field, alternative_time_field = self._pick_time_field(schema_index, base_table, intent)
        where_clauses: List[str] = list(metric_where_clauses)
        alternative_sql: List[str] = []
        order_metric = bool(intent.top_n) or intent.sort_desc
        if intent.time_filter.kind != "none":
            if not time_field:
                raise SQLAgentError(
                    "INSUFFICIENT_SCHEMA",
                    "缺少可用于时间过滤的字段",
                    required_fields_hint=["created_at", "order_time", "paid_at", "registered_at"],
                )
            where_clauses.append(self._render_time_filter(request.dialect, f"t0.{time_field}", intent.time_filter))
            used_columns.append((base_table.name, time_field))

            if alternative_time_field and request.constraints.need_alternatives:
                alt_where = self._render_time_filter(request.dialect, f"t0.{alternative_time_field}", intent.time_filter)
                assumptions.append(f"时间字段默认使用 {base_table.name}.{time_field}")
                followup_questions.append(f"时间口径是否应使用 {alternative_time_field} 而非 {time_field}？")
                alternative_sql = self._render_sql(
                    dialect=request.dialect,
                    select_dims=select_dims,
                    metric_expr=metric_expr,
                    metric_alias=metric_alias,
                    from_table=base_table.name,
                    joins=joins,
                    where_clauses=[alt_where],
                    group_by_dims=group_by_dims,
                    order_metric=order_metric,
                    dim_order_expr=dim_order_expr,
                    top_n=intent.top_n,
                    max_rows=request.constraints.max_rows,
                )
            else:
                assumptions.append(f"时间字段使用 {base_table.name}.{time_field}")

            mapping_details.append(
                MappingDetail(
                    business_term=self._time_term(intent.time_filter),
                    table=base_table.name,
                    column=time_field,
                    rule=where_clauses[-1],
                )
            )

        main_sql_list = self._render_sql(
            dialect=request.dialect,
            select_dims=select_dims,
            metric_expr=metric_expr,
            metric_alias=metric_alias,
            from_table=base_table.name,
            joins=joins,
            where_clauses=where_clauses,
            group_by_dims=group_by_dims,
            order_metric=order_metric,
            dim_order_expr=dim_order_expr,
            top_n=intent.top_n,
            max_rows=request.constraints.max_rows,
        )

        main_sql = main_sql_list[0]

        validations = self._validate(
            schema_index=schema_index,
            sql=main_sql,
            used_columns=used_columns,
            inferred_join_used=inferred_join_used,
            read_only=request.constraints.read_only,
        )
        security_review = self._security_review(
            sql=main_sql,
            schema_index=schema_index,
            request=request,
            where_clauses=where_clauses,
        )
        if security_review.decision == "BLOCK":
            warnings.append("SQL 安全审查未通过，建议修改后再执行")

        confidence = 0.95
        if inferred_join_used:
            confidence -= 0.15
        if followup_questions:
            confidence -= 0.15
        if warnings:
            confidence -= 0.05
        if security_review.decision == "WARN":
            confidence -= 0.08
        if security_review.decision == "BLOCK":
            confidence -= 0.18
        confidence = max(0.4, min(0.99, round(confidence, 2)))
        metric_formula = self._resolve_metric_formula(intent.metric)

        return GenerateSQLSuccess(
            request_id=request.request_id,
            intent_summary=self._intent_summary(intent),
            mapping_details=mapping_details,
            assumptions=list(dict.fromkeys(assumptions)),
            sql=SQLBlock(dialect=request.dialect, main_sql=main_sql, alternative_sql=alternative_sql),
            metric_formula=metric_formula,
            validation_checklist=validations,
            security_review=security_review,
            warnings=list(dict.fromkeys(warnings)),
            followup_questions=list(dict.fromkeys(followup_questions)),
            confidence=confidence,
        )

    def _parse_intent(self, query: str) -> Intent:
        q = query.lower()

        if any(k in q for k in ["gmv", "成交额", "销售额", "交易额"]):
            metric = "gmv"
            metric_term = "GMV"
        elif any(k in q for k in ["支付订单数", "已支付订单数", "付款订单数"]):
            metric = "paid_order_count"
            metric_term = "支付订单数"
        elif any(k in q for k in ["客单价", "平均订单金额", "平均支付金额"]):
            metric = "avg_order_amount"
            metric_term = "客单价"
        elif any(k in q for k in ["复购用户数", "二次购买用户数"]):
            metric = "repeat_purchase_user_count"
            metric_term = "复购用户数"
        elif any(k in q for k in ["活跃用户数", "dau", "mau", "wau"]):
            metric = "active_user_count"
            metric_term = "活跃用户数"
        elif any(k in q for k in ["下单用户数", "购买用户数", "支付用户数"]):
            metric = "order_user_count"
            metric_term = "下单用户数"
        elif any(k in q for k in ["新增用户", "新用户"]):
            metric = "new_user_count"
            metric_term = "新增用户"
        elif any(k in q for k in ["订单数", "订单量", "下单量"]):
            metric = "order_count"
            metric_term = "订单数"
        else:
            metric = "row_count"
            metric_term = "记录数"

        dimensions: List[str] = []
        if any(k in q for k in ["渠道", "channel"]):
            dimensions.append("渠道")
        if any(k in q for k in ["省份", "province"]):
            dimensions.append("省份")
        if any(k in q for k in ["每天", "按天", "每日"]):
            dimensions.append("日期")
        if any(k in q for k in ["城市", "city"]):
            dimensions.append("城市")
        if any(k in q for k in ["设备", "device"]):
            dimensions.append("设备")
        if any(k in q for k in ["平台", "platform", "端"]):
            dimensions.append("平台")

        top_n: Optional[int] = None
        match_top = re.search(r"(?:top|前)\s*(\d+)", q)
        if match_top:
            top_n = int(match_top.group(1))

        time_filter = self._parse_time_filter(query)
        sort_desc = ("降序" in query) or ("倒序" in query)

        return Intent(
            metric=metric,
            metric_term=metric_term,
            dimensions=dimensions,
            top_n=top_n,
            time_filter=time_filter,
            sort_desc=sort_desc,
        )

    def _parse_time_filter(self, query: str) -> TimeFilter:
        recent = re.search(r"最近\s*(\d+)\s*天", query)
        if recent:
            return TimeFilter(kind="recent_days", days=int(recent.group(1)))

        near_days = re.search(r"近\s*(\d+)\s*[天日]", query)
        if near_days:
            return TimeFilter(kind="recent_days", days=int(near_days.group(1)))

        ym = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", query)
        if ym:
            return TimeFilter(kind="year_month", year=int(ym.group(1)), month=int(ym.group(2)))

        if "本月" in query:
            return TimeFilter(kind="this_month")

        return TimeFilter(kind="none")

    def _choose_base_table(self, schema_index: SchemaIndex, intent: Intent) -> Optional[TableSchema]:
        if intent.metric in {"order_count", "order_user_count", "gmv", "paid_order_count", "avg_order_amount", "repeat_purchase_user_count"}:
            return schema_index.find_table_by_name_or_column(["order", "orders"], ["order_id", "pay_amount", "amount"]) \
                or schema_index.tables[0]

        if intent.metric in {"new_user_count", "active_user_count"}:
            return schema_index.find_table_by_name_or_column(["user", "users"], ["user_id", "registered_at", "created_at"]) \
                or schema_index.tables[0]

        return schema_index.tables[0]

    def _build_metric(
        self,
        schema_index: SchemaIndex,
        base_table: TableSchema,
        intent: Intent,
        alias_map: Dict[str, str],
        dialect: str,
    ) -> Tuple[str, str, List[MappingDetail], List[str], List[str], List[Tuple[str, str]], List[str]]:
        mapping: List[MappingDetail] = []
        warnings: List[str] = []
        assumptions: List[str] = []
        used_cols: List[Tuple[str, str]] = []
        where_clauses: List[str] = []

        paid_status_col = schema_index.find_column(base_table, ["status", "order_status", "pay_status"])
        paid_time_col = schema_index.find_column(base_table, ["paid_at", "pay_time", "payment_time"])

        def attach_paid_filter() -> None:
            if paid_status_col:
                where_clauses.append(f"LOWER(t0.{paid_status_col}) IN ('paid', 'success', 'completed')")
                assumptions.append(f"支付口径默认 {paid_status_col} in (paid/success/completed)")
                used_cols.append((base_table.name, paid_status_col))
            elif paid_time_col:
                where_clauses.append(f"t0.{paid_time_col} IS NOT NULL")
                assumptions.append(f"支付口径默认 {paid_time_col} 非空")
                used_cols.append((base_table.name, paid_time_col))
            else:
                warnings.append("未识别支付状态字段，已按全量记录计算")

        if intent.metric == "gmv":
            amount_col = schema_index.find_column(base_table, ["pay_amount", "amount", "gmv", "total_amount", "order_amount"])
            if not amount_col:
                raise SQLAgentError(
                    "INSUFFICIENT_SCHEMA",
                    "缺少 GMV 对应金额字段",
                    required_fields_hint=["pay_amount", "amount", "gmv", "total_amount"],
                )
            metric_expr = f"SUM(t0.{amount_col})"
            metric_alias = "gmv"
            attach_paid_filter()
            mapping.append(MappingDetail(business_term="GMV", table=base_table.name, column=amount_col, rule="SUM(amount_col)"))
            assumptions.append(f"GMV 口径定义为 {amount_col} 求和")
            used_cols.append((base_table.name, amount_col))
            return metric_expr, metric_alias, mapping, warnings, assumptions, used_cols, where_clauses

        if intent.metric == "paid_order_count":
            order_col = schema_index.find_column(base_table, ["order_id", "id", "trade_id"])
            metric_expr = f"COUNT(DISTINCT t0.{order_col})" if order_col else "COUNT(*)"
            metric_alias = "paid_order_cnt"
            attach_paid_filter()
            mapping.append(MappingDetail(business_term="支付订单数", table=base_table.name, column=order_col or "*", rule="COUNT(DISTINCT order_id)"))
            if order_col:
                used_cols.append((base_table.name, order_col))
            return metric_expr, metric_alias, mapping, warnings, assumptions, used_cols, where_clauses

        if intent.metric == "avg_order_amount":
            amount_col = schema_index.find_column(base_table, ["pay_amount", "amount", "gmv", "total_amount", "order_amount"])
            if not amount_col:
                raise SQLAgentError(
                    "INSUFFICIENT_SCHEMA",
                    "缺少客单价对应金额字段",
                    required_fields_hint=["pay_amount", "amount", "total_amount"],
                )
            metric_expr = f"AVG(t0.{amount_col})"
            metric_alias = "avg_order_amount"
            attach_paid_filter()
            mapping.append(MappingDetail(business_term="客单价", table=base_table.name, column=amount_col, rule="AVG(amount_col)"))
            assumptions.append("客单价定义为支付订单平均金额")
            used_cols.append((base_table.name, amount_col))
            return metric_expr, metric_alias, mapping, warnings, assumptions, used_cols, where_clauses

        if intent.metric == "repeat_purchase_user_count":
            user_col = schema_index.find_column(base_table, ["user_id", "buyer_id", "uid"])
            if not user_col:
                raise SQLAgentError(
                    "INSUFFICIENT_SCHEMA",
                    "缺少用户字段，无法计算复购用户数",
                    required_fields_hint=["user_id", "buyer_id"],
                )
            metric_expr = (
                "COUNT(DISTINCT CASE WHEN "
                f"(SELECT COUNT(*) FROM {base_table.name} t_rep WHERE t_rep.{user_col} = t0.{user_col}) > 1 "
                f"THEN t0.{user_col} END)"
            )
            metric_alias = "repeat_purchase_user_cnt"
            mapping.append(MappingDetail(business_term="复购用户数", table=base_table.name, column=user_col, rule="COUNT(DISTINCT repeat users)"))
            assumptions.append("复购用户定义为订单数大于1的用户")
            used_cols.append((base_table.name, user_col))
            return metric_expr, metric_alias, mapping, warnings, assumptions, used_cols, where_clauses

        if intent.metric == "order_user_count":
            user_col = schema_index.find_column(base_table, ["user_id", "buyer_id", "uid"])
            if not user_col:
                raise SQLAgentError(
                    "INSUFFICIENT_SCHEMA",
                    "缺少用户字段，无法计算下单用户数",
                    required_fields_hint=["user_id", "buyer_id"],
                )
            metric_expr = f"COUNT(DISTINCT t0.{user_col})"
            metric_alias = "order_user_cnt"
            mapping.append(MappingDetail(business_term="下单用户数", table=base_table.name, column=user_col, rule="COUNT(DISTINCT user_id)"))
            assumptions.append("下单用户数定义为去重用户数")
            used_cols.append((base_table.name, user_col))
            return metric_expr, metric_alias, mapping, warnings, assumptions, used_cols, where_clauses

        if intent.metric == "active_user_count":
            user_col = schema_index.find_column(base_table, ["user_id", "uid", "member_id", "id"])
            if not user_col:
                raise SQLAgentError(
                    "INSUFFICIENT_SCHEMA",
                    "缺少用户字段，无法计算活跃用户数",
                    required_fields_hint=["user_id", "uid", "member_id"],
                )
            metric_expr = f"COUNT(DISTINCT t0.{user_col})"
            metric_alias = "active_user_cnt"
            mapping.append(MappingDetail(business_term="活跃用户数", table=base_table.name, column=user_col, rule="COUNT(DISTINCT user_id)"))
            assumptions.append("活跃用户数定义为时间窗内去重用户数")
            used_cols.append((base_table.name, user_col))
            return metric_expr, metric_alias, mapping, warnings, assumptions, used_cols, where_clauses

        if intent.metric == "new_user_count":
            user_col = schema_index.find_column(base_table, ["user_id", "id"])
            if not user_col:
                user_col = "*"
            metric_expr = "COUNT(*)" if user_col == "*" else f"COUNT(DISTINCT t0.{user_col})"
            metric_alias = "new_user_cnt"
            mapping.append(MappingDetail(business_term="新增用户", table=base_table.name, column=user_col, rule="COUNT(DISTINCT user_id)" if user_col != "*" else "COUNT(*)"))
            assumptions.append("新增用户默认按用户主键去重计数")
            if user_col != "*":
                used_cols.append((base_table.name, user_col))
            return metric_expr, metric_alias, mapping, warnings, assumptions, used_cols, where_clauses

        if intent.metric == "order_count":
            order_col = schema_index.find_column(base_table, ["order_id", "id"])
            metric_expr = "COUNT(*)" if not order_col else f"COUNT(t0.{order_col})"
            metric_alias = "order_cnt"
            mapping.append(MappingDetail(business_term="订单数", table=base_table.name, column=order_col or "*", rule="COUNT(*)"))
            if order_col:
                used_cols.append((base_table.name, order_col))
            return metric_expr, metric_alias, mapping, warnings, assumptions, used_cols, where_clauses

        metric_expr = "COUNT(*)"
        metric_alias = "row_cnt"
        mapping.append(MappingDetail(business_term="记录数", table=base_table.name, column="*", rule="COUNT(*)"))
        warnings.append("未识别明确指标，已回退为记录数")
        return metric_expr, metric_alias, mapping, warnings, assumptions, used_cols, where_clauses

    def _dimension_candidates(self, dim: str) -> List[str]:
        if dim == "渠道":
            return ["channel", "source", "traffic_source"]
        if dim == "省份":
            return ["province", "region", "user_province"]
        if dim == "城市":
            return ["city", "user_city"]
        if dim == "设备":
            return ["device", "device_type", "os", "terminal"]
        if dim == "平台":
            return ["platform", "app_platform", "client_type"]
        if dim == "日期":
            return ["created_at", "create_time", "order_time", "paid_at", "pay_time", "registered_at"]
        return [dim]

    def _dimension_alias(self, dim: str) -> str:
        return {"渠道": "channel", "省份": "province", "城市": "city", "设备": "device", "平台": "platform", "日期": "dt"}.get(dim, dim)

    def _resolve_join_clause(
        self,
        request: GenerateSQLRequest,
        schema_index: SchemaIndex,
        base_table: TableSchema,
        target_table: TableSchema,
        base_alias: str,
        target_alias: str,
    ) -> Tuple[Optional[str], bool]:
        for rel in request.schema_data.relations:
            if rel.left_table == base_table.name and rel.right_table == target_table.name:
                return (
                    f"JOIN {target_table.name} {target_alias} ON {base_alias}.{rel.left_column} = {target_alias}.{rel.right_column}",
                    rel.type == "inferred",
                )
            if rel.right_table == base_table.name and rel.left_table == target_table.name:
                return (
                    f"JOIN {target_table.name} {target_alias} ON {base_alias}.{rel.right_column} = {target_alias}.{rel.left_column}",
                    rel.type == "inferred",
                )

        base_ids = [c.name for c in base_table.columns if c.name.lower().endswith("_id")]
        target_ids = [c.name for c in target_table.columns if c.name.lower().endswith("_id")]
        for bcol in base_ids:
            for tcol in target_ids:
                if bcol.lower() == tcol.lower():
                    return f"JOIN {target_table.name} {target_alias} ON {base_alias}.{bcol} = {target_alias}.{tcol}", True

        return None, False

    def _pick_time_field(self, schema_index: SchemaIndex, base_table: TableSchema, intent: Intent) -> Tuple[Optional[str], Optional[str]]:
        if intent.time_filter.kind == "none" and "日期" not in intent.dimensions:
            return None, None

        preferred = ["created_at", "create_time", "order_time", "paid_at", "pay_time", "registered_at"]
        if intent.metric == "gmv":
            preferred = ["paid_at", "pay_time", "created_at", "order_time", "create_time"]
        elif intent.metric == "new_user_count":
            preferred = ["registered_at", "created_at", "create_time"]

        hits = [schema_index.find_column(base_table, [p]) for p in preferred]
        hits = [h for h in hits if h]
        if not hits:
            return None, None

        primary = hits[0]
        alternative = hits[1] if len(hits) > 1 else None
        return primary, alternative

    def _render_time_filter(self, dialect: str, field_expr: str, tf: TimeFilter) -> str:
        d = dialect.lower()
        if tf.kind == "recent_days":
            if d == "sqlite":
                return f"{field_expr} >= datetime('now', '-{tf.days} day')"
            if d == "mysql":
                return f"{field_expr} >= DATE_SUB(CURDATE(), INTERVAL {tf.days} DAY)"
            if d in {"postgresql", "postgres", "redshift"}:
                return f"{field_expr} >= CURRENT_DATE - INTERVAL '{tf.days} day'"
            if d in {"spark", "sparksql", "hive"}:
                return f"{field_expr} >= date_sub(current_date(), {tf.days})"
            return f"{field_expr} >= CURRENT_DATE - INTERVAL '{tf.days}' DAY"

        if tf.kind == "this_month":
            if d == "sqlite":
                return f"{field_expr} >= date('now', 'start of month') AND {field_expr} < date('now', 'start of month', '+1 month')"
            if d == "mysql":
                return f"{field_expr} >= DATE_FORMAT(CURDATE(), '%Y-%m-01') AND {field_expr} < DATE_ADD(DATE_FORMAT(CURDATE(), '%Y-%m-01'), INTERVAL 1 MONTH)"
            if d in {"postgresql", "postgres", "redshift"}:
                return f"{field_expr} >= date_trunc('month', CURRENT_DATE) AND {field_expr} < date_trunc('month', CURRENT_DATE) + INTERVAL '1 month'"
            return f"{field_expr} >= DATE_TRUNC('month', CURRENT_DATE) AND {field_expr} < ADD_MONTHS(DATE_TRUNC('month', CURRENT_DATE), 1)"

        if tf.kind == "year_month" and tf.year and tf.month:
            y, m = tf.year, tf.month
            next_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)
            start_date = f"{y:04d}-{m:02d}-01"
            end_date = f"{next_y:04d}-{next_m:02d}-01"
            if d == "sqlite":
                return f"{field_expr} >= date('{start_date}') AND {field_expr} < date('{end_date}')"
            if d == "mysql":
                return f"{field_expr} >= '{start_date}' AND {field_expr} < '{end_date}'"
            if d in {"postgresql", "postgres", "redshift"}:
                return f"{field_expr} >= DATE '{start_date}' AND {field_expr} < DATE '{end_date}'"
            return f"{field_expr} >= '{start_date}' AND {field_expr} < '{end_date}'"

        return "1=1"

    def _date_expr(self, dialect: str, field_expr: str) -> str:
        d = dialect.lower()
        if d == "mysql":
            return f"DATE({field_expr})"
        if d == "sqlite":
            return f"DATE({field_expr})"
        if d in {"postgresql", "postgres", "redshift"}:
            return f"DATE({field_expr})"
        if d in {"spark", "sparksql", "hive"}:
            return f"to_date({field_expr})"
        return f"DATE({field_expr})"

    def _render_sql(
        self,
        dialect: str,
        select_dims: List[str],
        metric_expr: str,
        metric_alias: str,
        from_table: str,
        joins: List[str],
        where_clauses: List[str],
        group_by_dims: List[str],
        order_metric: bool,
        dim_order_expr: List[str],
        top_n: Optional[int],
        max_rows: int,
    ) -> List[str]:
        d = dialect.lower()

        select_parts = list(select_dims)
        select_parts.append(f"{metric_expr} AS {metric_alias}")

        lines: List[str] = []
        lines.append("SELECT")
        lines.append("  " + ",\n  ".join(select_parts))
        lines.append(f"FROM {from_table} t0")

        for join in joins:
            lines.append(join)

        if where_clauses:
            lines.append("WHERE " + " AND ".join(where_clauses))

        if group_by_dims:
            lines.append("GROUP BY " + ", ".join(group_by_dims))

        order_parts: List[str] = []
        if order_metric:
            order_parts.append(f"{metric_alias} DESC")
        elif dim_order_expr:
            if d == "mysql" and "dt" in dim_order_expr:
                order_parts.append("dt ASC")
            else:
                order_parts.extend([f"{x} ASC" for x in dim_order_expr])

        if order_parts:
            lines.append("ORDER BY " + ", ".join(order_parts))

        limit_val = top_n if top_n else max_rows
        lines.append(f"LIMIT {limit_val}")

        sql = "\n".join(lines).strip() + ";"
        return [sql]

    def _validate(
        self,
        schema_index: SchemaIndex,
        sql: str,
        used_columns: List[Tuple[str, str]],
        inferred_join_used: bool,
        read_only: bool,
    ) -> List[ValidationItem]:
        checklist: List[ValidationItem] = []

        all_ok = True
        for table_name, col_name in used_columns:
            table = schema_index.table_map.get(table_name.lower())
            if not table:
                all_ok = False
                continue
            if col_name == "*":
                continue
            exists = any(c.name.lower() == col_name.lower() for c in table.columns)
            if not exists:
                all_ok = False
                break

        checklist.append(ValidationItem(item="字段存在性", passed=all_ok, detail="引用字段均可在 schema 中定位" if all_ok else "存在缺失字段"))

        if inferred_join_used:
            checklist.append(ValidationItem(item="JOIN 可靠性", passed=True, detail="使用了命名推断关联，建议人工复核"))
        else:
            checklist.append(ValidationItem(item="JOIN 完整性", passed=True, detail="JOIN 条件完整"))

        has_select = sql.strip().lower().startswith("select") or sql.strip().lower().startswith("with")
        checklist.append(ValidationItem(item="只读安全策略", passed=(has_select if read_only else True), detail="仅生成 SELECT/CTE"))

        aggregate_ok = bool(re.search(r"\b(count|sum|avg|min|max)\s*\(", sql.lower()))
        checklist.append(ValidationItem(item="聚合合法性", passed=aggregate_ok, detail="聚合函数与 GROUP BY 结构已生成"))

        return checklist

    def _security_review(
        self,
        sql: str,
        schema_index: SchemaIndex,
        request: GenerateSQLRequest,
        where_clauses: List[str],
    ) -> SecurityReview:
        policy = self._resolve_security_policy()
        checks: List[SecurityCheckItem] = []
        blocked_reasons: List[str] = []
        score = 100
        sql_lower = sql.lower()

        def add_check(rule_key: str, rule_label: str, passed: bool, detail: str) -> None:
            nonlocal score
            rule_policy = self._rule_policy(policy, rule_key)
            if not rule_policy.enabled:
                return

            checks.append(
                SecurityCheckItem(
                    rule=rule_label,
                    passed=passed,
                    severity=rule_policy.severity,
                    detail=detail,
                )
            )
            if not passed:
                score -= rule_policy.penalty
                if rule_policy.severity == "high":
                    blocked_reasons.append(detail)

        read_only_ok = sql_lower.strip().startswith(("select", "with"))
        forbidden_hit = re.search(r"\b(insert|update|delete|drop|truncate|alter|create)\b", sql_lower) is not None
        add_check(
            rule_key="read_only",
            rule_label="只读语句限制",
            passed=read_only_ok and not forbidden_hit,
            detail="仅允许 SELECT/CTE，禁止写操作",
        )

        multi_stmt = re.search(r";\s*\w", sql.strip()) is not None
        add_check(
            rule_key="single_statement",
            rule_label="单语句限制",
            passed=not multi_stmt,
            detail="检测到多语句执行风险",
        )

        select_star = re.search(r"\bselect\s+\*", sql_lower) is not None
        add_check(
            rule_key="no_select_star",
            rule_label="禁止 SELECT *",
            passed=not select_star,
            detail="建议显式列名以降低敏感字段泄露风险",
        )

        has_limit = re.search(r"\blimit\s+\d+\b", sql_lower) is not None
        add_check(
            rule_key="limit_required",
            rule_label="结果行数限制",
            passed=has_limit,
            detail="缺少 LIMIT，可能导致大结果集导出",
        )

        join_count = len(re.findall(r"\bjoin\b", sql_lower))
        on_count = len(re.findall(r"\bon\b", sql_lower))
        add_check(
            rule_key="join_condition",
            rule_label="JOIN 条件完整性",
            passed=(join_count == 0 or on_count >= join_count),
            detail="存在 JOIN 但 ON 条件不完整，可能产生笛卡尔积",
        )

        add_check(
            rule_key="join_count",
            rule_label="JOIN 数量控制",
            passed=join_count <= policy.max_join_count,
            detail="JOIN 过多可能造成资源风险",
        )

        pii_keywords = [k.lower() for k in policy.pii_keywords]
        sensitive_names = [k.lower() for k in policy.sensitive_field_names]
        schema_sensitive_cols = []
        for table in schema_index.tables:
            for col in table.columns:
                col_name = col.name.lower()
                if any(k in col_name for k in pii_keywords) or col_name in sensitive_names:
                    schema_sensitive_cols.append(col_name)

        pii_hits = []
        for col_name in schema_sensitive_cols:
            if re.search(rf"\b{re.escape(col_name)}\b", sql_lower):
                pii_hits.append(col_name)

        add_check(
            rule_key="pii_scan",
            rule_label="敏感字段扫描",
            passed=(len(pii_hits) == 0),
            detail=f"命中敏感字段: {', '.join(sorted(set(pii_hits)))}" if pii_hits else "未命中敏感字段",
        )

        big_table_keywords = [k.lower() for k in policy.big_table_keywords]
        likely_big_table = any(
            re.search(rf"\bfrom\s+\w*{re.escape(keyword)}\w*\b", sql_lower) is not None
            for keyword in big_table_keywords
        )
        has_where = bool(where_clauses) or (" where " in f" {sql_lower} ")
        add_check(
            rule_key="big_table_where",
            rule_label="大表过滤建议",
            passed=(not likely_big_table or has_where),
            detail="疑似大表查询未带 WHERE 条件",
        )

        score = max(0, min(100, score))
        if score >= policy.pass_threshold:
            decision = "PASS"
        elif score >= policy.warn_threshold:
            decision = "WARN"
        else:
            decision = "BLOCK"

        if request.constraints.safe_mode and policy.block_on_high_violation_in_safe_mode and blocked_reasons:
            decision = "BLOCK"

        if decision == "BLOCK" and not blocked_reasons:
            blocked_reasons.append("风险评分过低，已触发安全门禁")

        return SecurityReview(
            risk_score=score,
            decision=decision,
            blocked_reasons=list(dict.fromkeys(blocked_reasons)),
            checklist=checks,
        )

    def _time_term(self, tf: TimeFilter) -> str:
        if tf.kind == "recent_days" and tf.days:
            return f"最近{tf.days}天"
        if tf.kind == "this_month":
            return "本月"
        if tf.kind == "year_month" and tf.year and tf.month:
            return f"{tf.year}年{tf.month}月"
        return "时间过滤"

    def _intent_summary(self, intent: Intent) -> str:
        dim_text = "、".join(intent.dimensions) if intent.dimensions else "整体"
        tf_text = self._time_term(intent.time_filter) if intent.time_filter.kind != "none" else "全时段"
        return f"按{dim_text}统计{intent.metric_term}，时间范围：{tf_text}"

    def _resolve_metric_formula(self, metric_key: str) -> Optional[MetricFormula]:
        if not self.formula_store:
            return None
        return self.formula_store.get(metric_key)

    def _resolve_security_policy(self) -> SecurityPolicy:
        if not self.security_policy_store:
            return default_security_policy()
        return self.security_policy_store.get()

    def _rule_policy(self, policy: SecurityPolicy, rule_key: str) -> SecurityRulePolicy:
        if rule_key in policy.rules:
            return policy.rules[rule_key]
        return SecurityRulePolicy()
