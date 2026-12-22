"""C11 generation for verified, structured Wootz modules."""
from hashlib import sha256
from itertools import count

from .arith22 import (CHECKED, LIMITS, OPERATORS, contract_ranges, contract_text,
                      fits, interval, mathematical)
from .block_check import exported, has_mutable_views, has_word_storage, layout_order, throws, try_users, verify
from .blocks import (ARITHMETIC_OVERFLOW, BUFFERS, HEAP_LIMIT, HEAP_TOO_LARGE,
                     HEAP_UNAVAILABLE, MUT_VIEWS, READ_VIEWS, VIEWS, Node, element, origin_text)
from .stride69 import proven_reads


_SCALARS = {"u8": "uint8_t", "u32": "uint32_t", "u64": "uint64_t",
            "i64": "int64_t", "bool": "_Bool"}

# Never convert an out-of-range unsigned value directly to int64_t. Both
# casts below are representable, including for the INT64_MIN bit pattern.
_HELPERS = {
    # Function parameters evaluate both operands once, even for divisor zero.
    "is_divisible": """static inline _Bool wootz_is_divisible(uint64_t n, uint64_t divisor) {
    return divisor != 0 && n % divisor == 0;
}""",
    # Descriptors live on the C stack, bytes live on the heap. Each call
    # unwinds only its own descriptors. Its caller lends the remaining budget.
    "heap": """typedef struct wootz_buffer {
    uint8_t *data;
    uint64_t len;
    struct wootz_buffer *prev;
} wootz_buffer;
typedef struct { uint64_t remaining; wootz_buffer *top; } wootz_heap;
static inline uint32_t wootz_alloc(wootz_heap *heap, uint64_t n, wootz_buffer *out) {
    if (n > heap->remaining || n > SIZE_MAX || n > PTRDIFF_MAX)
        return UINT32_C(%d);
    uint8_t *data = n ? calloc((size_t)n, sizeof(uint8_t)) : NULL;
    if (n && !data) return UINT32_C(%d);
    *out = (wootz_buffer){data, n, heap->top};
    heap->top = out;
    heap->remaining -= n;
    return 0;
}
static inline uint32_t wootz_release(wootz_heap *heap, wootz_buffer *mark, uint32_t status) {
    while (heap->top != mark) {
        wootz_buffer *b = heap->top;
        heap->top = b->prev;
        heap->remaining += b->len;
        if (b->data) free(b->data);
    }
    return status;
}""" % (HEAP_TOO_LARGE, HEAP_UNAVAILABLE),
    "heap_move": """static inline void wootz_heap_move(wootz_heap *heap, wootz_buffer *src,
                                   wootz_buffer *dst) {
    *dst = (wootz_buffer){src->data, src->len, heap->top};
    heap->top = dst;
    src->data = NULL;
    src->len = 0;
}""",
    "signed": """static inline int64_t wootz_signed(uint64_t bits) {
    if (bits <= INT64_MAX) return (int64_t)bits;
    return -INT64_C(1) - (int64_t)(UINT64_MAX - bits);
}""",
    "heap_u32": """static inline uint32_t wootz_alloc_u32(wootz_heap *heap, uint64_t n, wootz_buffer *out) {
    if (n > heap->remaining / sizeof(uint32_t)) return UINT32_C(%d);
    return wootz_alloc(heap, n * sizeof(uint32_t), out);
}""" % HEAP_TOO_LARGE,
}


def _suffix(ty: str) -> str:
    return "_u32" if element(ty) == "u32" else ""


def _view_helpers(ty):
    suffix, scalar = _suffix(ty), _SCALARS[ty]
    view, mut = "wz_slice" + suffix, "wootz_mut_slice" + suffix
    return {
        "read" + suffix: f"""static inline {scalar} wootz_read{suffix}({view} src, uint64_t i) {{
    if (i >= src.len) abort();
    return src.data[i];
}}""",
        "write" + suffix: f"""static inline void wootz_write{suffix}({scalar} *dst, uint64_t len, uint64_t i, {scalar} value) {{
    if (i >= len) abort();
    dst[i] = value;
}}""",
        "lend" + suffix: f"""static inline {mut} wootz_lend{suffix}({scalar} *data, uint64_t len, uint64_t lo, uint64_t hi) {{
    if (lo > hi || hi > len) abort();
    if (lo != 0) data += lo;
    return ({mut}){{data, hi - lo}};
}}""",
        "slice" + suffix: f"""static inline {view} wootz_slice{suffix}({view} src, uint64_t lo, uint64_t hi) {{
    if (lo > hi || hi > src.len) abort();
    if (lo != 0) src.data += lo;
    src.len = hi - lo;
    return src;
}}""",
    }


for _element in ("u8", "u32"):
    _HELPERS.update(_view_helpers(_element))


def _checked_helper(name: str, op: str, ty: str, propagate: bool) -> str:
    ctype = _SCALARS[ty]
    if ty == "i64":
        # Check before signed arithmetic. Each division has a nonzero
        # denominator and INT64_MIN is divided only by positive values.
        check = {
            "+": "(b > 0 && a > INT64_MAX - b) || (b < 0 && a < INT64_MIN - b)",
            "-": "(b > 0 && a < INT64_MIN + b) || (b < 0 && a > INT64_MAX + b)",
            "*": """(a > 0 && (b > INT64_MAX / a || b < INT64_MIN / a)) ||
        (a < 0 && b > 0 && a < INT64_MIN / b) ||
        (a < 0 && b < 0 && b < INT64_MAX / a)""",
        }[op]
        result = f"a {op} b"
    else:
        limit = f"(uintmax_t)UINT{ty[1:]}_MAX"
        check = {"+": f"a > {limit} - b", "-": "a < b",
                 "*": f"b != 0 && a > {limit} / b"}[op]
        result = f"(uintmax_t)a {op} (uintmax_t)b"
    if propagate:
        return f"""static inline uint32_t wootz_try_{name}_{ty}({ctype} a, {ctype} b, {ctype} *out) {{
    if ({check}) return UINT32_C({ARITHMETIC_OVERFLOW});
    *out = ({ctype})({result});
    return 0;
}}"""
    return f"""static inline {ctype} wootz_{name}_{ty}({ctype} a, {ctype} b) {{
    if ({check}) abort();
    return ({ctype})({result});
}}"""


_HELPERS.update({f"{prefix}{name}_{ty}": _checked_helper(name, op, ty, bool(prefix))
                 for op, name in CHECKED.items() for ty in LIMITS for prefix in ("", "try_")})


def _ctype(module: str, ty: str) -> str:
    if ty in READ_VIEWS:
        return "wz_slice" + _suffix(ty)
    if ty in MUT_VIEWS:
        return "wootz_mut_slice" + _suffix(ty)
    return _SCALARS.get(ty, f"wz_{module}_{ty}")


def _types(modules: tuple[Node, ...], *, public=False) -> str:
    # The driver may pre-include the header when compiling this same unit.
    # A different layout under the same name must still cause a C diagnostic.
    definitions = ["typedef struct wz_slice { const uint8_t *data; uint64_t len; } wz_slice;"]
    typed = any(map(has_word_storage, modules))
    if typed:
        definitions.append("typedef struct wz_slice_u32 { const uint32_t *data; uint64_t len; } wz_slice_u32;")
    if not public and any(map(has_mutable_views, modules)):
        definitions.append("typedef struct { uint8_t *data; uint64_t len; } wootz_mut_slice;")
        if typed:
            definitions.append("typedef struct { uint32_t *data; uint64_t len; } wootz_mut_slice_u32;")
    for module in modules:
        for struct in layout_order(module):
            if struct.kind == "enum":
                name = _ctype(module.value, struct.value)
                fields = [f"    {_ctype(module.value, v.ty)} v_{v.value};"
                          for v in struct.args if v.ty]
                tags = ", ".join(f"{i}={v.value}" for i, v in enumerate(struct.args))
                definitions.append("\n".join([f"typedef struct {name} {{",
                                              f"    uint8_t tag; /* {tags} */",
                                              *fields, f"}} {name};"]))
            if struct.kind == "struct":
                name = _ctype(module.value, struct.value)
                fields = [f"    {_ctype(module.value, f.ty)} f_{f.value};" for f in struct.args]
                definitions.append("\n".join([f"typedef struct {name} {{", *fields, f"}} {name};"]))
    lines = ["#include <stdint.h>", "#include <stddef.h>"]
    for definition in definitions:
        guard = "WOOTZ_TYPE_" + sha256(definition.encode()).hexdigest()[:32]
        lines.extend([f"#ifndef {guard}", f"#define {guard}", definition, "#endif"])
    return "\n".join(lines) + "\n"


def _prototype(module: str, fn: Node, name: str, *, heap=False, arena=False) -> str:
    params = [f"{_ctype(module, p.ty)} p{i}" for i, p in enumerate(fn.args[1].args)]
    result = _ctype(module, fn.ty)
    if throws(fn):
        params.append(f"{result} *out")
        result = "uint32_t"
    if heap:
        params.append("uint64_t budget")
        if arena:
            params.append("uint8_t *scratch")
    return f"{result} {name}({', '.join(params) or 'void'})"


def emit_header(modules: tuple[Node, ...], *, arena=False) -> str:
    verify(modules)
    unit = _Unit(modules, arena=arena)
    lines = []
    for module, fn in unit.functions:
        contract = origin_text(fn, positional=True) + contract_text(fn, positional=True)
        for prototype, _ in unit.entries(module, fn):
            lines.append(prototype + ";" + (f" /*{contract} */" if contract else "") + "\n")
    return _types(modules, public=True) + "".join(lines)


def _extent(ty: str) -> int:
    return int(ty.split(";")[1][:-1])


class _Unit:
    """Names and dependencies shared across functions in one C translation unit."""
    def __init__(self, modules: tuple[Node, ...], *, arena=False):
        self.arena = arena
        if arena:
            from . import arena34
            arena34.check(modules)
            self.heap_helper = arena34.HELPER
        self.functions = [(m.value, f) for m in modules for f in m.args if f.kind == "fn"]
        self.symbols = {f"{m}::{fn.value}": f"wootz_fn_{i}"
                        for i, (m, fn) in enumerate(self.functions)}
        self.tags = {(m.value, enum.value): {v.value: i for i, v in enumerate(enum.args)}
                     for m in modules for enum in m.args if enum.kind == "enum"}
        self.structs = {m.value: {d.value for d in m.args if d.kind == "struct"}
                        for m in modules}
        self.errors = {m.value: {d.value: int(d.args[0].value) for d in m.args if d.kind == "error"}
                       for m in modules}
        self.needed: set[str] = set()
        self.helpers: set[str] = set()
        self.heap_users = try_users(modules, lambda call: call.ty in BUFFERS)

    def entries(self, module: str, fn: Node):
        if exported(fn):
            if self.arena and f"{module}::{fn.value}" in self.heap_users:
                yield _prototype(module, fn, "wa_" + fn.value, heap=True, arena=True), True
                return
            yield _prototype(module, fn, "wz_" + fn.value), False
            # A disjoint three-character prefix preserves all 28 export
            # characters within the 31 significant external C11 characters.
            if f"{module}::{fn.value}" in self.heap_users:
                yield _prototype(module, fn, "wb_" + fn.value, heap=True), True


class _Function:
    direct_reads: frozenset[int] = frozenset()

    def __init__(self, unit: _Unit, module: str, fn: Node):
        self.unit = unit
        self.module = module
        self.fn = fn
        self.throws = throws(fn)
        self.heap = f"{module}::{fn.value}" in unit.heap_users
        self.names = {p.value: f"p{i}" for i, p in enumerate(fn.args[1].args)}
        self.ranges = contract_ranges(fn.args[0])
        self.ids = count()
        self.lines: list[str] = []
        self.planes = {}
        self.addresses = {}

    def helper(self, name: str, *args: str) -> str:
        self.unit.helpers.add(name)
        return f"wootz_{name}({', '.join(args)})"

    def cast(self, ty: str, expr: str) -> str:
        if ty == "i64":
            return self.helper("signed", f"(uint64_t)({expr})")
        return f"(({_SCALARS[ty]})({expr}))"

    def integer(self, ty: str, n: int) -> str:
        if ty == "i64":
            if n == -(1 << 63):
                return "INT64_MIN"
            return f"(-INT64_C({-n}))" if n < 0 else f"INT64_C({n})"
        return self.cast(ty, f"UINT64_C({n})")

    def view(self, base: Node) -> str:
        if base.ty in READ_VIEWS:
            return self.expr(base)
        data, length = self.writable(base)
        return f"((wz_slice{_suffix(base.ty)}){{{data}, {length}}})"

    def writable(self, base: Node) -> tuple[str, str]:
        var = self.expr(base)
        if base.ty == "[u32]":
            # Allocation descriptors count bytes. Only the original aligned
            # allocation is converted, never a byte offset or a foreign view.
            return f"(uint32_t *){var}.data", f"({var}.len / sizeof(uint32_t))"
        if base.ty in BUFFERS or base.ty in MUT_VIEWS:
            return f"{var}.data", f"{var}.len"
        return var, f"UINT64_C({_extent(base.ty)})"

    def call(self, node: Node, *extra: str) -> str:
        name = node.value
        if name == "len":
            base, = node.args
            if base.ty in VIEWS:
                return f"({self.expr(base)}).len"
            return self.writable(base)[1]
        if name in _SCALARS:
            return self.cast(name, self.expr(node.args[0]))
        args = ", ".join([*(self.expr(a) for a in node.args), *extra])
        if "::" in name and (self.module, node.ty) in self.unit.tags:
            label = name.split("::")[1]
            tag = self.unit.tags[self.module, node.ty][label]
            payload = f", .v_{label} = {args}" if args else ""
            return f"(({_ctype(self.module, node.ty)}){{.tag = {tag}{payload}}})"
        if name in self.unit.structs[self.module]:
            return f"(({_ctype(self.module, name)}){{{args}}})"
        target = name if "::" in name else f"{self.module}::{name}"
        self.unit.needed.add(target)
        if target in self.unit.heap_users:
            args += ", heap.remaining"
            if self.unit.arena:
                args += ", heap.next"
        return f"{self.unit.symbols[target]}({args})"

    def expr(self, node: Node) -> str:
        kind, value, args = node.kind, node.value, node.args
        if kind == "name":
            return self.names[value]
        if kind == "number":
            return self.integer(node.ty, int(value))
        if kind == "bool":
            return "1" if value == "true" else "0"
        if kind == "divisible":
            return self.helper("is_divisible", *map(self.expr, args))
        if kind == "unary":
            return f"(!{self.expr(args[0])})"
        if kind in ("binary", "checked_binary", "arith"):
            left, right = map(self.expr, args)
            if kind != "binary":
                if kind == "checked_binary":
                    value = CHECKED[value]
                if value.startswith("checked_") and not fits(node.ty, mathematical(node, self.ranges)):
                    return self.helper(f"{value}_{node.ty}", left, right)
                value = OPERATORS[value]
            if value in ("+", "-", "*"):
                # Avoid signed overflow and implicit promotions (even u8/u32).
                # Truncate after every operation, before any comparison or cast.
                return self.cast(node.ty, f"(uintmax_t){left} {value} (uintmax_t){right}")
            return f"({left} {value} {right})"  # C && and || preserve laziness.
        if kind == "call":
            return self.call(node)
        if kind == "get":
            return f"({self.expr(args[0])}).f_{value}"
        if kind == "index":
            if id(node) in self.addresses:
                return self.addresses[id(node)]
            if id(node) in self.direct_reads:
                return f"({self.view(args[0])}).data[{self.expr(args[1])}]"
            return self.helper("read" + _suffix(node.ty), self.view(args[0]), self.expr(args[1]))
        if kind == "slice":
            lo, hi = self.expr(args[1]), self.expr(args[2])
            if node.ty in MUT_VIEWS:
                return self.helper("lend" + _suffix(node.ty), *self.writable(args[0]), lo, hi)
            return self.helper("slice" + _suffix(node.ty), self.view(args[0]), lo, hi)
        raise AssertionError(kind)

    def exit_value(self, value: str) -> str:
        return f"wootz_release(&heap, NULL, {value})" if self.heap else value

    def bind(self, node: Node, pad: str) -> None:
        mode, _, init = node.args
        var = f"v{next(self.ids)}"
        ctype = _ctype(self.module, node.ty)
        if (init.kind == "try" and init.args[0].kind == "arith"
                and fits(node.ty, mathematical(init.args[0], self.ranges))):
            init = init.args[0]  # The operation cannot fail. Still evaluate both operands.
        if node.ty in BUFFERS and init.kind == "call":
            move = self.helper("heap_move", "&heap", "&" + self.expr(init.args[0]), "&" + var)
            self.lines.extend([f"{pad}wootz_buffer {var};", f"{pad}{move};"])
        elif init.kind == "zero":
            self.lines.append(f"{pad}{_SCALARS[element(node.ty)]} {var}[{_extent(node.ty)}] = {{0}};")
        elif init.kind == "call" and init.value == "move":
            # The verifier invalidates the old name. Keep the original storage.
            self.lines.append(f"{pad}{_SCALARS[element(node.ty)]} *const {var} = {self.expr(init.args[0])};")
        elif init.kind == "try":
            target, = init.args
            if target.kind == "arith":
                left, right = map(self.expr, target.args)
                call = self.helper(f"try_{target.value}_{node.ty}", left, right, "&" + var)
            elif node.ty in BUFFERS:
                ctype = "wootz_buffer"
                if node.ty == "[u32]":
                    self.unit.helpers.add("heap_u32")
                call = f"wootz_alloc{_suffix(node.ty)}(&heap, {self.expr(target.args[0])}, &{var})"
            else:
                call = self.call(target, "&" + var)
            failure = self.exit_value(f"status_{var}")
            self.lines.extend([f"{pad}{ctype} {var};",
                               f"{pad}const uint32_t status_{var} = {call};",
                               f"{pad}if (status_{var} != 0) return {failure};"])
        else:
            qualifier = "" if mode.value == "var" else "const "
            self.lines.append(f"{pad}{qualifier}{ctype} {var} = {self.expr(init)};")
        self.names[node.value] = var
        if node.ty in LIMITS and mode.value != "var":
            self.ranges[node.value] = interval(init, self.ranges)
        self.lines.append(f"{pad}(void){var};")

    def block(self, body: Node, pad: str) -> None:
        outer = self.ranges
        self.ranges = outer.copy()
        self.statements(body, pad)
        self.ranges = outer

    def conditional(self, stmt: Node, pad: str) -> None:
        cond, yes, no = stmt.args
        # A top-level equality already includes the parentheses required by if.
        # Adding a second pair triggers Clang's -Wparentheses-equality.
        condition = self.expr(cond)
        if not (cond.kind == "binary" and cond.value == "=="):
            condition = f"({condition})"
        self.lines.append(f"{pad}if {condition} {{")
        self.block(yes, pad + "    ")
        if no.args:
            self.lines.append(f"{pad}}} else {{")
            self.block(no, pad + "    ")
        self.lines.append(f"{pad}}}")

    def plane_bases(self, loop: Node, cursor: str, pad: str) -> None:
        bases = {}
        for site, (param, plane, ty) in self.planes[id(loop)].items():
            data = self.names[param] + ".data"
            if plane:
                key = param, plane
                if key not in bases:
                    addr = f"base{next(self.ids)}"
                    # The ABI permits a null pointer for an empty view.
                    # Never add even zero to it. Do not promise disjointness.
                    self.lines.append(
                        f"{pad}const {_SCALARS[ty]} *const {addr} = hi_{cursor} ? "
                        f"{data} + UINT64_C({plane}) * hi_{cursor} : {data};")
                    bases[key] = addr
                data = bases[key]
            self.addresses[site] = f"{data}[{cursor}]"

    def statements(self, body: Node, pad: str) -> None:
        first_owner = None
        for stmt in body.args:
            kind, args = stmt.kind, stmt.args
            if kind == "bind":
                self.bind(stmt, pad)
                if stmt.ty in BUFFERS and first_owner is None:
                    first_owner = self.names[stmt.value]
            elif kind == "set":
                dst, value = args
                if dst.kind == "index":
                    base, index = dst.args
                    store = self.helper("write" + _suffix(base.ty), *self.writable(base),
                                        self.expr(index), self.expr(value))
                    self.lines.append(f"{pad}{store};")
                else:
                    self.lines.append(f"{pad}{self.expr(dst)} = {self.expr(value)};")
            elif kind == "for":
                lo, hi, inner = args
                i = f"i{next(self.ids)}"
                # Capture both bounds once. i < end precludes wrap on increment.
                self.lines.extend([f"{pad}const uint64_t lo_{i} = {self.expr(lo)};",
                                   f"{pad}const uint64_t hi_{i} = {self.expr(hi)};"])
                if id(stmt) in self.planes:
                    self.plane_bases(stmt, i, pad)
                self.lines.append(f"{pad}for (uint64_t {i} = lo_{i}; {i} < hi_{i}; ++{i}) {{")
                self.names[stmt.value] = i
                # Preserve the block(body, pad) hook of experimental emitters.
                # No loop index can shadow a visible name in verified IR.
                start = interval(lo, self.ranges)[0]
                stop = interval(hi, self.ranges)[1]
                if start < stop:
                    self.ranges[stmt.value] = start, stop - 1
                self.block(inner, pad + "    ")
                self.ranges.pop(stmt.value, None)
                self.lines.append(f"{pad}}}")
            elif kind == "if":
                self.conditional(stmt, pad)
            elif kind == "match":
                subject, *arms = args
                temp = f"m{next(self.ids)}"
                ty = _ctype(self.module, subject.ty)
                self.lines.append(f"{pad}const {ty} {temp} = {self.expr(subject)};")
                self.lines.append(f"{pad}switch ({temp}.tag) {{")
                for arm in arms:
                    tag = self.unit.tags[self.module, subject.ty][arm.value]
                    self.lines.append(f"{pad}case {tag}: {{")
                    *bindings, body = arm.args
                    if bindings:
                        var, = bindings
                        self.names[var.value] = f"{temp}.v_{arm.value}"
                    self.block(body, pad + "    ")
                    self.lines.extend([f"{pad}    break;", f"{pad}}}"])
                self.lines.extend([f"{pad}default: abort();", f"{pad}}}"])
            elif kind == "return":
                value = self.expr(args[0])
                if self.throws:
                    self.lines.append(f"{pad}*out = {value};")
                    value = "0"
                self.lines.append(f"{pad}return {self.exit_value(value)};")
                return
            elif kind == "fail":
                code = self.unit.errors[self.module][stmt.value]
                failure = self.exit_value(f"UINT32_C({code})")
                self.lines.append(f"{pad}return {failure};")
                return
            else:
                raise AssertionError(kind)
        if first_owner is not None:
            self.lines.append(f"{pad}wootz_release(&heap, {first_owner}.prev, 0);")

    def render(self, *, internal_linkage="static ") -> str:
        fn = self.fn
        internal = self.unit.symbols[f"{self.module}::{fn.value}"]
        self.lines.append(internal_linkage + _prototype(
            self.module, fn, internal, heap=self.heap, arena=self.unit.arena) + " {")
        params = fn.args[1].args
        self.lines.extend(f"    (void)p{i};" for i in range(len(params)))
        # Enforce assumptions at the single entry used by both wrappers and
        # Wootz callers, before any application code (including fail or try).
        for i, param in enumerate(params):
            if param.value in self.ranges:
                lo, hi = self.ranges[param.value]
                low, high = LIMITS[param.ty]
                if lo > low:
                    self.lines.append(f"    if (p{i} < {self.integer(param.ty, lo)}) abort();")
                if hi < high:
                    self.lines.append(f"    if (p{i} > {self.integer(param.ty, hi)}) abort();")
        if self.throws:
            self.lines.append("    (void)out;")
        if self.heap:
            self.unit.helpers.add("heap")
            fields = "budget, NULL, scratch" if self.unit.arena else "budget, NULL"
            self.lines.append(f"    wootz_heap heap = {{{fields}}};")
        self.block(fn.args[3], "    ")
        self.lines.append("}")
        for prototype, bounded in self.unit.entries(self.module, fn):
            # Only the public entry points accept foreign inputs. Internal calls
            # always target internal definitions, even between exported functions.
            self.lines.append(prototype + " {")
            args = [f"p{i}" for i in range(len(params))]
            for p, arg in zip(params, args):
                if p.ty in READ_VIEWS:
                    limit = "PTRDIFF_MAX"
                    if p.ty == "[]u32":
                        limit = "(PTRDIFF_MAX < SIZE_MAX ? PTRDIFF_MAX : SIZE_MAX) / sizeof(uint32_t)"
                    self.lines.append(f"    if ({arg}.len > {limit} || "
                                      f"({arg}.len != 0 && !{arg}.data)) abort();")
            if self.throws:
                self.lines.append("    if (!out) abort();")
                args.append("out")
            if self.heap:
                limit = f"UINT64_C({HEAP_LIMIT})"
                args.append(f"budget < {limit} ? budget : {limit}" if bounded else limit)
                if self.unit.arena:
                    self.lines.append("    if (budget && !scratch) abort();")
                    args.append("scratch")
            self.lines.extend([f"    return {internal}({', '.join(args)});", "}"])
        return "\n".join(self.lines)


def emit_c(modules: tuple[Node, ...], *, arena=False, stride=False, bases=False, decisions=None) -> str:
    if bases is not False and bases is not True and bases != "index":
        raise ValueError("bases must be False, True or 'index'")
    if not stride and not bases and decisions is None:
        return _emit_c(modules, _Function, arena=arena)
    counts = {}

    def lower(unit, module, fn):
        function = _Function(unit, module, fn)
        if stride:
            function.direct_reads = proven_reads(fn)
        if bases:
            from .base14 import plan
            loops = plan(fn)
            function.direct_reads |= frozenset(site for reads in loops.values() for site in reads)
            if bases is True:
                function.planes = loops
        counts[f"{module}::{fn.value}"] = len(function.direct_reads)
        return function

    code = _emit_c(modules, lower, arena=arena)
    if decisions is not None:
        decisions.update(counts)
    return code


def _emit_c(modules: tuple[Node, ...], function_type, *, arena=False) -> str:
    """Share verification, reachability and ABI emission with opt-in lowerings."""
    verify(modules)
    unit = _Unit(modules, arena=arena)
    bodies = []
    # Calls point strictly backwards in declaration order. Start from exports
    # and keep only reachable private functions, without recursive inlining.
    for module, fn in reversed(unit.functions):
        if exported(fn) or f"{module}::{fn.value}" in unit.needed:
            bodies.append(function_type(unit, module, fn).render())
    return _types(modules) + "#include <stdlib.h>\n" + "\n".join([
        *(unit.heap_helper if unit.arena and h == "heap" else _HELPERS[h]
          for h in sorted(unit.helpers)), *reversed(bodies), ""])
