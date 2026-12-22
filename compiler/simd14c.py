"""Opt-in C11 lowering of verified byte reductions. No ISA annotations in Wootz."""
import argparse
from dataclasses import replace
from pathlib import Path
import sys

from . import base14, block_c, compile_files, emit_c as generic, tile74
from .blocks import Node


# A cross-compiler selects the target, never the CPU running this Python process.
# There is no implicit runtime dispatch to a higher ISA.
_HEADER = """#if defined(__AVX2__)
#include <immintrin.h>
#endif
"""


def _terms(loop, sites, params):
    """Recognize acc' = acc + sum(coefficient * widened byte) modulo 2^64."""
    lo, hi, body = loop.args
    if lo.kind != "number" or int(lo.value) or len(body.args) != 1:
        return
    store, = body.args
    if store.kind != "set":
        return
    dest, expr = store.args
    if dest.kind != "name" or dest.ty != "u64":
        return
    terms = []
    # Only ordinary wrapping operations. Checked add/mul might trap even if
    # reduction modulo 2^64 would produce the desired final numerical result.
    while expr.kind == "binary" and expr.value == "+" and expr.ty == "u64":
        expr, term = expr.args
        weight = 1
        if term.kind == "binary" and term.value == "*" and term.ty == "u64":
            term, scale = term.args
            if term.kind == "number":
                term, scale = scale, term
            if scale.kind != "number":
                return
            weight = int(scale.value)
        if term.kind != "call" or term.value != "u64":
            return
        read, = term.args
        if read.kind != "index" or read.ty != "u8":
            return
        source, index = read.args
        if source.kind != "name" or source.ty != "[]u8" or source.value not in params:
            return
        if id(read) in sites:
            name, plane, _ = sites[id(read)]
        elif (hi.kind == "call" and hi.value == "len" and hi.args[0].kind == "name"
              and hi.args[0].value == source.value and index.kind == "name"
              and index.value == loop.value):
            name, plane = source.value, 0
        else:
            return
        terms.append((name, plane, weight))
    if (1 <= len(terms) <= 8 and expr.kind == "name" and expr.value == dest.value):
        return dest.value, terms[::-1]


def _reduction(acc, streams, length):
    """Emit one lane accumulator per weighted summand and one scalar tail."""
    yield "{"
    yield f"    const uint64_t n = {length};"
    yield "    uint64_t j = 0;"
    for i, (src, plane, _) in enumerate(streams):
        yield (f"    const uint8_t *const a{i} = n ? {src}.data + "
               f"UINT64_C({plane}) * n : {src}.data;")
    yield "#if defined(__AVX2__)"
    yield "    const __m256i z = _mm256_setzero_si256();"
    for i in range(len(streams)):
        yield f"    __m256i lanes{i} = z;"
    yield "    for (; n - j >= 32; j += 32) {"
    for i in range(len(streams)):
        yield f"        const __m256i b{i} = _mm256_loadu_si256((const __m256i_u *)(a{i} + j));"
        yield f"        lanes{i} = _mm256_add_epi64(lanes{i}, _mm256_sad_epu8(z, b{i}));"
    yield "    }"
    # For sparse weights, combine shifted vectors before a single horizontal sum.
    yield "    uint64_t tmp[4];"
    if all(weight.bit_count() <= 2 for _, _, weight in streams):
        yield "    __m256i total = z;"
        for i, (_, _, weight) in enumerate(streams):
            for bit in range(weight.bit_length()):
                if weight & (1 << bit):
                    yield f"    total = _mm256_add_epi64(total, _mm256_slli_epi64(lanes{i}, {bit}));"
        yield "    _mm256_storeu_si256((__m256i_u *)tmp, total);"
        yield f"    {acc} += tmp[0]+tmp[1]+tmp[2]+tmp[3];"
    else:
        for i, (_, _, weight) in enumerate(streams):
            yield f"    _mm256_storeu_si256((__m256i_u *)tmp, lanes{i});"
            yield f"    {acc} += UINT64_C({weight}) * (tmp[0]+tmp[1]+tmp[2]+tmp[3]);"
    yield "#endif"
    yield "    for (; j < n; ++j) {"
    for i, (_, _, weight) in enumerate(streams):
        yield f"        {acc} += UINT64_C({weight}) * a{i}[j];"
    yield "    }"
    yield "}"


class _Reduction(block_c._Function):
    def statements(self, body, pad):
        # Keep the original ownership block intact whenever it may own storage.
        if self.heap or body is not self.fn.args[3]:
            return super().statements(body, pad)
        sites = base14.plan(self.fn)
        params = {p.value for p in self.fn.args[1].args}
        for stmt in body.args:
            plan = _terms(stmt, sites.get(id(stmt), {}), params) if stmt.kind == "for" else None
            if plan is None:
                super().statements(replace(body, args=(stmt,)), pad)
                continue
            acc, terms = plan
            self.count += 1
            streams = [(self.names[name], k, w) for name, k, w in terms]
            self.lines.extend(pad + line for line in
                              _reduction(self.names[acc], streams, self.expr(stmt.args[1])))


def emit_c(modules, *, decisions=None):
    """Retain the public ABI, verification, guards and portable default lowering."""
    if not modules or type(modules[0]) is not Node:
        return generic(modules)
    functions = {}

    def lower(unit, module, fn):
        function = _Reduction(unit, module, fn)
        function.count = 0
        functions[f"{module}::{fn.value}"] = function
        return function

    code = block_c._emit_c(modules, lower)
    counts = {k: f.count for k, f in functions.items()}
    if decisions is not None:
        decisions.update(counts)
    return (_HEADER if any(counts.values()) else "") + code


_MV = """
static inline __m256i wz14c_sign(const int8_t *p) {
    return _mm256_cvtepi8_epi16(_mm_loadu_si128((const __m128i_u *)p));
}
static inline int32_t wz14c_sum(__m256i lanes) {
    __m128i s = _mm_add_epi32(_mm256_castsi256_si128(lanes), _mm256_extracti128_si256(lanes, 1));
    s = _mm_add_epi32(s, _mm_srli_si128(s, 8));
    s = _mm_add_epi32(s, _mm_srli_si128(s, 4));
    return _mm_cvtsi128_si32(s);
}
void wz74_mv(const int8_t *input, int32_t *restrict out, uint32_t rows, uint32_t cols) {
    const int8_t *v = input + rows*cols;
    uint32_t y = 0;
"""


def _dot():
    # Keep one vector operand live across a block of rows. The last rows
    # (including a single vector product) follow exactly the same algebra.
    yield _MV
    for block in (4, 1):
        yield f"    for (; rows - y >= {block}; y += {block}) {{"
        yield "        uint32_t j = 0;"
        for i in range(block):
            yield f"        const int8_t *row{i} = input + (y + {i}) * cols;"
            yield f"        __m256i s{i} = _mm256_setzero_si256();"
        yield "        for (; cols - j >= 16; j += 16) {"
        yield "            const __m256i b = wz14c_sign(v + j);"
        for i in range(block):
            yield f"            s{i} = _mm256_add_epi32(s{i}, _mm256_madd_epi16(wz14c_sign(row{i} + j), b));"
        yield "        }"
        for i in range(block):
            yield f"        int32_t a{i} = wz14c_sum(s{i});"
        yield "        for (; j < cols; ++j) {"
        for i in range(block):
            yield f"            a{i} += row{i}[j] * v[j];"
        yield "        }"
        for i in range(block):
            yield f"        out[y + {i}] = a{i};"
        yield "    }"
    yield "}"


_BOX = """
static inline __m256i wz14c_pixels(const uint8_t *p) {
    return _mm256_cvtepu8_epi16(_mm_loadu_si128((const __m128i_u *)p));
}
void wz74_box(const uint8_t *input, uint8_t *restrict out, uint32_t rows, uint32_t cols) {
    for (uint32_t y = 0; y < rows; ++y) {
        uint8_t *dest = out + cols*y;
        uint32_t x = 0;
        if (y != 0 && y + 1 < rows && cols >= 3) {
            dest[x++] = wz74_edge(input, rows, cols, y, 0);
            for (; x + 16 < cols; x += 16) {
                __m256i sum = _mm256_setzero_si256();
                for (uint32_t i = y-1; i <= y+1; ++i) {
                    const uint8_t *p = input + cols*i + x;
                    const __m256i sides = _mm256_add_epi16(wz14c_pixels(p-1), wz14c_pixels(p+1));
                    sum = _mm256_add_epi16(sum, _mm256_add_epi16(sides, wz14c_pixels(p)));
                }
                const __m256i mean = _mm256_mulhi_epu16(sum, _mm256_set1_epi16(7282));
                const __m128i bytes = _mm_packus_epi16(_mm256_castsi256_si128(mean),
                                                        _mm256_extracti128_si256(mean, 1));
                _mm_storeu_si128((__m128i_u *)(dest+x), bytes);
            }
            const uint8_t *mid = input + y*cols, *top = mid-cols, *bot = mid+cols;
            for (; x + 1 < cols; ++x) {
                unsigned sum = top[x-1] + top[x] + top[x+1] + mid[x-1] + mid[x] + mid[x+1]
                             + bot[x-1] + bot[x] + bot[x+1];
                dest[x] = (uint8_t)(sum / 9);
            }
        }
        for (; x < cols; ++x) dest[x] = wz74_edge(input, rows, cols, y, x);
    }
}
"""


def tile_c(*tiles):
    """Same private prevalidated shape, storage and alignment contract as W-74."""
    parts = ["#include <stdint.h>", _HEADER]
    for tile in tiles:
        tile74.verify(tile)
        portable = tile74._cpu(tile)
        if tile.terms == "products":
            special = "\n".join(_dot())
        else:
            # Share the existing cropped-edge helper in both preprocessor arms.
            edge, marker, body = portable.partition("void wz74_box(")
            if not marker:
                raise ValueError("E_SIMD_EDGE: missing reference helper")
            parts.append(edge)
            portable = marker + body
            special = _BOX
        parts.extend(["#if defined(__AVX2__)", special, "#else", portable, "#endif"])
    return "\n".join(parts) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("sources", type=Path, nargs="+")
    parser.add_argument("--tile", action="store_true")
    args = parser.parse_args()
    try:
        if args.tile:
            tiles = [tile74.compile_source(p.read_text(encoding="utf-8"), str(p)) for p in args.sources]
            if len({t.name for t in tiles}) != len(tiles):
                raise ValueError("E_SIMD_DUPLICATE: repeated tile")
            sys.stdout.write(tile_c(*tiles))
        else:
            sys.stdout.write(emit_c(compile_files(args.sources)))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
