import json
import os
import re
from typing import Any, Dict, Optional, Tuple

from app.models import AnalysisLLMInfo, GenerateSQLSuccess

try:
    from openai import OpenAI  # type: ignore
except Exception:  # pragma: no cover
    OpenAI = None


def _model_dump(model):
    if hasattr(model, "model_dump"):
        return model.model_dump()  # type: ignore[attr-defined]
    return model.dict()


class LLMAnalyzer:
    def __init__(self):
        self.provider = "openai"
        self.model = "gpt-4.1-mini"
        self.api_key = ""
        self.base_url = ""
        self._refresh_runtime_config()

    def analyze(
        self,
        user_query: str,
        sql_result: GenerateSQLSuccess,
        schema_dict: Dict[str, Any],
        analysis_goal: str,
    ) -> Tuple[str, AnalysisLLMInfo]:
        self._refresh_runtime_config()
        # Fallback mode when provider/module/key is not available.
        if not self._llm_available():
            return self._fallback_analysis(user_query, sql_result), AnalysisLLMInfo(
                provider=self.provider,
                model=self.model,
                enabled=False,
                warning="LLM 未启用（缺少 API Key、openai 依赖或 provider 不受支持）",
            )

        try:
            prompt = self._build_prompt(user_query, sql_result, schema_dict, analysis_goal)
            client_kwargs = {"api_key": self.api_key}
            if self.base_url:
                client_kwargs["base_url"] = self.base_url
            client = OpenAI(**client_kwargs)
            completion = client.chat.completions.create(
                model=self.model,
                temperature=0.2,
                messages=[
                    {
                        "role": "system",
                        "content": "你是数据分析助手。基于给定SQL结果和风险信息，给出简洁、可执行的分析结论，不要编造数据。",
                    },
                    {"role": "user", "content": prompt},
                ],
            )
            text = completion.choices[0].message.content if completion.choices else ""
            if not text:
                text = self._fallback_analysis(user_query, sql_result)
            return text, AnalysisLLMInfo(
                provider=self.provider,
                model=self.model,
                enabled=True,
                warning="",
            )
        except Exception as e:
            fallback = self._fallback_analysis(user_query, sql_result)
            return fallback, AnalysisLLMInfo(
                provider=self.provider,
                model=self.model,
                enabled=False,
                warning=f"LLM 调用失败，已回退本地分析: {str(e)}",
            )

    def suggest_sql_fallback(
        self,
        user_query: str,
        schema_dict: Dict[str, Any],
        dialect: str,
        max_rows: int = 1000,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        self._refresh_runtime_config()
        if not self._llm_available():
            return None, "LLM 不可用，无法执行指标兜底识别"

        try:
            prompt = self._build_fallback_prompt(user_query, schema_dict, dialect, max_rows)
            client = self._new_client()
            completion = client.chat.completions.create(
                model=self.model,
                temperature=0.1,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "你是 SQL 指标识别助手。任务是当规则未识别指标时给出建议 SQL。"
                            "必须只返回 JSON，不要输出 markdown。严禁写操作 SQL。"
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
            )
            text = completion.choices[0].message.content if completion.choices else ""
            if not text:
                return None, "LLM 返回为空"

            parsed = self._extract_json_object(text)
            if not isinstance(parsed, dict):
                return None, "LLM 返回格式不可解析"

            suggested_sql = str(parsed.get("suggested_sql", "")).strip()
            if not suggested_sql:
                return None, "LLM 未给出建议 SQL"
            if re.search(r"\b(insert|update|delete|drop|truncate|alter|create)\b", suggested_sql.lower()):
                return None, "LLM 建议 SQL 含写操作，已拒绝"

            fallback = {
                "applied": False,
                "reason": "规则未识别指标，提供 LLM 建议 SQL（需人工确认）",
                "intent_summary": str(parsed.get("intent_summary", "")).strip() or "LLM 未提供意图摘要",
                "metric_name": str(parsed.get("metric_name", "")).strip() or "unknown_metric",
                "suggested_sql": suggested_sql,
                "assumptions": parsed.get("assumptions", []) if isinstance(parsed.get("assumptions", []), list) else [],
                "needs_confirmation": parsed.get("needs_confirmation", []) if isinstance(parsed.get("needs_confirmation", []), list) else [],
                "confidence": parsed.get("confidence", 0.5),
            }
            return fallback, ""
        except Exception as e:
            return None, f"LLM 指标兜底失败: {str(e)}"

    def _llm_available(self) -> bool:
        if self.provider not in {"openai", "kimi"}:
            return False
        if not self.api_key:
            return False
        if OpenAI is None:
            return False
        return True

    def _refresh_runtime_config(self) -> None:
        provider = os.getenv("LLM_PROVIDER", "openai").lower()
        self.base_url = ""

        if provider in {"kimi", "moonshot"}:
            self.provider = "kimi"
            self.model = os.getenv("LLM_MODEL", "moonshot-v1-8k")
            self.api_key = (
                os.getenv("KIMI_API_KEY", "")
                or os.getenv("MOONSHOT_API_KEY", "")
                or os.getenv("OPENAI_API_KEY", "")
            )
            self.base_url = (
                os.getenv("LLM_BASE_URL", "")
                or os.getenv("KIMI_BASE_URL", "")
                or os.getenv("MOONSHOT_BASE_URL", "")
                or "https://api.moonshot.cn/v1"
            )
            return

        self.provider = "openai"
        self.model = os.getenv("LLM_MODEL", "gpt-4.1-mini")
        self.api_key = os.getenv("OPENAI_API_KEY", "")
        self.base_url = os.getenv("LLM_BASE_URL", "") or os.getenv("OPENAI_BASE_URL", "")

    def _new_client(self):
        client_kwargs = {"api_key": self.api_key}
        if self.base_url:
            client_kwargs["base_url"] = self.base_url
        return OpenAI(**client_kwargs)

    def _build_prompt(
        self,
        user_query: str,
        sql_result: GenerateSQLSuccess,
        schema_dict: Dict[str, Any],
        analysis_goal: str,
    ) -> str:
        schema_summary = self._schema_summary(schema_dict)
        payload = {
            "query": user_query,
            "analysis_goal": analysis_goal,
            "intent_summary": sql_result.intent_summary,
            "main_sql": sql_result.sql.main_sql,
            "alternative_sql": sql_result.sql.alternative_sql,
            "metric_formula": _model_dump(sql_result.metric_formula) if sql_result.metric_formula else None,
            "security_review": _model_dump(sql_result.security_review),
            "confidence": sql_result.confidence,
            "assumptions": sql_result.assumptions,
            "warnings": sql_result.warnings,
            "followup_questions": sql_result.followup_questions,
            "schema_summary": schema_summary,
        }
        return (
            "请按以下结构输出:\n"
            "1) 业务意图\n"
            "2) SQL解读（关键表、关键过滤、口径）\n"
            "3) 风险与限制\n"
            "4) 下一步建议\n\n"
            f"输入:\n{json.dumps(payload, ensure_ascii=False)}"
        )

    def _build_fallback_prompt(
        self,
        user_query: str,
        schema_dict: Dict[str, Any],
        dialect: str,
        max_rows: int,
    ) -> str:
        schema_summary = self._schema_summary(schema_dict)
        payload = {
            "query": user_query,
            "dialect": dialect,
            "max_rows": max_rows,
            "schema_summary": schema_summary,
            "constraints": [
                "只允许 SELECT/CTE",
                "显式列名",
                "尽量加时间过滤和 LIMIT",
            ],
        }
        return (
            "请识别用户可能想要的指标，并给一个建议 SQL。\n"
            "返回 JSON 格式（必须严格是 JSON 对象）：\n"
            "{"
            "\"intent_summary\":\"...\","
            "\"metric_name\":\"...\","
            "\"suggested_sql\":\"...\","
            "\"assumptions\":[\"...\"],"
            "\"needs_confirmation\":[\"...\"],"
            "\"confidence\":0.0"
            "}\n"
            f"输入: {json.dumps(payload, ensure_ascii=False)}"
        )

    def _schema_summary(self, schema_dict: Dict[str, Any]) -> Dict[str, Any]:
        tables = schema_dict.get("tables", [])
        summary = []
        for t in tables[:8]:
            cols = [c.get("name", "") for c in t.get("columns", [])[:12]]
            summary.append({"table": t.get("name", ""), "columns": cols})
        return {"table_count": len(tables), "tables": summary}

    def _fallback_analysis(self, user_query: str, sql_result: GenerateSQLSuccess) -> str:
        parts = [
            f"业务问题: {user_query}",
            f"意图理解: {sql_result.intent_summary}",
            "SQL 主查询已生成，可直接用于只读分析。",
            f"安全审查: {sql_result.security_review.decision} (score={sql_result.security_review.risk_score})",
            f"置信度: {sql_result.confidence}",
        ]
        if sql_result.metric_formula:
            parts.append(
                "指标口径: "
                f"{sql_result.metric_formula.metric_name} = "
                f"{sql_result.metric_formula.numerator} / {sql_result.metric_formula.denominator}"
            )
        if sql_result.warnings:
            parts.append("风险提示: " + "；".join(sql_result.warnings))
        if sql_result.followup_questions:
            parts.append("建议确认: " + "；".join(sql_result.followup_questions))
        parts.append("下一步: 若需真实业务结论，请接入只读数据库执行该 SQL。")
        return "\n".join(parts)

    def _extract_json_object(self, text: str) -> Optional[Dict[str, Any]]:
        raw = text.strip()
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

        # Try fenced block
        fence_match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw, re.IGNORECASE)
        if fence_match:
            candidate = fence_match.group(1)
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass

        # Try first object slice
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end != -1 and end > start:
            candidate = raw[start:end + 1]
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                return None
        return None
