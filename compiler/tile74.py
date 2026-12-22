"""Experimental, exact integer tile reductions for Wootz's compute profile."""
import argparse
from dataclasses import dataclass
from pathlib import Path
from itertools import islice
import struct
import sys

from .block_parse import _Parser
from .model import Diagnostic


BLOCK = 128
MAX_AXIS = 65536
MAX_AREA = 4194304
BENCH = Path(__file__).parent / "bench"
SOURCES = ("box74.wz", "linear74.wz")


@dataclass(frozen=True)
class Tile:
    """One bounded sequence of scalar terms per output, one exact sum."""
    name: str
    element: str
    output: str
    terms: str
    accumulator: str
    finish: str


def verify(tile: Tile) -> None:
    if type(tile) is not Tile or any(type(x) is not str for x in vars(tile).values()):
        raise ValueError("E_TILE_TYPE: invalid reduction")
    if tile.accumulator != "i32":
        raise ValueError("E_TILE_ACC: exact i32 accumulation required")
    if tile.terms == "crop3":
        contract = ("box3", "u8", "u8", "floor_mean")
        bound = 9 * 255
    elif tile.terms == "products":
        contract = ("linear_i8", "i8", "i32", "identity")
        bound = MAX_AXIS * 128**2
    else:
        raise ValueError("E_TILE_TERMS: unsupported sequence")
    if (tile.name, tile.element, tile.output, tile.finish) != contract:
        raise ValueError("E_TILE_TYPE: mismatched input, output or finish")
    # Triangle inequality bounds even partial sums after reassociation.
    if bound > 2**31 - 1:
        raise ValueError("E_TILE_OVERFLOW: unsafe accumulator")


class _TileParser(_Parser):
    def _expect(self, token: str, code: str):
        if self.at.text != token:
            raise Diagnostic(code, f"expected '{token}'", self.at.span)
        self._take(token)

    def _binding(self, name: str, effect: str) -> str:
        self._expect(name, "E_TILE_BINDING")
        self._take(":")
        self._expect(effect, "E_TILE_EFFECT")
        self._take("[")
        element = self._take().text
        self._take("]")
        return element

    def lower(self) -> Tile:
        self._take("kernel")
        entry = self._name()
        self._take("(")
        element = self._binding("a", "read")
        self._take(",")
        output = self._binding("out", "write")
        self._take(")")
        self._take("{")
        self._expect("out", "E_TILE_EFFECT")
        self._take("[")
        self._expect("i", "E_TILE_BOUNDS")
        self._take("]")
        self._take("=")
        finish = "identity"
        if self.at.text == "floor_mean":
            finish = self._take().text
            self._take("(")
        self._take("tile_sum")
        self._take("[")
        self._expect("i32", "E_TILE_ACC")
        self._take("]")
        self._take("(")
        terms = self._take()
        if terms.text not in ("crop3", "products"):
            raise Diagnostic("E_TILE_TERMS", "expected crop3 or products", terms.span)
        self._take("(")
        if terms.text == "products":
            self._take("row")
            self._take("(")
        self._expect("a", "E_TILE_BINDING")
        self._take(",")
        self._expect("i", "E_TILE_BOUNDS")
        self._expect(")", "E_TILE_BOUNDS")
        if terms.text == "products":
            self._take(",")
            self._take("tail")
            self._take("(")
            self._expect("a", "E_TILE_BINDING")
            self._take(")")
            self._take(")")
        self._take(")")
        if finish != "identity":
            self._take(")")
        self._take(";")
        self._expect("}", "E_TILE_EFFECT")
        if self.at.text:
            raise self._syntax("end of input")
        tile = Tile(entry.text, element, output, terms.text, "i32", finish)
        try:
            verify(tile)
        except ValueError as exc:
            code, msg = str(exc).split(": ", 1)
            raise Diagnostic(code, msg, entry.span) from exc
        return tile


def compile_source(text: str, path: str = "<input>") -> Tile:
    return _TileParser(text, path).lower()


def _profiles():
    kernels = tuple(compile_source((BENCH / f).read_text(encoding="utf-8"), str(BENCH / f))
                    for f in SOURCES)
    if tuple(t.name for t in kernels) != ("box3", "linear_i8"):
        raise ValueError("E_TILE_BINDING: expected box3 and linear_i8 in order")
    return kernels


def check_shape(kind: str, rows: int, cols: int) -> tuple[int, int, int]:
    """Return exact input bytes, output bytes and 1-D block count before allocation."""
    if type(kind) is not str or kind not in ("box3", "linear_i8"):
        raise ValueError("E_TILE_BINDING: unknown entry")
    if not all(type(n) is int and 1 <= n <= MAX_AXIS for n in (rows, cols)) or rows*cols > MAX_AREA:
        raise ValueError("E_TILE_BOUNDS: invalid shape")
    size = rows * cols
    if kind == "box3":
        return size, size, (size + BLOCK - 1) // BLOCK
    return size + cols, 4 * rows, rows


def interpret(tile: Tile, data: bytes, rows: int, cols: int, *, width: int = BLOCK) -> bytes:
    """Evaluate packed inputs as ordered tiles. Exact sums permit parallel reassociation."""
    verify(tile)
    expected, length, _ = check_shape(tile.name, rows, cols)
    if type(data) is not bytes or len(data) != expected:
        raise ValueError("E_TILE_SIZE: input length mismatch")
    if type(width) is not int or not 1 <= width <= 4096:
        raise ValueError("E_TILE_WIDTH: expected 1 to 4096 terms")
    view = memoryview(data).cast("b" if tile.element == "i8" else "B")

    def sequence(i):
        if tile.terms == "products":
            for j in range(cols):
                yield view[i*cols+j] * view[rows*cols+j]
        else:
            y, x = divmod(i, cols)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    if 0 <= y+dy < rows and 0 <= x+dx < cols:
                        yield view[(y+dy)*cols+x+dx]

    output = bytearray(length)
    for i in range(rows if tile.terms == "products" else rows*cols):
        terms = sequence(i)
        total = count = 0
        while part := tuple(islice(terms, width)):
            total += sum(part)
            count += len(part)
        if tile.finish == "floor_mean":
            output[i] = total // count
        else:
            struct.pack_into("<i", output, 4*i, total)
    return bytes(output)


def _cpu(tile: Tile) -> str:
    verify(tile)
    if tile.terms == "products":
        return """
void wz74_mv(const int8_t *input, int32_t *restrict out, uint32_t rows, uint32_t cols)
{
    const int8_t *vector = input + rows*cols;
    for (uint32_t i = 0; i < rows; ++i) {
        const int8_t *row = input + i*cols;
        int32_t sum = 0;
        for (uint32_t j = 0; j < cols; ++j)
            sum += (int32_t)row[j] * (int32_t)vector[j];
        out[i] = sum;
    }
}
"""
    # Interior and cropped boundaries implement exactly the same sum and count.
    terms = [f"(int32_t){row}[{x}]" for row in ("top", "mid", "bot")
             for x in ("x-1", "x", "x+1")]
    return """
static uint8_t wz74_edge(const uint8_t *a, uint32_t rows, uint32_t cols,
                         uint32_t y, uint32_t x)
{
    int32_t sum = 0, count = 0;
    for (uint32_t j = y - (y != 0); j < rows && j <= y+1; ++j)
        for (uint32_t k = x - (x != 0); k < cols && k <= x+1; ++k) {
            sum += a[j*cols+k];
            ++count;
        }
    return (uint8_t)(sum / count);
}

void wz74_box(const uint8_t *input, uint8_t *restrict out, uint32_t rows, uint32_t cols)
{
    for (uint32_t y = 0; y < rows; ++y) {
        uint8_t *dest = out + cols*y;
        if (y == 0 || y+1 == rows || cols < 3) {
            for (uint32_t x = 0; x < cols; ++x)
                dest[x] = wz74_edge(input, rows, cols, y, x);
            continue;
        }
        dest[0] = wz74_edge(input, rows, cols, y, 0);
        const uint8_t *mid = input + y*cols, *top = mid-cols, *bot = mid+cols;
        for (uint32_t x = 1; x+1 < cols; ++x) {
            int32_t sum = """ + " + ".join(terms) + """;
            dest[x] = (uint8_t)(sum / 9);
        }
        dest[cols-1] = wz74_edge(input, rows, cols, y, cols-1);
    }
}
"""


def c11() -> bytes:
    return ("#include <stdint.h>\n" + "".join(map(_cpu, _profiles()))).encode("ascii")


def _window() -> str:
    """Emit nine predicated terms. Only successful loads contribute to the divisor."""
    body = """
    .reg .u32 %size, %i, %x, %last, %limit, %count, %term;
    .reg .u64 %width, %top, %mid, %bot;
    .reg .pred %left, %right, %up, %down, %use;
    mul.lo.u32 %size, %rows, %cols;
    mad.lo.u32 %i, %block, 128, %localid;
    setp.ge.u32 %stop, %i, %size;
    @%stop ret;
    rem.u32 %x, %i, %cols;
    sub.u32 %last, %cols, 1;
    sub.u32 %limit, %size, %cols;
    setp.ne.u32 %left, %x, 0;
    setp.ne.u32 %right, %x, %last;
    setp.ge.u32 %up, %i, %cols;
    setp.lt.u32 %down, %i, %limit;
    cvt.u64.u32 %width, %cols;
    mad.wide.u32 %mid, %i, 1, %src;
    sub.u64 %mid, %mid, 1;
    sub.u64 %top, %mid, %width;
    add.u64 %bot, %mid, %width;
    mov.u32 %count, 0;
"""
    for row, y in (("top", "up"), ("mid", ""), ("bot", "down")):
        for delta, x in (("", "left"), ("+1", ""), ("+2", "right")):
            pred = y or x
            if x and y:
                body += f"    and.pred %use, %{x}, %{y};\n"
                pred = "use"
            guard = f"@%{pred} " if pred else ""
            body += f"""    {guard}ld.global.u8 %term, [%{row}{delta}];
    {guard}add.s32 %sum, %sum, %term;
    {guard}add.u32 %count, %count, 1;
"""
    return body + """
    div.u32 %sum, %sum, %count;
    mad.wide.u32 %dst, %i, 1, %dst;
    st.global.u8 [%dst], %sum;
"""


def _products() -> str:
    """One block per row. A warp reduction then four disjoint shared partials."""
    body = """
    .shared .align 4 .s32 warp_sums[4];
    .reg .u32 %j, %base, %total, %warp, %lane, %slot, %align;
    .reg .u64 %row, %vec, %a, %b;
    .reg .s32 %lhs, %rhs, %peer;
    .reg .pred %more, %scalar, %writer;
    setp.ge.u32 %stop, %block, %rows;
    @%stop ret;
    mul.lo.u32 %base, %block, %cols;
    mul.lo.u32 %total, %rows, %cols;
    mad.wide.u32 %row, %base, 1, %src;
    mad.wide.u32 %vec, %total, 1, %src;
    cvt.u32.u64 %align, %src;
    or.b32 %align, %align, %cols;
    and.b32 %align, %align, 3;
    setp.ne.u32 %scalar, %align, 0;
    @%scalar bra BYTES;
    shl.b32 %j, %localid, 2;
    setp.ge.u32 %stop, %j, %cols;
    @%stop bra REDUCE;
PACKED:
    mad.wide.u32 %a, %j, 1, %row;
    mad.wide.u32 %b, %j, 1, %vec;
    ld.global.s32 %lhs, [%a];
    ld.global.s32 %rhs, [%b];
    dp4a.s32.s32 %sum, %lhs, %rhs, %sum;
    add.u32 %j, %j, 512;
    setp.lt.u32 %more, %j, %cols;
    @%more bra PACKED;
    bra REDUCE;
BYTES:
    mov.u32 %j, %localid;
    setp.ge.u32 %stop, %j, %cols;
    @%stop bra REDUCE;
SCALAR:
    mad.wide.u32 %a, %j, 1, %row;
    mad.wide.u32 %b, %j, 1, %vec;
    ld.global.s8 %lhs, [%a];
    ld.global.s8 %rhs, [%b];
    mad.lo.s32 %sum, %lhs, %rhs, %sum;
    add.u32 %j, %j, 128;
    setp.lt.u32 %more, %j, %cols;
    @%more bra SCALAR;
REDUCE:
"""
    for stride in (16, 8, 4, 2, 1):
        body += f"""    shfl.sync.down.b32 %peer, %sum, {stride}, 31, 0xffffffff;
    add.s32 %sum, %sum, %peer;
"""
    return body + """
    shr.u32 %warp, %localid, 5;
    and.b32 %lane, %localid, 31;
    setp.eq.u32 %writer, %lane, 0;
    mov.u32 %slot, warp_sums;
    mad.lo.u32 %slot, %warp, 4, %slot;
    @%writer st.shared.s32 [%slot], %sum;
    bar.sync 0;
    setp.ne.u32 %stop, %localid, 0;
    @%stop ret;
    ld.shared.s32 %sum, [warp_sums];
    ld.shared.s32 %peer, [warp_sums+4];
    ld.shared.s32 %lhs, [warp_sums+8];
    ld.shared.s32 %rhs, [warp_sums+12];
    add.s32 %sum, %sum, %peer;
    add.s32 %lhs, %lhs, %rhs;
    add.s32 %sum, %sum, %lhs;
    mad.wide.u32 %dst, %block, 4, %dst;
    st.global.s32 [%dst], %sum;
"""


def _device(tile: Tile) -> str:
    verify(tile)
    body = _products() if tile.terms == "products" else _window()
    return f"""
.visible .entry {tile.name}(
    .param .u64 input_ptr, .param .u64 output_ptr,
    .param .u32 height, .param .u32 width
)
.reqntid {BLOCK}, 1, 1
{{
    .reg .u64 %src, %dst;
    .reg .u32 %rows, %cols, %localid, %block;
    .reg .s32 %sum;
    .reg .pred %stop;
    ld.param.u64 %src, [input_ptr];
    ld.param.u64 %dst, [output_ptr];
    ld.param.u32 %rows, [height];
    ld.param.u32 %cols, [width];
    cvta.to.global.u64 %src, %src;
    cvta.to.global.u64 %dst, %dst;
    mov.u32 %localid, %tid.x;
    mov.u32 %block, %ctaid.x;
    mov.s32 %sum, 0;
{body}
    ret;
}}
"""


_HEADER = ".version 6.3\n.target sm_75\n.address_size 64\n"


def ptx() -> bytes:
    return (_HEADER + "".join(map(_device, _profiles()))).encode("ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("target", choices=("c11", "ptx"))
    parser.add_argument("--source", type=Path, help="emit only this checked tile")
    args = parser.parse_args()
    try:
        if args.source:
            kernel = compile_source(args.source.read_text(encoding="utf-8"), str(args.source))
            text = ("#include <stdint.h>\n" + _cpu(kernel) if args.target == "c11"
                    else _HEADER + _device(kernel))
            sys.stdout.buffer.write(text.encode("ascii"))
        else:
            sys.stdout.buffer.write(c11() if args.target == "c11" else ptx())
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
