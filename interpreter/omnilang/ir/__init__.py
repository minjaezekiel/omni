"""OmniIR — Omni's typed, ownership-annotated SSA intermediate representation.

Phase D, D2. See `core.py` for the design and the reasoning behind it,
and `docs/decisions.md` ADR #31.
"""

from .build import IRBuilder
from .core import (
    VOID,
    Block,
    BlockArg,
    ClassLayout,
    EnumLayout,
    Const,
    FuncRef,
    Function,
    Global,
    GlobalRef,
    Inst,
    IRError,
    Module,
    Ownership,
    Param,
    Undef,
    Value,
    VoidType,
    is_managed,
    natural_ownership,
)
from .opcodes import OPCODES, OpcodeInfo, consumes_operand, result_ownership
from .printer import format_function, format_inst, format_module
from .verify import (
    VerificationError,
    compute_dominators,
    dominates,
    reachable_blocks,
    verify_function,
    verify_module,
)

__all__ = [
    "Block",
    "BlockArg",
    "ClassLayout",
    "EnumLayout",
    "Const",
    "FuncRef",
    "Function",
    "Global",
    "GlobalRef",
    "IRBuilder",
    "IRError",
    "Inst",
    "Module",
    "OPCODES",
    "OpcodeInfo",
    "Ownership",
    "Param",
    "Undef",
    "VOID",
    "Value",
    "VerificationError",
    "VoidType",
    "compute_dominators",
    "consumes_operand",
    "dominates",
    "format_function",
    "format_inst",
    "format_module",
    "is_managed",
    "natural_ownership",
    "reachable_blocks",
    "result_ownership",
    "verify_function",
    "verify_module",
]
