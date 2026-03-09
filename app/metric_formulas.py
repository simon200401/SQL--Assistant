import json
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Dict, List, Optional

from app.models import MetricFormula, UpsertMetricFormulaRequest


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _model_dump(model):
    if hasattr(model, "model_dump"):
        return model.model_dump()  # type: ignore[attr-defined]
    return model.dict()


DEFAULT_FORMULAS: List[MetricFormula] = [
    MetricFormula(
        metric_key="order_count",
        metric_name="订单数",
        description="统计下单订单总量",
        numerator="COUNT(order_id)",
        denominator="1",
        expression="COUNT(order_id)",
        unit="单",
        tags=["订单", "规模"],
        updated_at=_now_iso(),
    ),
    MetricFormula(
        metric_key="paid_order_count",
        metric_name="支付订单数",
        description="统计支付成功订单量",
        numerator="COUNT(DISTINCT order_id) WHERE status IN ('paid','success','completed')",
        denominator="1",
        expression="COUNT(DISTINCT order_id)",
        unit="单",
        tags=["支付", "订单"],
        updated_at=_now_iso(),
    ),
    MetricFormula(
        metric_key="order_user_count",
        metric_name="下单用户数",
        description="统计时间窗口内下单去重用户",
        numerator="COUNT(DISTINCT user_id)",
        denominator="1",
        expression="COUNT(DISTINCT user_id)",
        unit="人",
        tags=["用户", "下单"],
        updated_at=_now_iso(),
    ),
    MetricFormula(
        metric_key="active_user_count",
        metric_name="活跃用户数",
        description="统计行为事件中的去重活跃用户",
        numerator="COUNT(DISTINCT user_id)",
        denominator="1",
        expression="COUNT(DISTINCT user_id)",
        unit="人",
        tags=["用户", "活跃"],
        updated_at=_now_iso(),
    ),
    MetricFormula(
        metric_key="new_user_count",
        metric_name="新增用户数",
        description="统计注册新增用户",
        numerator="COUNT(DISTINCT user_id)",
        denominator="1",
        expression="COUNT(DISTINCT user_id)",
        unit="人",
        tags=["用户", "新增"],
        updated_at=_now_iso(),
    ),
    MetricFormula(
        metric_key="gmv",
        metric_name="GMV",
        description="统计支付成功订单金额求和",
        numerator="SUM(pay_amount) WHERE status IN ('paid','success','completed')",
        denominator="1",
        expression="SUM(pay_amount)",
        unit="元",
        tags=["交易额", "收入"],
        updated_at=_now_iso(),
    ),
    MetricFormula(
        metric_key="avg_order_amount",
        metric_name="客单价",
        description="支付订单平均金额",
        numerator="SUM(pay_amount) WHERE status IN ('paid','success','completed')",
        denominator="COUNT(DISTINCT order_id) WHERE status IN ('paid','success','completed')",
        expression="SUM(pay_amount)/COUNT(DISTINCT order_id)",
        unit="元/单",
        tags=["支付", "均值"],
        updated_at=_now_iso(),
    ),
    MetricFormula(
        metric_key="repeat_purchase_user_count",
        metric_name="复购用户数",
        description="统计订单数>1的去重用户",
        numerator="COUNT(DISTINCT user_id WHERE user_order_count>1)",
        denominator="1",
        expression="COUNT(DISTINCT repeat_user_id)",
        unit="人",
        tags=["复购", "用户"],
        updated_at=_now_iso(),
    ),
    MetricFormula(
        metric_key="pay_rate",
        metric_name="支付转化率",
        description="下单到支付的转化率",
        numerator="COUNT(DISTINCT paid_order_id)",
        denominator="COUNT(DISTINCT order_id)",
        expression="COUNT(DISTINCT paid_order_id)/COUNT(DISTINCT order_id)",
        unit="%",
        tags=["转化", "支付"],
        updated_at=_now_iso(),
    ),
]


class MetricFormulaStore:
    def __init__(self, file_path: Path):
        self.file_path = file_path
        self._lock = Lock()
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self._bootstrap_if_missing()

    def _bootstrap_if_missing(self) -> None:
        if not self.file_path.exists():
            self._write({f.metric_key: f for f in DEFAULT_FORMULAS})
            return

        records = self._read()
        updated = False
        for item in DEFAULT_FORMULAS:
            if item.metric_key not in records:
                records[item.metric_key] = item
                updated = True
        if updated:
            self._write(records)

    def _read(self) -> Dict[str, MetricFormula]:
        with self._lock:
            if not self.file_path.exists():
                return {}
            with self.file_path.open("r", encoding="utf-8") as f:
                raw = json.load(f)
        output: Dict[str, MetricFormula] = {}
        for key, value in raw.items():
            if hasattr(MetricFormula, "model_validate"):
                output[key] = MetricFormula.model_validate(value)  # type: ignore[attr-defined]
            else:
                output[key] = MetricFormula.parse_obj(value)
        return output

    def _write(self, records: Dict[str, MetricFormula]) -> None:
        with self._lock:
            payload = {k: _model_dump(v) for k, v in sorted(records.items(), key=lambda x: x[0])}
            with self.file_path.open("w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)

    def list(self) -> List[MetricFormula]:
        return sorted(self._read().values(), key=lambda x: x.metric_key)

    def get(self, metric_key: str) -> Optional[MetricFormula]:
        return self._read().get(metric_key)

    def upsert(self, payload: UpsertMetricFormulaRequest) -> MetricFormula:
        records = self._read()
        formula = MetricFormula(
            metric_key=payload.metric_key,
            metric_name=payload.metric_name,
            description=payload.description,
            numerator=payload.numerator,
            denominator=payload.denominator,
            expression=payload.expression,
            unit=payload.unit,
            tags=payload.tags,
            updated_at=_now_iso(),
        )
        records[payload.metric_key] = formula
        self._write(records)
        return formula

    def delete(self, metric_key: str) -> bool:
        records = self._read()
        if metric_key not in records:
            return False
        del records[metric_key]
        self._write(records)
        return True
