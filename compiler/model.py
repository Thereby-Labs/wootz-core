"""Common source locations and single-error diagnostics."""
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Span:
    path: str
    start: int
    end: int
    line: int
    column: int
    end_line: int
    end_column: int

    @classmethod
    def origin(cls, path: str) -> "Span":
        return cls(path, 0, 0, 1, 1, 1, 1)


class Diagnostic(ValueError):
    def __init__(self, code: str, message: str, span: Span, *,
                 origin: Span | None = None, use: Span | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.span = span
        self.origin = origin
        self.use = use

    def to_dict(self) -> dict:
        data = {"code": self.code, "message": self.message, "span": asdict(self.span)}
        if self.origin is not None and self.use is not None:
            data.update(origin=asdict(self.origin), use=asdict(self.use))
        return data

    def __str__(self) -> str:
        pos = self.span
        return f"{pos.path}:{pos.line}:{pos.column}: {self.code}: {self.message}"
