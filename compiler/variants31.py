"""Project typed variants onto W-25/W-30 ownership control flow."""
from dataclasses import replace

from .blocks import Node


def ownership_tree(module: Node) -> Node:
    """Preserve every read, move, exit and origin without generating runtime code.

    A stored borrowed enum comes from a call or alias with one declared
    origin. Its active slice, if any, has that same root. A constructor
    returning scalar data or no payload passes no views to the caller.
    """
    enums = {d.value: d for d in module.args if d.kind == "enum"}
    if not enums:
        return module
    borrowed = {name for name, d in enums.items() if any(v.ty == "[]u8" for v in d.args)}

    def project(node):
        if node.kind == "match":
            expr, *arms = node.args
            subject = project(expr)
            paths = []
            for arm in arms:
                *binding, body = arm.args
                body = project(body)
                if binding and binding[0].ty == "[]u8":
                    # Only this arm introduces a view. Its initializer is a
                    # provenance witness, never a second runtime evaluation.
                    var, = binding
                    args = (Node("mode", "let", (), var.span),
                            Node("type", "[]u8", (), var.span), subject)
                    loan = Node("bind", var.value, args, var.span, "[]u8")
                    body = replace(body, args=(loan, *body.args))
                paths.append(body)
            if len(paths) == 1:
                # The unreachable alternative has no moves or reads.
                end = Node("return", "", (Node("bool", "false", (), node.span, "bool"),), node.span)
                paths.append(Node("block", "", (end,), node.span))

            def branches(items):
                if len(items) == 1:
                    return items[0]
                mid = len(items) // 2
                args = (subject, branches(items[:mid]), branches(items[mid:]))
                return Node("block", "", (Node("if", "", args, node.span),), node.span)

            return branches(paths).args[0]

        args = tuple(map(project, node.args))
        if node.ty in borrowed:
            if node.kind == "call" and node.value.startswith(node.ty + "::"):
                return args[0] if args else Node("bool", "false", (), node.span, "bool")
            return replace(node, ty="[]u8", args=args)
        return replace(node, args=args)

    return project(module)
