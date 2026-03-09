import json
from pathlib import Path
from threading import Lock

from app.models import SecurityPolicy, SecurityRulePolicy


def _model_dump(model):
    if hasattr(model, "model_dump"):
        return model.model_dump()  # type: ignore[attr-defined]
    return model.dict()


def default_security_policy() -> SecurityPolicy:
    return SecurityPolicy(
        policy_version="1.0.0",
        pass_threshold=90,
        warn_threshold=70,
        max_join_count=5,
        pii_keywords=["phone", "mobile", "email", "id_card", "bank_card", "password", "身份证", "手机号"],
        sensitive_field_names=[],
        big_table_keywords=["order", "orders", "event", "events", "log", "logs", "track", "tracks", "click_logs"],
        block_on_high_violation_in_safe_mode=True,
        rules={
            "read_only": SecurityRulePolicy(enabled=True, severity="high", penalty=60),
            "single_statement": SecurityRulePolicy(enabled=True, severity="high", penalty=45),
            "no_select_star": SecurityRulePolicy(enabled=True, severity="medium", penalty=20),
            "limit_required": SecurityRulePolicy(enabled=True, severity="medium", penalty=18),
            "join_condition": SecurityRulePolicy(enabled=True, severity="high", penalty=55),
            "join_count": SecurityRulePolicy(enabled=True, severity="medium", penalty=12),
            "pii_scan": SecurityRulePolicy(enabled=True, severity="high", penalty=35),
            "big_table_where": SecurityRulePolicy(enabled=True, severity="medium", penalty=15),
        },
    )


class SecurityPolicyStore:
    def __init__(self, file_path: Path):
        self.file_path = file_path
        self._lock = Lock()
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self._bootstrap_if_missing()

    def _bootstrap_if_missing(self) -> None:
        if not self.file_path.exists():
            self.save(default_security_policy())
            return

        policy = self.get()
        if policy is None:
            self.save(default_security_policy())

    def get(self) -> SecurityPolicy:
        with self._lock:
            if not self.file_path.exists():
                return default_security_policy()
            with self.file_path.open("r", encoding="utf-8") as f:
                raw = json.load(f)

        if hasattr(SecurityPolicy, "model_validate"):
            return SecurityPolicy.model_validate(raw)  # type: ignore[attr-defined]
        return SecurityPolicy.parse_obj(raw)

    def save(self, policy: SecurityPolicy) -> SecurityPolicy:
        self._validate_thresholds(policy)
        with self._lock:
            with self.file_path.open("w", encoding="utf-8") as f:
                json.dump(_model_dump(policy), f, ensure_ascii=False, indent=2)
        return policy

    def reset(self) -> SecurityPolicy:
        policy = default_security_policy()
        return self.save(policy)

    def _validate_thresholds(self, policy: SecurityPolicy) -> None:
        if not (0 <= policy.warn_threshold <= policy.pass_threshold <= 100):
            raise ValueError("threshold invalid: require 0 <= warn_threshold <= pass_threshold <= 100")
        if policy.max_join_count < 0:
            raise ValueError("max_join_count must >= 0")
