"""Stable, sanitized file failures shared between the worker pipe and HTTP result."""
from __future__ import annotations


# stage, retryable, legacy error class, public diagnostic
_FAILURES = {
    "INPUT_INVALID": ("input", False, "ValueError", "Input document is invalid"),
    "LIMIT_EXCEEDED": ("limit", False, "ValueError", "Document result exceeded the configured size limit"),
    "CONVERSION_FAILED": ("conversion", True, "RuntimeError", "Document conversion failed"),
    "STORAGE_FAILED": ("storage", True, "RuntimeError", "Document resource upload or verification failed"),
    "RESOURCE_INTEGRITY_FAILED": ("storage", False, "RuntimeError", "Document resource integrity check failed"),
    "WORKER_TIMEOUT": ("worker", True, "TimeoutError", "Document chunk exceeded the CPU worker timeout"),
    "IO_FAILED": ("conversion", True, "OSError", "Document conversion I/O failed"),
}
_PREFIX = "DOCUMENT_EXTRACTION_"


class ResourceIdentityError(ValueError):
    """An immutable resource identity or byte mismatch at the storage boundary."""


class FileFailure(RuntimeError):
    def __init__(self, kind, message=None):
        self.kind = kind
        self.stage, self.retryable, self.legacy_error, diagnostic = _FAILURES[kind]
        self.code = _PREFIX + kind
        super().__init__(message or diagnostic)

    def wire(self):
        return {"error": self.legacy_error, "code": self.code, "stage": self.stage,
                "retryable": self.retryable, "message": str(self)}

    def as_error(self, index):
        return {"input_index": index, **self.wire()}

    @classmethod
    def from_worker(cls, message):
        code = message.get("code")
        kind = code.removeprefix(_PREFIX) if isinstance(code, str) and code.startswith(_PREFIX) else None
        if kind in _FAILURES:
            failure = cls(kind)
            if message.get("stage") == failure.stage and message.get("retryable") is failure.retryable:
                return failure
        return cls("CONVERSION_FAILED")


def conversion_failure(error):
    if isinstance(error, FileFailure):
        return error
    if isinstance(error, TimeoutError):
        return FileFailure("WORKER_TIMEOUT")
    if isinstance(error, OSError):
        return FileFailure("IO_FAILED")
    # A library ValueError does not establish that the user's input is invalid.
    return FileFailure("CONVERSION_FAILED")
