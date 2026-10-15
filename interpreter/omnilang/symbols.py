"""A file's declarations, for an editor's outline and go-to-symbol.

Built from the parser's own AST rather than from a regex over the text,
which is the whole reason this lives in the compiler instead of in the
editor extension: a `def` inside a string literal is not a symbol, a
method is nested under its class because the AST says so, and a name
that the grammar does not actually bind never appears. An extension
scanning text with a regex gets all three wrong, and gets them wrong
silently.

`SymbolKind` values are LSP's own numbers, so the output needs no
translation on the way to an editor.
"""

from __future__ import annotations

from . import ast_nodes as ast

#: LSP `SymbolKind`. Only the ones Omni can declare.
_FUNCTION = 12
_VARIABLE = 13
_CONSTANT = 14
_CLASS = 5
_METHOD = 6
_INTERFACE = 11
_ENUM = 10
_ENUM_MEMBER = 22
_FIELD = 8


def document_symbols(
    program: ast.Program, positions: dict[int, tuple[int, int]]
) -> list[dict]:
    """The file's declarations, nested, in source order."""
    out: list[dict] = []
    for stmt in program.statements:
        symbol = _symbol(stmt, positions)
        if symbol is not None:
            out.append(symbol)
    out.sort(key=lambda s: (s["line"], s["column"]))
    return out


def _symbol(stmt: ast.Stmt, positions: dict[int, tuple[int, int]]) -> dict | None:
    line, column = positions.get(id(stmt), (1, 1))

    if isinstance(stmt, ast.FunctionDecl):
        return _make(stmt.name, _FUNCTION, line, column, _signature(stmt))
    if isinstance(stmt, ast.ExternFunctionDecl):
        return _make(stmt.name, _FUNCTION, line, column, "extern")
    if isinstance(stmt, ast.LetStmt):
        # A `let` is a constant in the sense that matters to a reader:
        # it cannot be reassigned. Distinguishing it from `var` in the
        # outline is free and is information.
        return _make(stmt.name, _CONSTANT, line, column, "let")
    if isinstance(stmt, ast.VarStmt):
        return _make(stmt.name, _VARIABLE, line, column, "var")
    if isinstance(stmt, ast.ClassDecl):
        children = [
            _make(f.name, _FIELD, *positions.get(id(stmt), (line, column)), "field")
            for f in stmt.fields
        ]
        children += [
            _make(
                m.name,
                _METHOD,
                *positions.get(id(m), (line, column)),
                _signature(m),
            )
            for m in stmt.methods
        ]
        detail = f": {stmt.trait_name}" if stmt.trait_name else ""
        return _make(stmt.name, _CLASS, line, column, f"class{detail}", children)
    if isinstance(stmt, ast.TraitDecl):
        children = [
            _make(m.name, _METHOD, *positions.get(id(m), (line, column)), _signature(m))
            for m in stmt.methods
        ]
        return _make(stmt.name, _INTERFACE, line, column, "trait", children)
    if isinstance(stmt, ast.EnumDecl):
        children = [
            _make(v.name, _ENUM_MEMBER, line, column, "variant") for v in stmt.variants
        ]
        return _make(stmt.name, _ENUM, line, column, "enum", children)
    return None


def _make(
    name: str,
    kind: int,
    line: int,
    column: int,
    detail: str = "",
    children: "list[dict] | None" = None,
) -> dict:
    symbol = {
        "name": name,
        "kind": kind,
        "line": line,
        "column": column,
        "detail": detail,
    }
    if children:
        symbol["children"] = children
    return symbol


def _signature(decl: ast.FunctionDecl) -> str:
    """`(Int, String) -> Bool`, for the detail an outline shows beside a
    name. Rendered from the annotations as written rather than from the
    checker's resolved types, because this has to work on a file that
    does not type-check — which is most of the time an editor asks."""
    params = ", ".join(
        f"{p.name}: {_type_text(p.type_annotation)}" if p.type_annotation else p.name
        for p in decl.params
    )
    returns = f" -> {_type_text(decl.return_type)}" if decl.return_type else ""
    prefix = "async " if decl.is_async else ""
    if decl.private:
        prefix = "private " + prefix
    return f"{prefix}({params}){returns}"


def _type_text(node) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.FunctionTypeExpr):
        return f"({', '.join(_type_text(p) for p in node.params)}) -> {_type_text(node.ret)}"
    if getattr(node, "args", ()):
        return f"{node.name}<{', '.join(_type_text(a) for a in node.args)}>"
    return node.name
