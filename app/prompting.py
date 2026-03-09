import json
from typing import Dict

from app.models import GenerateSQLRequest


SYSTEM_PROMPT = """你是 SQL 智能生成 Agent。仅基于输入 schema 和用户问题生成只读 SQL。
禁止虚构不存在的表/字段。禁止输出写操作 SQL。
必须输出 JSON，字段包括 intent_summary, mapping_details, assumptions, sql, validation_checklist, warnings, followup_questions, confidence。
若口径不确定：输出 main_sql + alternative_sql，并提出确认问题。"""


DEVELOPER_PROMPT = """执行流程：
1) 解析意图：指标、维度、过滤、排序、时间范围
2) schema 映射：业务词 -> 表字段
3) JOIN 推断：优先显式 relations；其次 *_id 命名推断并标记 inferred
4) 生成 SQL：显式列名，避免 SELECT *，兼容 dialect
5) 自检：字段存在、JOIN 完整、聚合合法、只读安全
6) 输出标准 JSON；confidence 取 0~1

输出约束：
- 不要附加自然语言解释到 JSON 外部
- 如果信息不足，status=error 并给 required_fields_hint"""


def _model_dump(model):
    if hasattr(model, "model_dump"):
        return model.model_dump()  # type: ignore[attr-defined]
    return model.dict()


def build_user_prompt(request: GenerateSQLRequest) -> str:
    schema_json = json.dumps(_model_dump(request.schema_data), ensure_ascii=False)
    constraints_json = json.dumps(_model_dump(request.constraints), ensure_ascii=False)
    return (
        "[User Query]\n"
        f"{request.user_query}\n\n"
        "[Dialect]\n"
        f"{request.dialect}\n\n"
        "[Schema]\n"
        f"{schema_json}\n\n"
        "[Constraints]\n"
        f"{constraints_json}\n\n"
        "请按约定 JSON 返回。"
    )


def build_prompt_bundle(request: GenerateSQLRequest) -> Dict[str, str]:
    return {
        "system": SYSTEM_PROMPT,
        "developer": DEVELOPER_PROMPT,
        "user": build_user_prompt(request),
    }
