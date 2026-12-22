"""Small, verified views for tools that do not need implementation bodies."""
import json

from . import block_check
from .arith22 import contract_text
from .blocks import ARITHMETIC_OVERFLOW, Node, origin_text
from .model import Diagnostic


def compact(error: Diagnostic) -> str:
    """One JSON array per error. Keep source identity and both endpoints."""
    p = error.span
    fields = [error.code, p.path, p.line, p.column, p.end_line, p.end_column, error.message]
    if error.origin is not None and error.use is not None:
        fields.append({name: [s.path, s.line, s.column, s.end_line, s.end_column]
                       for name, s in (("origin", error.origin), ("use", error.use))})
    return json.dumps(fields, separators=(",", ":"), ensure_ascii=True)


def emit_api(modules: tuple[Node, ...], *, only: set[str] | None = None) -> str:
    """List signatures, their struct layouts, and declarations in the selected modules."""
    if modules and not isinstance(modules[0], Node):
        raise Diagnostic("E_API", "API view requires module syntax", modules[0].span)
    block_check.verify(modules)
    if only is not None and (not only or "" in only):
        raise Diagnostic("E_API", "expected nonempty export names", modules[0].span)
    lines = []
    overflow = block_check.try_users(modules, lambda call: call.kind == "arith")
    selected = set()
    for module in modules:
        exports = {item.value: item for item in module.args
                   if item.kind == "fn" and block_check.exported(item)
                   and (only is None or item.value in only)}
        if only is not None and not exports:
            continue
        selected.update(exports)
        mode = " checked" if module.kind == "checked_module" else ""
        lines.append(f"module {module.value}{mode}")
        if any(f"{module.value}::{name}" in overflow for name in exports):
            lines.append(f"reserved arithmetic_overflow={ARITHMETIC_OVERFLOW}")
        types = {fn.ty for fn in exports.values()}
        types.update(param.ty for fn in exports.values() for param in fn.args[1].args)
        for decl in reversed(block_check.layout_order(module)):
            if decl.kind == "struct" and decl.value in types:
                types.update(f.ty for f in decl.args)
        for item in module.args:
            if item.kind == "error":
                lines.append(f"error {item.value}={item.args[0].value}")
            elif item.kind == "enum" and item.value in types:
                cases = ",".join(v.value + (f"({v.ty})" if v.ty else "") for v in item.args)
                lines.append(f"local enum {item.value}{{{cases}}}")
            elif item.kind == "struct" and item.value in types:
                fields = ",".join(f"{field.value}:{field.ty}" for field in item.args)
                lines.append(f"local struct {item.value}{{{fields}}}")
            elif item.kind == "fn" and item.value in exports:
                params = ",".join(f"{param.value}:{param.ty}" for param in item.args[1].args)
                effect = " throws" if block_check.throws(item) else ""
                lines.append(f"export fn {item.value}({params})->{item.ty}{origin_text(item)}"
                             f"{effect}{contract_text(item)}")
    if only is not None and (unknown := only - selected):
        raise Diagnostic("E_API", f"unknown exports: {', '.join(sorted(unknown))}", modules[0].span)
    return "\n".join(lines) + "\n"
