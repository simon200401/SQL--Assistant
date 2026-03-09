from typing import List, Optional


class SQLAgentError(Exception):
    def __init__(self, code: str, message: str, required_fields_hint: Optional[List[str]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.required_fields_hint = required_fields_hint or []
