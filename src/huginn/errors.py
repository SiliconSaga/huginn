"""The one error type every layer raises, with the stable codes callers see."""

STATUS = {
    "bad_request": 400,
    "unauthenticated": 401,
    "denied": 403,
    "not_found": 404,
    "ambiguous": 409,
    "too_large": 413,
    "source_error": 502,
    "adapter_unavailable": 503,
    "timeout": 504,
}


class HuginnError(Exception):
    def __init__(self, code: str, message: str):
        if code not in STATUS:
            raise ValueError(f"unknown error code: {code}")
        super().__init__(message)
        self.code = code
        self.message = message

    @property
    def status(self) -> int:
        return STATUS[self.code]

    def to_json(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}
