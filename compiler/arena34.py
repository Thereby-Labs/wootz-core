"""Caller-provided byte arenas for verified Wootz units with lexical allocations."""
from .blocks import BUFFER, HEAP_TOO_LARGE
from .model import Diagnostic


def check(modules):
    # Moving an outer allocation into an inner scope breaks strict LIFO release.
    pending = list(modules)
    while pending:
        node = pending.pop()
        if node.ty == "[u32]":
            raise Diagnostic("E_ARENA", "byte arenas do not support u32 buffers", node.span)
        if node.kind == "call" and node.ty == BUFFER and node.value == "move":
            raise Diagnostic("E_ARENA", "arena allocations must stay in their owner block", node.span)
        pending.extend(node.args)


HELPER = """#include <string.h>
typedef struct wootz_buffer {
    uint8_t *data;
    uint64_t len;
    struct wootz_buffer *prev;
} wootz_buffer;
typedef struct { uint64_t remaining; wootz_buffer *top; uint8_t *next; } wootz_heap;
static inline uint32_t wootz_alloc(wootz_heap *heap, uint64_t n, wootz_buffer *out) {
    if (n > heap->remaining || n > SIZE_MAX || n > PTRDIFF_MAX)
        return UINT32_C(%d);
    *out = (wootz_buffer){n ? heap->next : NULL, n, heap->top};
    if (n) {
        memset(heap->next, 0, (size_t)n);
        heap->next += n;
    }
    heap->top = out;
    heap->remaining -= n;
    return 0;
}
static inline uint32_t wootz_release(wootz_heap *heap, wootz_buffer *mark, uint32_t status) {
    while (heap->top != mark) {
        wootz_buffer *b = heap->top;
        heap->top = b->prev;
        heap->remaining += b->len;
        if (b->len) heap->next = b->data;
    }
    return status;
}""" % HEAP_TOO_LARGE


def main():
    import argparse
    from . import block_c, compile_files
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--header", action="store_true")
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args()
    try:
        unit = compile_files(args.paths)
        if not unit or not hasattr(unit[0], "kind"):
            parser.error("arena mode requires modules")
        emit = block_c.emit_header if args.header else block_c.emit_c
        print(emit(unit, arena=True), end="")
    except Diagnostic as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
