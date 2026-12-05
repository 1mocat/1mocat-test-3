#!/usr/bin/env python3
"""Build write/data.comp for the range-coded LZ77 decompressor in decomp.c.

The decompressor (decomp.c) is the spec. Each compressed byte is a base-255
digit plus one (so the file never contains a 0 byte). A token stream is:

  count = get_integer(9, 0)          # number of tokens
  repeated count times:
    if get_bit(1) == 1:               # match
      distance = get_integer(5, 2) + 1
      length   = get_integer(2, 3) + 1
      copy `length` bytes from `distance` back
    else:                             # literal
      sign = get_bit(8)               # 0 positive, 1 negative
      mag  = get_integer(4, 9)
      emit the byte (1 - 2*sign) * mag

get_integer(off, ctx_param) uses base context ctx_param*99. It reads a unary
length (k zeros, then a one) on contexts base+off+1, base+off+2, ... and then
off+k payload bits on `base`. The integer value is result - 2^off, where
result is the binary number 1 followed by those payload bits.

printf("%s") stops at the first 0 byte, so the token stream ends with a
literal NUL that is not part of the visible output.
"""

from __future__ import annotations

import math
import os
import sys
from collections import defaultdict

RADIX = 255
# Contexts touched by decomp.c stay well below this.
MAX_CTX = 4096


class Encoder:
    """Direct integer range encoder matching decomp.c's get_bit()."""

    def __init__(self) -> None:
        self.lo = 0
        self.dec_range = 1
        self.rem = 0
        self.out: list[int] = []
        self.counts = [0] * (MAX_CTX * 2)

    def encode_bit(self, bit: int, ctx: int) -> None:
        if self.dec_range < RADIX:
            self.lo *= RADIX
            self.dec_range *= RADIX
            self.rem += 1

        c0 = self.counts[ctx * 2]
        c1 = self.counts[ctx * 2 + 1]
        total = c0 + c1 + 2
        split = self.dec_range * (c0 + 1) // total
        if bit == 0:
            if split <= 0:
                raise RuntimeError(f"bit 0 impossible in context {ctx} (range={self.dec_range})")
            self.dec_range = split
        else:
            if split >= self.dec_range:
                raise RuntimeError(f"bit 1 impossible in context {ctx}")
            self.lo += split
            self.dec_range -= split
        self.counts[ctx * 2 + bit] += 1
        self._emit()

    def _emit(self) -> None:
        while self.rem > 0:
            place = RADIX ** (self.rem - 1)
            if self.dec_range > place:
                return
            last = self.lo + self.dec_range - 1
            d_lo = self.lo // place
            d_hi = last // place
            if d_lo != d_hi:
                return
            if not 0 <= d_lo < RADIX:
                raise RuntimeError(f"digit out of range: {d_lo}")
            self.out.append(d_lo)
            self.lo -= d_lo * place
            self.rem -= 1

    def finish(self) -> bytes:
        digits = []
        x = self.lo
        for _ in range(self.rem):
            digits.append(x % RADIX)
            x //= RADIX
        if x != 0:
            raise RuntimeError("flush leftover above the digit window")
        digits.reverse()
        self.out.extend(digits)
        self.rem = 0
        self.lo = 0
        for d in self.out:
            if not 0 <= d < RADIX:
                raise RuntimeError(f"bad digit {d}")
        return bytes(d + 1 for d in self.out)


def encode_int(enc: Encoder, value: int, off: int, ctx_param: int) -> None:
    """Encode the integer `value`, which is what get_integer(off, ctx_param) returns."""
    if value < 0:
        raise ValueError(value)
    base = ctx_param * 99
    result = value + (1 << off)
    k = result.bit_length() - 1 - off
    if k < 0:
        raise ValueError((value, off, result))
    for i in range(k):
        enc.encode_bit(0, base + off + 1 + i)
    enc.encode_bit(1, base + off + 1 + k)
    nbits = off + k
    for i in range(nbits - 1, -1, -1):
        enc.encode_bit((result >> i) & 1, base)


def byte_to_signed(b: int) -> tuple[int, int]:
    """Return (sign_bit, magnitude) so decomp.c stores byte b in a char."""
    if b < 128:
        return 0, b
    return 1, 256 - b


def encode_tokens(tokens: list[tuple]) -> bytes:
    """tokens: ('lit', byte) or ('match', distance, length)."""
    enc = Encoder()
    encode_int(enc, len(tokens), 9, 0)
    for tok in tokens:
        if tok[0] == "lit":
            sign, mag = byte_to_signed(tok[1])
            enc.encode_bit(0, 1)
            enc.encode_bit(sign, 8)
            encode_int(enc, mag, 4, 9)
        elif tok[0] == "match":
            dist, length = tok[1], tok[2]
            if dist < 1 or length < 1:
                raise ValueError(tok)
            enc.encode_bit(1, 1)
            encode_int(enc, dist - 1, 5, 2)
            encode_int(enc, length - 1, 2, 3)
        else:
            raise ValueError(tok)
    return enc.finish()


# ---------------------------------------------------------------------------
# Python mirror of decomp.c, used to debug the encoder without a compiler.


def decode_tokens(blob: bytes) -> list[int]:
    digits = [b - 1 for b in blob]
    ptr = 0
    range_ = 1
    fraction = 0
    counts = [0] * (MAX_CTX * 2)

    def digit() -> int:
        nonlocal ptr
        if ptr >= len(digits):
            return 254  # (unsigned char)EOF - 1
        d = digits[ptr]
        ptr += 1
        return d

    def get_bit(ctx: int) -> int:
        nonlocal range_, fraction
        if range_ < RADIX:
            range_ *= RADIX
            fraction = fraction * RADIX + digit()
        c0 = counts[ctx * 2]
        c1 = counts[ctx * 2 + 1]
        split = range_ * (c0 + 1) // (c0 + c1 + 2)
        bit = 1 if fraction >= split else 0
        if bit:
            fraction -= split
            range_ -= split
        else:
            range_ = split
        counts[ctx * 2 + bit] += 1
        return bit

    def get_integer(off: int, ctx_param: int) -> int:
        subtract = 1 << off
        result = 1
        ctx = ctx_param * 99
        tmp = off
        while True:
            tmp += 1
            if get_bit(tmp + ctx):
                break
        tmp -= 1
        for _ in range(tmp):
            result = (result << 1) | get_bit(ctx)
        return result - subtract

    n = get_integer(9, 0)
    out: list[int] = []
    for _ in range(n):
        if get_bit(1):
            dist = get_integer(5, 2) + 1
            length = get_integer(2, 3) + 1
            if dist > len(out) or length < 1:
                raise RuntimeError(f"bad match dist={dist} len={length} at {len(out)}")
            start = len(out) - dist
            for i in range(length):
                out.append(out[start + i])
        else:
            sign = get_bit(8)
            mag = get_integer(4, 9)
            val = (1 - 2 * sign) * mag
            out.append(val & 0xFF)
    return out


# ---------------------------------------------------------------------------
# Parser. Tokens are chosen by optimal LZ77 parsing under the adaptive
# bit-cost model. A few frozen-model iterations capture how skewed the
# contexts become; the real encoder then produces the bytes.


def _int_bits(value: int, off: int, ctx_param: int) -> list[tuple[int, int]]:
    base = ctx_param * 99
    result = value + (1 << off)
    k = result.bit_length() - 1 - off
    bits = []
    for i in range(k):
        bits.append((0, base + off + 1 + i))
    bits.append((1, base + off + 1 + k))
    nbits = off + k
    for i in range(nbits - 1, -1, -1):
        bits.append(((result >> i) & 1, base))
    return bits


def _bit_cost(counts: list[int], bit: int, ctx: int) -> float:
    c0 = counts[ctx * 2]
    c1 = counts[ctx * 2 + 1]
    total = c0 + c1 + 2
    p = (counts[ctx * 2 + bit] + 1) / total
    return -math.log2(p)


def _apply_bits(counts: list[int], bits: list[tuple[int, int]]) -> float:
    cost = 0.0
    for bit, ctx in bits:
        cost += _bit_cost(counts, bit, ctx)
        counts[ctx * 2 + bit] += 1
    return cost


def _undo_bits(counts: list[int], bits: list[tuple[int, int]]) -> None:
    for bit, ctx in reversed(bits):
        counts[ctx * 2 + bit] -= 1


def literal_bits(byte: int) -> list[tuple[int, int]]:
    sign, mag = byte_to_signed(byte)
    return [(0, 1), (sign, 8)] + _int_bits(mag, 4, 9)


def match_prefix_bits(dist: int) -> list[tuple[int, int]]:
    return [(1, 1)] + _int_bits(dist - 1, 5, 2)


def match_len_bits(length: int) -> list[tuple[int, int]]:
    return _int_bits(length - 1, 2, 3)


def find_candidates(data: bytes, chain_limit: int = 250) -> list[list[tuple[int, int]]]:
    """For each position, Pareto (distance, max_length) matches, nearest first in spirit.

    A candidate is kept when its length is strictly longer than every closer match
    we already kept. Length-2 hits come from the most recent occurrence of that pair,
    extended as far as they go, so a close short copy is available even when the
    3-gram chain is full of longer far copies.
    """
    n = len(data)
    cands: list[list[tuple[int, int]]] = [[] for _ in range(n)]
    chains: dict[bytes, list[int]] = defaultdict(list)
    last2: dict[bytes, int] = {}

    def match_len(j: int, i: int) -> int:
        nlocal = n
        L = 0
        # Cap absurd scans; a full-file match is still allowed via the loop bound.
        limit = nlocal - i
        dj = j
        di = i
        while L < limit and data[dj + L] == data[di + L]:
            L += 1
        return L

    for i in range(n):
        best: list[tuple[int, int]] = []

        def consider(dist: int, L: int) -> None:
            if L < 2 or dist < 1:
                return
            # Dominated if some already-kept (closer, because we insert nearest first
            # only when the caller orders that way) match is at least as long.
            for d0, L0 in best:
                if d0 <= dist and L0 >= L:
                    return
            # Drop farther matches that this one strictly dominates.
            best[:] = [(d0, L0) for d0, L0 in best if not (dist <= d0 and L >= L0)]
            best.append((dist, L))

        if i + 2 <= n:
            key2 = data[i : i + 2]
            j2 = last2.get(key2)
            if j2 is not None:
                consider(i - j2, match_len(j2, i))
            last2[key2] = i

        if i + 3 <= n:
            key3 = data[i : i + 3]
            chain = chains[key3]
            seen = 0
            for j in reversed(chain):
                L = match_len(j, i)
                if L >= 3:
                    consider(i - j, L)
                seen += 1
                if seen >= chain_limit:
                    break
            chain.append(i)
        elif i + 2 <= n:
            pass

        # Nearest copy of this single byte, extended. Cheap and helps RLE / len-2.
        # (3-gram and 2-gram searches already cover most of these.)
        cands[i] = best
    return cands


def parse(data: bytes, rounds: int = 5, chain_limit: int = 250) -> list[tuple]:
    n = len(data)
    cands = find_candidates(data, chain_limit=chain_limit)
    # Precompute bit patterns for literals.
    lit_bits = [literal_bits(b) for b in range(256)]

    counts = [0] * (MAX_CTX * 2)
    best_tokens: list[tuple] | None = None
    best_size = None

    for rnd in range(rounds):
        tokens = _dp_parse(data, cands, counts, lit_bits)
        blob = encode_tokens(tokens)
        # Train the frozen model on the adaptive frequencies of this parse,
        # but keep a blend with the empty model so the start of the file,
        # where contexts are still uniform, is not priced as if it were the end.
        trained = [0] * (MAX_CTX * 2)
        _replay_into(trained, tokens)
        if rnd == 0:
            counts = trained
        else:
            # Blend toward the trained counts. Later rounds trust the model more.
            # Using the raw trained counts overprices early symbols; scaling
            # them down keeps the early uniform regime from being ignored
            # without throwing away the skew we measured.
            scale_num, scale_den = rnd, rnd + 1
            counts = [c * scale_num // scale_den for c in trained]
        print(
            f"round {rnd}: tokens={len(tokens)} bytes={len(blob)} "
            f"est_model_mass={sum(trained)}",
            file=sys.stderr,
        )
        if best_size is None or len(blob) < best_size:
            best_size = len(blob)
            best_tokens = tokens
    assert best_tokens is not None
    return best_tokens


def _replay_into(counts: list[int], tokens: list[tuple]) -> None:
    for tok in tokens:
        if tok[0] == "lit":
            _apply_bits(counts, literal_bits(tok[1]))
        else:
            _apply_bits(counts, match_prefix_bits(tok[1]))
            _apply_bits(counts, match_len_bits(tok[2]))


def _dp_parse(
    data: bytes,
    cands: list[list[tuple[int, int]]],
    base_counts: list[int],
    lit_bits: list[list[tuple[int, int]]],
) -> list[tuple]:
    """Optimal parse under a frozen probability model (base_counts).

    The model does not adapt *inside* the DP — adaptation is captured by
    retraining base_counts between rounds. Costs are still computed by
    walking each token's bits in order against a scratch copy, so the bits
    inside one token condition each other.
    """
    n = len(data)
    INF = 1e100
    dp = [INF] * (n + 1)
    dp[0] = 0.0
    # back[i] = (prev_pos, token) for the best way to produce the prefix of length i
    back: list[tuple | None] = [None] * (n + 1)

    # Scratch counts. We copy base once per position (not per edge).
    for i in range(n):
        if dp[i] >= INF / 2:
            continue
        counts = base_counts.copy()
        base_cost = dp[i]

        # Literal.
        bits = lit_bits[data[i]]
        cost = base_cost + _apply_bits(counts, bits)
        if cost < dp[i + 1]:
            dp[i + 1] = cost
            back[i + 1] = (i, ("lit", data[i]))
        _undo_bits(counts, bits)

        for dist, maxlen in cands[i]:
            prefix = match_prefix_bits(dist)
            pcost = _apply_bits(counts, prefix)
            # Length encoding only gets more specific as L grows; try every L.
            # Undo length bits between iterations so each L is priced from the
            # post-offset state.
            for L in range(2, maxlen + 1):
                lb = match_len_bits(L)
                lcost = _apply_bits(counts, lb)
                total = base_cost + pcost + lcost
                end = i + L
                if total < dp[end]:
                    dp[end] = total
                    back[end] = (i, ("match", dist, L))
                _undo_bits(counts, lb)
            _undo_bits(counts, prefix)

    if back[n] is None:
        raise RuntimeError("parse failed to cover input")
    tokens: list[tuple] = []
    pos = n
    while pos > 0:
        prev, tok = back[pos]
        tokens.append(tok)
        step = 1 if tok[0] == "lit" else tok[2]
        if prev != pos - step:
            raise RuntimeError("bad backpointer")
        pos = prev
    tokens.reverse()
    return tokens


def tokens_cover(tokens: list[tuple], data: bytes) -> bool:
    out = bytearray()
    for tok in tokens:
        if tok[0] == "lit":
            out.append(tok[1])
        else:
            dist, length = tok[1], tok[2]
            if dist > len(out):
                return False
            for i in range(length):
                out.append(out[-dist])
    return bytes(out) == data


def compress(data: bytes) -> bytes:
    # Trailing NUL so decomp.c's printf("%s") stops. It is not written to stdout.
    payload = data + b"\x00"
    tokens = parse(payload)
    if not tokens_cover(tokens, payload):
        raise RuntimeError("token stream does not reproduce the payload")
    blob = encode_tokens(tokens)
    decoded = bytes(b & 0xFF for b in decode_tokens(blob))
    if decoded != payload:
        raise RuntimeError("python roundtrip mismatch")
    return blob


def main() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "data.txt")
    dst = os.path.join(here, "data.comp")
    data = open(src, "rb").read()
    blob = compress(data)
    with open(dst, "wb") as f:
        f.write(blob)
    print(f"wrote {dst} ({len(blob)} bytes)")


if __name__ == "__main__":
    main()
