"""Elaborate module-local generic declarations into ordinary value types and calls."""

from dataclasses import replace
from itertools import count
import re

from . import block_check
from .blocks import Node
from .model import Diagnostic


_SURFACE = {"template", "apply_type", "generic_call"}
_MAX_INSTANCES = 256


def _walk(nodes):
    pending = list(nodes)
    while pending:
        node = pending.pop()
        yield node
        pending.extend(node.args)


class _Names:
    def __init__(self, modules):
        # Reserve references as well as definitions. An unresolved source name
        # must never start referring to a synthesized declaration.
        self.source = {part for node in _walk(modules) for part in node.value.split("::")}
        self.abi = {f"{m.value}_{d.value}" for m in modules for d in m.args if d.kind in {"struct", "enum"}}
        self.abi.update(d.value for m in modules for d in m.args
                        if d.kind == "fn" and block_check.exported(d))
        self.counter = count(1)
        self.labels = {}

    def allocate(self, module, template, types, use):
        if len(self.labels) == _MAX_INSTANCES:
            raise Diagnostic("E_LIMIT", "at most 256 generic instances per compilation", use.span)
        for number in self.counter:
            generated = f"Wg{number}"
            if generated not in self.source and f"{module}_{generated}" not in self.abi:
                self.labels[generated] = f"{template}<{', '.join(types)}>"
                return generated

    def diagnose(self, error):
        message = re.sub(r"\bWg[0-9]+\b", lambda match: self.labels.get(match[0], match[0]),
                         error.message)
        if message != error.message:
            return Diagnostic(error.code, message, error.span, origin=error.origin, use=error.use)
        return error


class _Module:
    def __init__(self, module, names):
        self.module = module
        self.names = names
        self.templates = {}
        self.structs = {d.value: d for d in module.args if d.kind == "struct"}
        self.instances = {}
        seen = set()
        for index, decl in enumerate(module.args):
            block_check.unique(seen, decl)
            seen.add(decl.value)
            if decl.kind == "template":
                params, body = decl.args
                if body.kind == "fn" and block_check.exported(body):
                    raise Diagnostic("E_GENERIC", "a generic function cannot be exported", decl.span)
                names_seen = set()
                for param in params.args:
                    block_check.unique(names_seen, param)
                    names_seen.add(param.value)
                self.templates[decl.value] = (index, params, body)
                self.instances[index] = {}

    def instance(self, node, arguments, scope, index):
        name = node.value
        target = self.templates.get(name)
        if target is None or target[0] >= index:
            raise Diagnostic("E_GENERIC", f"expected an earlier module-local generic declaration '{name}'",
                             node.span)
        declared, params, body = target
        if node.kind == "apply_type" and body.kind != "struct":
            raise Diagnostic("E_GENERIC", f"'{name}' must be a generic struct in this type", node.span)
        if len(arguments) != len(params.args):
            raise Diagnostic("E_GENERIC", f"'{name}' expects {len(params.args)} type arguments", node.span)
        types = tuple(scope.get(arg.value, arg.value) for arg in arguments)
        for arg, ty in zip(arguments, types):
            if ty not in block_check.SCALARS:
                raise Diagnostic("E_GENERIC", "expected a scalar type or a bound type parameter", arg.span)
        instances = self.instances[declared]
        if types not in instances:
            instances[types] = self.names.allocate(self.module.value, name, types, node)
        return instances[types]

    def rewrite(self, node, scope, index):
        if node.kind == "apply_type":
            name = self.instance(node, node.args, scope, index)
            return Node("type", name, (), node.span)
        if node.kind == "generic_call":
            type_args, *args = node.args
            name = self.instance(node, type_args.args, scope, index)
            return Node("call", name, tuple(self.rewrite(a, scope, index) for a in args), node.span)
        if node.kind in {"type", "borrowed"} and node.value in scope:
            return replace(node, value=scope[node.value])
        if node.kind in {"type", "call"}:
            target = self.templates.get(node.value)
            if target is not None and target[0] < index:
                raise Diagnostic("E_GENERIC", f"'{node.value}' requires explicit type arguments", node.span)
        if not node.args:
            return node
        return replace(node, args=tuple(self.rewrite(a, scope, index) for a in node.args))

    def lower(self):
        # Walk definitions backwards so every request reaches a template before
        # its turn. Final emission restores source order and lexical resolution.
        chunks = []
        for index in reversed(range(len(self.module.args))):
            decl = self.module.args[index]
            if decl.kind == "template":
                params, body = decl.args
                chunk = []
                for types, name in self.instances[index].items():
                    scope = {param.value: ty for param, ty in zip(params.args, types)}
                    chunk.append(replace(self.rewrite(body, scope, index), value=name))
                chunks.append(chunk)
                continue
            if decl.kind == "fn" and block_check.exported(decl):
                _, parameters, result, _ = decl.args
                pending = [result, *(p.args[0] for p in parameters.args)]
                seen = set()
                while pending:
                    ty = pending.pop()
                    if ty.value in self.structs and ty.value not in seen:
                        seen.add(ty.value)
                        pending.extend(f.args[0] for f in self.structs[ty.value].args)
                    if ty.kind == "apply_type":
                        raise Diagnostic("E_GENERIC", "a generic struct cannot cross the export boundary",
                                         ty.span)
            chunks.append((self.rewrite(decl, {}, index),))
        return replace(self.module, args=tuple(decl for chunk in reversed(chunks) for decl in chunk))


def lower(modules):
    """Check parsed module sources, retaining spans through specialization."""
    if not any(node.kind in _SURFACE for node in _walk(modules)):
        return block_check.lower(modules)
    names = _Names(modules)
    concrete = tuple(_Module(module, names).lower() for module in modules)
    try:
        return block_check.lower(concrete)
    except Diagnostic as error:
        localized = names.diagnose(error)
        if localized is error:
            raise
        raise localized from error
