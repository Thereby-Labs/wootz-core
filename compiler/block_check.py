"""Resolve a closed module graph and reconstruct its typed block IR."""
from dataclasses import replace
from graphlib import CycleError, TopologicalSorter
import re

from .arith22 import CHECKED, LIMITS, OPERATORS, contract_ranges
from .blocks import BUFFER, BUFFERS, MUT_VIEWS, READ_VIEWS, VIEWS, Node, element, element_bytes
from .model import Diagnostic, Span
from .ownership import verify_ownership
from .variants31 import ownership_tree

INTS = set(LIMITS)
SCALARS = INTS | {"bool"}
VIEW = "[]u8"
RESERVED = SCALARS | set("module import struct error export fn throws var let const try for "
                         "in if else return fail true false zero len move".split())
IDENT = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,47}")
ARRAY = re.compile(r"\[(?:u8|u32);([1-9][0-9]{0,3})\]")
ARITH = {"+", "-", "*"}
LOGIC = {"&&", "||"}
ORDER = {"<", ">", "<=", ">="}
EQUAL = {"==", "!="}
EXPRESSIONS = {"number", "bool", "name", "zero", "unary", "binary", "arith", "call",
               "checked_binary", "divisible", "index", "slice", "get", "try"}
STATEMENTS = {"bind", "set", "for", "if", "match", "return", "fail"}
# Fixed arities protect the backend even when the caller constructed IR by hand.
ARITY = {
    **dict.fromkeys("import type origin number bool name zero mode fail".split(), 0),
    **dict.fromkeys("field error param borrowed return unary get try".split(), 1),
    **dict.fromkeys("set binary checked_binary arith divisible index".split(), 2),
    **dict.fromkeys("bind for if slice".split(), 3),
    "fn": 4,
}
NAMED = set("module checked_module import struct error field fn param origin bind for fail "
            "get name enum variant arm".split())
EMPTY = set("params block match return set if zero try slice index".split())


def require(ok, at, msg, code="E_TYPE"):
    if not ok:
        raise Diagnostic(code, msg, at.span)


def shape(node, depth=0):
    """Check all payloads before using any value for lookup or emission."""
    if (type(node) is not Node or type(node.span) is not Span
            or any(type(v) is not str for v in (node.kind, node.value, node.ty))
            or type(node.args) is not tuple):
        raise Diagnostic("E_IR", "invalid IR node", Span.origin("<ir>"))
    k, v, a = node.kind, node.value, node.args
    s = node.span
    require(type(s.path) is str and all(type(i) is int for i in
            (s.start, s.end, s.line, s.column, s.end_line, s.end_column))
            and 0 <= s.start <= s.end and 1 <= s.line <= s.end_line
            and min(s.column, s.end_column) >= 1
            and (s.line != s.end_line or s.column <= s.end_column),
            node, "invalid source span", "E_IR")
    require(depth <= 280, node, "IR nesting limit", "E_LIMIT")
    require(k in ARITY or k in {"module", "checked_module", "struct", "params", "block",
                                 "call", "flags", "enum", "variant", "match", "arm"},
            node, "unknown IR node", "E_IR")
    if k == "flags":
        require(len(a) <= 1, node, "at most one precondition", "E_IR")
    require(len(a) == ARITY.get(k, len(a)), node, "wrong IR arity", "E_IR")
    if k in NAMED:
        require(IDENT.fullmatch(v) and v not in RESERVED, node, "invalid identifier", "E_NAME")
    if k in EMPTY:
        require(not v, node, "unexpected payload", "E_IR")
    for child in a:
        shape(child, depth + 1)


def expect(node, *kinds):
    require(node.kind in kinds, node, f"expected {' or '.join(kinds)}", "E_IR")
    return node.value


def unique(table, item):
    require(item.value not in table, item, f"duplicate or shadowed name '{item.value}'", "E_DUP")


def check_number(node, ty):
    raw = expect(node, "number")
    require(ty in INTS and re.fullmatch(r"-?[0-9]+", raw), node, "invalid integer")
    digits = raw.lstrip("-").lstrip("0") or "0"
    require(len(digits) <= 20, node, "integer is too large", "E_RANGE")
    neg = raw.startswith("-")
    limit = (1 << 63) - (not neg) if ty == "i64" else (1 << int(ty[1:])) - 1
    require((not neg or ty == "i64") and int(digits) <= limit, node,
            f"literal does not fit {ty}", "E_RANGE")
    # Canonical decimal text also prevents C octal interpretation of leading zeros.
    return replace(node, ty=ty, value=("-" if neg else "") + digits)


def is_array(ty):
    return ty in BUFFERS or bool(ARRAY.fullmatch(ty))


def has_heap(node):
    """Only allocation and move can create a verified owned buffer."""
    return node.ty in BUFFERS or any(map(has_heap, node.args))


def has_mutable_views(node):
    return node.ty in MUT_VIEWS or any(map(has_mutable_views, node.args))


def has_word_storage(node):
    return ((node.ty.startswith("[") and element(node.ty) == "u32")
            or any(map(has_word_storage, node.args)))


def has_mutable_parameter(module):
    return any(p.ty in MUT_VIEWS for fn in module.args if fn.kind == "fn" for p in fn.args[1].args)


def has_divisibility(node):
    return node.kind == "divisible" or any(map(has_divisibility, node.args))


def has_contracts(node):
    """The extended IR records arithmetic modes and entry contracts."""
    return (node.kind in ("arith", "checked_module") or (node.kind == "flags" and bool(node.args))
            or any(map(has_contracts, node.args)))


def exported(fn):
    return "export" in fn.args[0].value.split()


def throws(fn):
    return "throws" in fn.args[0].value.split()


def try_users(modules, direct):
    """Find functions with a given fallible builtin, including transitive try calls."""
    users = set()

    def uses(module, node):
        if node.kind == "try":
            call, = node.args
            if call.kind == "arith" or call.ty in BUFFERS:
                return direct(call)
            target = call.value if "::" in call.value else f"{module}::{call.value}"
            return target in users
        return any(uses(module, child) for child in node.args)

    # Verified declarations are in topological order.
    for module in modules:
        for fn in module.args:
            if fn.kind == "fn" and throws(fn) and uses(module.value, fn.args[-1]):
                users.add(f"{module.value}::{fn.value}")
    return users


def layout_order(module):
    """Order complete local value types before their uses, without recursion."""
    types = {d.value: d for d in module.args if d.kind in ("struct", "enum")}
    graph = TopologicalSorter()
    for name in types:
        graph.add(name)
    for name, decl in types.items():
        if decl.kind == "struct":
            graph.add(name, *(f.args[0].value for f in decl.args if f.args[0].value in types))
    try:
        return [types[name] for name in graph.static_order()]
    except CycleError as error:
        cycle = error.args[1]
        field = next(f for f in types[cycle[-1]].args if f.args[0].value == cycle[-2])
        raise Diagnostic("E_LAYOUT", "cyclic value layout through " + field.value,
                         field.span) from None


def _struct_fields(module):
    # A field may name a later struct. Constructors follow lexical scope as before.
    names = {d.value for d in module.args if d.kind == "struct"}
    layouts = {}
    for decl in module.args:
        if decl.kind != "struct":
            continue
        unique(layouts, decl)
        require(1 <= len(decl.args) <= 64, decl, "expected 1..64 value fields")
        fields = {}
        for f in decl.args:
            expect(f, "field")
            unique(fields, f)
            ty = expect(f.args[0], "type")
            require(ty in SCALARS or ty in names, f, "expected a scalar or local value struct")
            fields[f.value] = replace(f, ty=ty)
        layouts[decl.value] = fields
    # Charge repeated fields separately, before expanding any signature or C object.
    depths, sizes = {}, {}
    for decl in layout_order(module):
        if decl.kind != "struct":
            continue
        fields = layouts[decl.value].values()
        depth = 1 + max(depths.get(f.ty, 0) for f in fields)
        size = sum(1 + sizes.get(f.ty, 0) for f in fields)
        require(depth <= 32, decl, "struct nesting exceeds 32 levels", "E_LIMIT")
        require(size <= 4096, decl, "struct exceeds 4096 expanded fields", "E_LIMIT")
        depths[decl.value], sizes[decl.value] = depth, size
    return layouts


class _Checker:
    def __init__(self):
        self.modules = {}
        self.symbols = {"slice"}
        self.codes = set()

    def symbol(self, name, at, limit):
        require(len(name) <= limit and name not in self.symbols, at,
                f"duplicate or overlong external name 'wz_{name}'", "E_ABI")
        self.symbols.add(name)

    def module(self, mod):
        name = expect(mod, "module", "checked_module")
        self.checked = mod.kind == "checked_module"
        unique(self.modules, mod)
        self.enums = {}
        self.borrowed = {VIEW}
        self.layouts = _struct_fields(mod)
        self.structs = {}
        self.errors = set()
        self.functions = {}
        names, imports, result = set(), set(), []
        for decl in mod.args:
            n = expect(decl, "import", "struct", "error", "fn", "enum")
            unique(names, decl)
            names.add(n)
            if decl.kind == "import":
                require(len(names) == len(imports) + 1 and n in self.modules, decl,
                        f"import '{n}' must refer to an earlier module and precede declarations",
                        "E_IMPORT")
                imports.add(n)
                for fn in self.modules[n].args:
                    if fn.kind == "fn" and exported(fn):
                        self.functions[n + "::" + fn.value] = fn
            elif decl.kind == "struct":
                self.symbol(name + "_" + n, decl, 60)
                self.structs[n] = self.layouts[n]
                decl = replace(decl, args=tuple(self.layouts[n].values()))
            elif decl.kind == "enum":
                self.symbol(name + "_" + n, decl, 60)
                require(1 <= len(decl.args) <= 16, decl, "expected 1..16 variants", "E_ENUM")
                variants = {}
                for item in decl.args:
                    expect(item, "variant")
                    unique(variants, item)
                    require(len(item.args) <= 1, item, "expected at most one payload", "E_ENUM")
                    ty = expect(item.args[0], "type") if item.args else ""
                    require(not item.args or ty in SCALARS | {VIEW}, item,
                            "expected a scalar or []u8 payload", "E_ENUM")
                    variants[item.value] = replace(item, ty=ty)
                    if ty == VIEW:
                        self.borrowed.add(n)
                self.enums[n] = variants
                decl = replace(decl, args=tuple(variants.values()))
            elif decl.kind == "error":
                code = check_number(decl.args[0], "u32")
                require(1 <= int(code.value) <= 65535 and code.value not in self.codes,
                        code, "expected a unique error code in 1..65535", "E_ERROR")
                self.codes.add(code.value)
                self.errors.add(n)
                decl = replace(decl, args=(code,))
            else:
                decl = self.function(decl)
                self.functions[n] = decl
            result.append(decl)
        self.modules[name] = replace(mod, args=tuple(result))

    def function(self, fn):
        flags, params, result, body = fn.args
        require(expect(flags, "flags") in ("", "export", "throws", "export throws"),
                flags, "invalid function flags", "E_IR")
        if exported(fn):
            self.symbol(fn.value, fn, 28)
        self.can_fail = throws(fn)
        self.result = expect(result, "type", "borrowed")
        values = SCALARS | self.structs.keys()
        require(self.result not in self.enums or not self.can_fail, result,
                "enum results cannot also throw", "E_THROWS")
        if result.kind == "borrowed":
            require(self.result in self.borrowed, result, "expected a borrowed result", "E_ESCAPE")
        else:
            require(self.result in (values | self.enums.keys()) - self.borrowed, result,
                    "return a value or declare a view as '[]u8 from parameter'", "E_ESCAPE")
        expect(params, "params")
        env, typed = {}, []
        require(len(params.args) <= 64, params, "too many parameters", "E_LIMIT")
        for p in params.args:
            expect(p, "param")
            unique(env, p)
            ty = expect(p.args[0], "type")
            require(ty in values or ty in VIEWS, p, "invalid parameter type")
            require(ty not in MUT_VIEWS or not exported(fn), p,
                    "mutable parameters require a private function", "E_ESCAPE")
            env[p.value] = (ty, False)
            typed.append(replace(p, ty=ty))
        if result.kind == "borrowed":
            origin, = result.args
            name = expect(origin, "origin")
            require(env.get(name) == (VIEW, False), origin,
                    f"origin '{name}' must name a []u8 parameter", "E_ESCAPE")
        if flags.args:
            flags = replace(flags, args=(self.condition(flags.args[0], env),))
            contract_ranges(flags)  # Reject empty intersections even in unused functions.
        self.array_bytes = 0
        body, exits = self.block(body, env)
        require(exits, body, "a path has no return or fail", "E_RETURN")
        return replace(fn, args=(flags, replace(params, args=tuple(typed)), result, body),
                       ty=self.result)

    def condition(self, node, env):
        require(node.kind == "binary" and node.value in ORDER | {"==", "&&"}, node,
                "expected a conjunction of integer bounds", "E_CONTRACT")
        a, b = node.args
        if node.value == "&&":
            args = (self.condition(a, env), self.condition(b, env))
        else:
            require({a.kind, b.kind} == {"name", "number"}, node,
                    "compare one parameter with one literal", "E_CONTRACT")
            param = self.expr(a if a.kind == "name" else b, env)
            require(param.ty in INTS, param, "expected an integer parameter", "E_CONTRACT")
            args = (param, check_number(b, param.ty)) if a.kind == "name" else (
                check_number(a, param.ty), param)
        return replace(node, ty="bool", args=args)

    def mutable_slice(self, init, env, ty, *, reborrow=False):
        require(init.kind == "slice" and init.args[0].kind == "name", init,
                "expected a named base with literal bounds", "E_MUT")
        owner = self.expr(init.args[0], env)
        if reborrow:
            require(owner.ty in MUT_VIEWS, owner, "reborrow a named mutable view", "E_MUT")
        else:
            require(is_array(owner.ty), owner, "a mutable view requires a local owner", "E_MUT")
        require(element(owner.ty) == element(ty), owner, f"expected elements of type {element(ty)}")
        lo, hi = (self.expr(bound, env, "u64") for bound in init.args[1:])
        require(lo.kind == hi.kind == "number", init,
                "mutable bounds must be u64 literals", "E_MUT")
        size = ARRAY.fullmatch(owner.ty)
        require(int(lo.value) <= int(hi.value) and (not size or int(hi.value) <= int(size[1])),
                init, "invalid mutable slice range", "E_RANGE")
        return replace(init, ty=ty, args=(owner, lo, hi))

    def block(self, body, outer):
        expect(body, "block")
        env = outer.copy()
        nodes, exits = [], False
        for stmt in body.args:
            require(not exits, stmt, "unreachable statement", "E_FLOW")
            expect(stmt, *STATEMENTS)
            k, a, n = stmt.kind, stmt.args, stmt.value
            if k == "bind":
                mode, annotation, init = a
                unique(env, stmt)
                m = expect(mode, "mode")
                require(m in ("let", "var", "const"), mode, "invalid binding mode", "E_IR")
                ty = expect(annotation, "type")
                if m == "const":
                    require(init.kind in ("number", "bool"), init, "const requires a literal")
                if ty in MUT_VIEWS:
                    require(m == "let", stmt, "a mutable view requires let", "E_MUT")
                    init = self.mutable_slice(init, env, ty)
                elif init.kind == "zero":
                    size = ARRAY.fullmatch(ty)
                    require(size and int(size[1]) <= 4096, stmt,
                            "zero requires [u8; N] or [u32; N] with 1 <= N <= 4096")
                    init = replace(init, ty=ty)
                elif init.kind == "call" and init.value == "move":
                    require(len(init.args) == 1 and init.args[0].kind == "name",
                            init, "move requires a named owner", "E_ESCAPE")
                    src = self.expr(init.args[0], env, ty)
                    require(is_array(src.ty), init, "only arrays can be moved", "E_ESCAPE")
                    init = replace(init, args=(src,), ty=src.ty)
                elif init.kind == "try":
                    call, = init.args
                    expect(call, "call", "arith")
                    require(self.can_fail, init, "try requires a throwing caller", "E_THROWS")
                    if self.builtin_arithmetic(call.value):
                        require(call.value in CHECKED.values(), init,
                                "only checked arithmetic supports try", "E_THROWS")
                        call = self.expr(call, env, ty)
                    else:
                        expect(call, "call")
                        require(call.value in self.functions or self.builtin_alloc(call.value),
                                init, "try requires a throwing callee", "E_THROWS")
                        call = self.call(call, env, propagate=True, annotation=ty)
                    require(not ty or ty == call.ty, init, "try result type mismatch")
                    init = replace(init, args=(call,), ty=call.ty)
                else:
                    init = self.expr(init, env, ty)
                    require(not is_array(init.ty), init, "use move to transfer an owner", "E_ESCAPE")
                    require(init.ty not in MUT_VIEWS, init, "cannot copy a mutable view", "E_ESCAPE")
                ty = init.ty
                if is_array(ty):
                    require(m == "var", stmt, "an array requires var", "E_ESCAPE")
                    if init.kind == "zero":
                        self.array_bytes += int(ARRAY.fullmatch(ty)[1]) * element_bytes(ty)
                    require(self.array_bytes <= 65536, stmt, "array budget exceeded", "E_LIMIT")
                if ty in self.borrowed or ty in READ_VIEWS:
                    require(m == "let", stmt, "a view requires let", "E_ESCAPE")
                env[n] = (ty, m == "var")
                stmt = replace(stmt, ty=ty, args=(mode, annotation, init))
            elif k == "set":
                dst, value = a
                expect(dst, "name", "index")
                dst = self.expr(dst, env)
                if dst.kind == "index":
                    owner = dst.args[0]
                    require(owner.kind == "name" and (is_array(owner.ty) or owner.ty in MUT_VIEWS),
                            dst, "writing requires a named owner or mutable view", "E_MUT")
                else:
                    require(env[dst.value][1] and not is_array(dst.ty), dst,
                            "assignment requires a mutable value", "E_MUT")
                stmt = replace(stmt, args=(dst, self.expr(value, env, dst.ty)))
            elif k == "if":
                cond, yes, no = a
                cond = self.expr(cond, env, "bool")
                left, lx = self.block(yes, env)
                right, rx = self.block(no, env)
                exits = lx and rx
                stmt = replace(stmt, args=(cond, left, right))
            elif k == "for":
                unique(env, stmt)
                lo, hi, loop = a
                lo = self.expr(lo, env, "u64")
                hi = self.expr(hi, env, "u64")
                inside, _ = self.block(loop, {**env, n: ("u64", False)})
                stmt = replace(stmt, args=(lo, hi, inside), ty="u64")
            elif k == "match":
                stmt, exits = self.match(stmt, env)
            elif k == "fail":
                require(self.can_fail and n in self.errors, stmt,
                        "fail requires throws and a declared error", "E_THROWS")
                exits = True
            else:
                stmt = replace(stmt, args=(self.expr(a[0], env, self.result, returning=True),))
                exits = True
            nodes.append(stmt)
        return replace(body, args=tuple(nodes)), exits

    def match(self, stmt, env):
        require(bool(stmt.args), stmt, "missing match subject", "E_MATCH")
        subject = self.expr(stmt.args[0], env)
        require(subject.ty in self.enums, subject, "match requires an enum", "E_MATCH")
        remaining = self.enums[subject.ty].copy()
        arms, exits = [], True
        for arm in stmt.args[1:]:
            label = expect(arm, "arm")
            require(label in remaining, arm, f"unknown or duplicate arm '{label}'", "E_MATCH")
            ty = remaining.pop(label).ty
            require(len(arm.args) == 1 + bool(ty), arm,
                    f"wrong payload binding for '{label}'", "E_MATCH")
            scope = env.copy()
            bindings = ()
            if ty:
                var = arm.args[0]
                expect(var, "name")
                unique(scope, var)
                scope[var.value] = (ty, False)
                bindings = (replace(var, ty=ty),)
            body, done = self.block(arm.args[-1], scope)
            exits = exits and done
            arms.append(replace(arm, args=(*bindings, body)))
        require(not remaining, stmt, f"missing arms: {', '.join(remaining)}", "E_MATCH")
        return replace(stmt, args=(subject, *arms)), exits

    def expr(self, node, env, wanted="", *, returning=False):
        v = expect(node, *EXPRESSIONS)
        k, a = node.kind, node.args
        if k == "number":
            return check_number(node, wanted or ("i64" if v.startswith("-") else "u64"))
        if k == "bool":
            require(v in ("true", "false"), node, "invalid boolean", "E_IR")
            ty = "bool"
        elif k == "name":
            require(v in env, node, f"unknown local '{v}'", "E_NAME")
            ty = env[v][0]
        elif k == "unary":
            require(v == "!", node, "invalid unary operator", "E_IR")
            ty, a = "bool", (self.expr(a[0], env, "bool"),)
        elif k in ("binary", "checked_binary"):
            require(v in ARITH | LOGIC | ORDER | EQUAL, node, "invalid operator", "E_IR")
            # Infix operators never resolve through user-declared names.
            node = replace(node, kind="checked_binary" if self.checked and v in ARITH else "binary")
            hint = "bool" if v in LOGIC else wanted if v in ARITH else ""
            left = self.expr(a[0], env, hint)
            right = self.expr(a[1], env, left.ty)
            require(left.ty in INTS or (left.ty == "bool" and v in LOGIC | EQUAL),
                    node, "operator does not accept this type")
            ty, a = left.ty if v in ARITH else "bool", (left, right)
        elif (k in ("call", "divisible") and v == "is_divisible"
              and v not in self.functions and v not in self.structs):
            require(len(a) == 2, node, "is_divisible requires two u64 operands", "E_CALL")
            node = replace(node, kind="divisible")
            ty, a = "bool", tuple(self.expr(arg, env, "u64") for arg in a)
        elif k == "divisible":
            raise Diagnostic("E_IR", "invalid divisibility predicate", node.span)
        elif k in ("call", "arith"):
            if self.builtin_arithmetic(v):
                require(len(a) == 2, node, f"'{v}' requires two operands", "E_CALL")
                left = self.expr(a[0], env, wanted)
                require(left.ty in INTS, left, "expected an integer operand")
                right = self.expr(a[1], env, left.ty)
                return replace(node, kind="arith", args=(left, right), ty=left.ty)
            require(k == "call", node, "invalid explicit arithmetic operator", "E_IR")
            call = self.call(node, env, returning=returning)
            ty, a = call.ty, call.args
        elif k in ("index", "slice"):
            base = self.expr(a[0], env)
            require(is_array(base.ty) or base.ty in VIEWS, base, "expected array or slice")
            require(k != "slice" or base.ty not in MUT_VIEWS, base,
                    "reborrow a mutable view only as a private write argument", "E_ESCAPE")
            a = (base,) + tuple(self.expr(index, env, "u64") for index in a[1:])
            ty = ("[]" if k == "slice" else "") + element(base.ty)
        elif k == "get":
            base = self.expr(a[0], env)
            fields = self.layouts.get(base.ty, {})
            require(v in fields, node, f"unknown field '{v}'", "E_FIELD")
            ty, a = fields[v].ty, (base,)
        else:
            raise Diagnostic("E_TYPE", f"'{k}' only allowed as initializer", node.span)
        require(not wanted or ty == wanted, node, f"expected {wanted}, got {ty}")
        return replace(node, ty=ty, args=a)

    def builtin_arithmetic(self, name):
        return name in OPERATORS and name not in self.functions and name not in self.structs

    def builtin_alloc(self, name):
        # Preserve existing calls to earlier functions or constructors named alloc.
        return name == "alloc" and name not in self.functions and name not in self.structs

    def call(self, node, env, propagate=False, *, returning=False, annotation=""):
        name, args = node.value, node.args
        enum, sep, label = name.partition("::")
        if sep and enum in self.enums:
            require(label in self.enums[enum], node, f"unknown variant '{label}'", "E_ENUM")
            require(enum not in self.borrowed or returning, node,
                    "construct a borrowed variant directly in return", "E_ESCAPE")
            ty = self.enums[enum][label].ty
            require(len(args) == int(bool(ty)), node, "wrong variant arity", "E_ENUM")
            return replace(node, ty=enum, args=tuple(self.expr(a, env, ty) for a in args))
        if self.builtin_alloc(name):
            require(propagate, node, "use 'var buffer = try alloc(length)' in a throwing function",
                    "E_THROWS")
            require(len(args) == 1, node, "alloc requires one u64 length", "E_CALL")
            ty = annotation if annotation in BUFFERS else BUFFER
            return replace(node, ty=ty, args=(self.expr(args[0], env, "u64"),))
        if name in INTS or name == "len":
            require(len(args) == 1, node, "expected one argument", "E_CALL")
            arg = self.expr(args[0], env)
            if name == "len":
                require(is_array(arg.ty) or arg.ty in VIEWS, arg, "expected array or slice")
            else:
                require(arg.ty in INTS, arg, "expected integer cast operand")
            return replace(node, ty="u64" if name == "len" else name, args=(arg,))
        if name in self.structs:
            params, result = self.structs[name].values(), name
        else:
            require(name in self.functions, node, f"unknown or private function '{name}'", "E_CALL")
            fn = self.functions[name]
            require(throws(fn) == propagate, node,
                    "use try exactly for throwing calls", "E_THROWS")
            params, result = fn.args[1].args, fn.ty
            if "::" in name:
                require(result in SCALARS | {VIEW} and all(p.ty in SCALARS | READ_VIEWS for p in params),
                        node, "struct types are module-local", "E_IMPORT")
        require(len(params) == len(args), node, f"wrong arity for '{name}'", "E_CALL")
        return replace(node, ty=result, args=tuple(
            self.mutable_slice(a, env, p.ty, reborrow=True)
            if p.ty in MUT_VIEWS and a.kind == "slice" else self.expr(a, env, p.ty)
            for p, a in zip(params, args)))


def lower(modules):
    if type(modules) is not tuple or not modules:
        raise Diagnostic("E_IR", "expected modules", Span.origin("<ir>"))
    checker = _Checker()
    for module in modules:
        shape(module)
        checker.module(module)
    result = tuple(checker.modules.values())
    if any(map(has_word_storage, result)):
        checker.symbol("slice_u32", result[0], 28)
    require(any(fn.kind == "fn" and exported(fn) for m in result for fn in m.args),
            result[0], "expected an exported function", "E_ABI")
    # W-25 needs resolved view types and structured exits. Rebuilding the
    # typed tree in verify() also recomputes loans, including loop backedges.
    verify_ownership(tuple(map(ownership_tree, result)))
    return result


def verify(modules):
    """Reconstruct annotations without relying on type claims in the supplied IR."""
    def erase(n):
        return replace(n, ty="", args=tuple(map(erase, n.args)))

    if type(modules) is not tuple or not modules:
        raise Diagnostic("E_IR", "expected typed modules", Span.origin("<ir>"))
    for m in modules:
        shape(m)
    expected = lower(tuple(map(erase, modules)))
    require(expected == modules, modules[0], "inconsistent block IR annotations", "E_IR")
