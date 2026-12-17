"""Errors that can be reported without exposing browser URLs or credentials."""


class ToolError(Exception):
    def __init__(self, code: str, message: str, *, action: str | None = None, details: dict | None = None):
        clean_code = (code or "UNKNOWN_ERROR").strip() or "UNKNOWN_ERROR"
        clean_message = str(message).strip() if message is not None else ""
        if not clean_message:
            clean_message = f"{clean_code} error."
        super().__init__(clean_message)
        self.code = clean_code
        self.action = action
        self.details = details
