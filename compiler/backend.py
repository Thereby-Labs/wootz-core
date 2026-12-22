"""Generate C11 exclusively from verified Wootz IR."""
from .ir import Expr, Function, verify

C_TYPE = {"u64": "uint64_t", "bool": "_Bool"}


def _expr(node: Expr) -> str:
    if node.op == "param":
        return f"p{node.value}"
    if node.op == "local":
        return f"v{node.value}"
    if node.op == "call":
        args = ", ".join(_expr(arg) for arg in node.args)
        return f"local_{node.value}({args})"
    if node.op == "literal":
        return (f"UINT64_C({node.value})" if node.ty == "u64"
                else "1" if node.value else "0")
    left = _expr(node.args[0])
    if node.op == "!":
        return f"(!{left})"
    right = _expr(node.args[1])
    if node.op == "if":
        return f"({left} ? {right} : {_expr(node.args[2])})"
    if node.ty == "u64":
        # The unsigned operation is reduced after EACH step, including before
        # comparison on implementations with wider unsigned arithmetic.
        return f"((uint64_t)((uintmax_t){left} {node.op} (uintmax_t){right}))"
    # Preserve the conditional evaluation of && and ||.
    return f"({left} {node.op} {right})"


def _prototype(fn: Function, prefix: str = "wz_") -> str:
    params = ", ".join(f"{C_TYPE[p.ty]} p{i}" for i, p in enumerate(fn.params))
    return f"{C_TYPE[fn.result]} {prefix}{fn.name}({params or 'void'})"


def emit_header(functions: tuple[Function, ...]) -> str:
    verify(functions)
    return "#include <stdint.h>\n" + "".join(_prototype(fn) + ";\n" for fn in functions)


def _calls(expr: Expr):
    if expr.op == "call":
        yield expr.value
    for arg in expr.args:
        yield from _calls(arg)


def emit_c(functions: tuple[Function, ...]) -> str:
    verify(functions)
    lines = ["#include <stdint.h>"]
    called = {name for fn in functions
              for expr in (fn.body, *(b.init for b in fn.bindings))
              for name in _calls(expr)}
    for fn in functions:
        # Keep calls inside the verified module even with other global DSOs.
        if fn.name in called:
            lines.append("static " + _prototype(fn, "local_") + " {")
        else:
            lines.append(_prototype(fn) + " {")
        # Legal unused parameters keep their position in the public ABI.
        lines.extend(f"    (void)p{i};" for i in range(len(fn.params)))
        for i, binding in enumerate(fn.bindings):
            lines.append(f"    const {C_TYPE[binding.ty]} v{i} = {_expr(binding.init)};")
            lines.append(f"    (void)v{i};")
        lines.append(f"    return {_expr(fn.body)};")
        lines.append("}")
        if fn.name in called:
            args = ", ".join(f"p{i}" for i in range(len(fn.params)))
            lines.append(_prototype(fn) + " {")
            lines.append(f"    return local_{fn.name}({args});")
            lines.append("}")
    return "\n".join(lines) + "\n"
