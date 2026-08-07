"""A readable textual form for OmniIR.

This is not a debugging convenience bolted on afterwards — it is the
reason the rest of Phase D is testable. An optimisation that claims to
remove a retain is a claim about the IR, and the honest way to test it is
to assert on the IR, the way LLVM's own `.ll` tests do. Without a printed
form, "did D3 elide this `dup`?" can only be answered by running the
program and watching a counter, which conflates the optimisation with
every other thing that changed.

Values print as `%name` where a name was recorded and `%3` otherwise,
numbered per function. Ownership is printed on every managed value,
because it is the property most likely to be wrong and the least likely
to be noticed:

    %p = class_new @Point(%x, %y) : Point [owned]
    %q = field_load %p, "origin" : Point [borrowed]
    dup %q
    drop %p
"""

from __future__ import annotations

from .core import (
    Block,
    BlockArg,
    Const,
    FuncRef,
    Function,
    GlobalRef,
    Inst,
    Module,
    Ownership,
    Param,
    Undef,
    Value,
    VoidType,
)
from .opcodes import OPCODES


class _Names:
    """Assigns a stable printed name to every value in one function."""

    def __init__(self) -> None:
        self._names: dict[int, str] = {}
        self._next = 0

    def of(self, value: Value) -> str:
        if isinstance(value, Const):
            return _const_text(value)
        if isinstance(value, GlobalRef):
            return f"@{value.global_name}"
        if isinstance(value, FuncRef):
            return f"@{value.func_name}"
        if isinstance(value, Undef):
            return "undef"
        key = id(value)
        if key not in self._names:
            if value.name:
                # Suffix on collision rather than trusting the front end
                # to have made source names unique — two different
                # scopes' `x` are two SSA values and must print apart.
                base = value.name
                candidate, n = base, 1
                taken = set(self._names.values())
                while f"%{candidate}" in taken:
                    candidate, n = f"{base}.{n}", n + 1
                self._names[key] = f"%{candidate}"
            else:
                self._names[key] = f"%{self._next}"
                self._next += 1
        return self._names[key]


def _const_text(const: Const) -> str:
    value = const.value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    if value is None:
        return "nil"
    return str(value)


def _ownership_suffix(value: Value) -> str:
    ownership = value.ownership
    if ownership is Ownership.TRIVIAL:
        return ""
    return f" [{ownership}]"


def format_inst(inst: Inst, names: _Names) -> str:
    info = OPCODES[inst.op]
    parts: list[str] = []

    if not isinstance(inst.type, VoidType) and info.ownership != "void":
        parts.append(f"{names.of(inst)} = ")
    parts.append(inst.op)

    operand_texts = [names.of(o) for o in inst.operands]

    if inst.op == "switch":
        targets: tuple[Block, ...] = inst.attrs["targets"]
        cases = inst.attrs["cases"]
        arms = ", ".join(
            f"{value} => ^{block.label}" for value, block in zip(cases, targets[1:])
        )
        parts.append(f" {operand_texts[0]} [{arms}] else ^{targets[0].label}")
    elif inst.op in ("br", "cond_br"):
        targets: tuple[Block, ...] = inst.attrs["targets"]
        if inst.op == "br":
            args = ", ".join(operand_texts)
            parts.append(f" ^{targets[0].label}" + (f"({args})" if args else ""))
        else:
            then_argc = inst.attrs["then_argc"]
            cond = operand_texts[0]
            then_args = ", ".join(operand_texts[1 : 1 + then_argc])
            else_args = ", ".join(operand_texts[1 + then_argc :])
            parts.append(
                f" {cond}, ^{targets[0].label}" + (f"({then_args})" if then_args else "")
            )
            parts.append(
                f", ^{targets[1].label}" + (f"({else_args})" if else_args else "")
            )
    else:
        attr_texts = [
            f'{key}={_attr_text(inst.attrs[key])}'
            for key in info.attrs
            if key in inst.attrs and key != "targets"
        ]
        head = " " + ", ".join(operand_texts) if operand_texts else ""
        tail = f" {{{', '.join(attr_texts)}}}" if attr_texts else ""
        parts.append(head + tail)

    if not isinstance(inst.type, VoidType) and info.ownership != "void":
        parts.append(f" : {inst.type}{_ownership_suffix(inst)}")
    return "".join(parts)


def _attr_text(value: object) -> str:
    if isinstance(value, str):
        return f'"{value}"'
    return str(value)


def format_function(function: Function) -> str:
    names = _Names()
    for param in function.params:
        names.of(param)

    params = ", ".join(
        f"{names.of(p)}: {p.type}{_ownership_suffix(p)}" for p in function.params
    )
    lines = [f"func @{function.name}({params}) -> {function.return_type} {{"]

    for block in function.blocks:
        if block.args:
            args = ", ".join(
                f"{names.of(a)}: {a.type}{_ownership_suffix(a)}" for a in block.args
            )
            lines.append(f"  ^{block.label}({args}):")
        else:
            lines.append(f"  ^{block.label}:")
        for inst in block.instructions:
            lines.append(f"    {format_inst(inst, names)}")
    lines.append("}")
    return "\n".join(lines)


def format_module(module: Module) -> str:
    lines = [f"; module {module.name}"]

    for layout in module.classes.values():
        fields = ", ".join(f"{name}: {type_}" for name, type_ in layout.fields)
        lines.append(f"class @{layout.name} {{{fields}}}")

    for global_ in module.globals.values():
        keyword = "var" if global_.mutable else "let"
        initializer = "" if global_.initializer is None else f" = {global_.initializer}"
        lines.append(f"{keyword} @{global_.name}: {global_.type}{initializer}")

    if module.classes or module.globals:
        lines.append("")

    for function in module.functions.values():
        lines.append(format_function(function))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
