from __future__ import annotations


class OmniError(Exception):
    """Base class for all Omni compiler/interpreter diagnostics.

    Kept as a simple message+line+column exception through M1-M5; grows into
    a structured Diagnostic (span, severity, related-info) at M6 so it can
    back a future LSP without reworking every call site.
    """

    def __init__(self, message: str, line: int, column: int, source_line: str = ""):
        self.message = message
        self.line = line
        self.column = column
        self.source_line = source_line
        super().__init__(self.render())

    def render(self) -> str:
        header = f"error: {self.message}"
        location = f"  --> line {self.line}, column {self.column}"
        if not self.source_line:
            return f"{header}\n{location}"
        pointer = " " * (self.column - 1) + "^"
        return f"{header}\n{location}\n{self.source_line}\n{pointer}"


class LexError(OmniError):
    pass


class ParseError(OmniError):
    pass


class OmniTypeError(OmniError):
    pass


class OmniRuntimeError(Exception):
    """Runtime evaluation errors (M3+).

    Not yet wired to source spans — AST nodes don't carry position info
    until M6's structured Diagnostic overhaul reaches the interpreter too.
    """

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)

    def __str__(self) -> str:
        return f"error: {self.message}"
