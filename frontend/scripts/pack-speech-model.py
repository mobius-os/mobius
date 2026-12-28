#!/usr/bin/env python3
"""Pack one of Kyutai's Pocket TTS checkpoints for Möbius's speech engine.

  python scripts/pack-speech-model.py model.safetensors out.packed [--bits 5] [--unpacked out.gguf]
                                      [--decoder small-model.safetensors]
  python scripts/pack-speech-model.py voice.safetensors out.packed --voice
  python scripts/pack-speech-model.py model.safetensors out.packed --encoder
  python scripts/pack-speech-model.py english.safetensors german.safetensors ... out.bin --prompts

Needs torch, safetensors, numpy and gguf. Writes the file that
`src/lib/speech/speechModelPacking.js` unpacks (its header comment describes the
format), and optionally the GGUF it unpacks to, which must match byte for byte.

The transformer's weights are rounded to `--bits` bits and every other large
tensor to 8, each block of 32 with its own best-fitting scale. The encoder and
the speaker projection are left out: they only serve voice copying.

`--decoder` takes the audio decoder from another checkpoint. Kyutai's models all
share one audio code, so the light decoder of their small English models speaks
every language as well as the original, in a quarter of the size and about half
the time. The model's config must then describe that decoder.

`--voice` packs a precomputed voice (its float32 caches) to 8 bits a number.

`--encoder` packs only what turns a recording into a voice, to 8 bits a number.
The checkpoint must hold a real encoder: Kyutai publishes most of them with it
zeroed. `--prompts` collects what each language needs to continue a copied voice,
its prompt's first row and its speaker projection, as float16 in the order given:
33 rows of 1024 per language (`src/lib/speech/voiceCopy/voicePrint.js` reads it).
"""

import argparse
import json
import re
import struct
import tempfile
from pathlib import Path

import gguf
import numpy as np
import torch
from safetensors.torch import load_file, save

BLOCK = 32
TYPES = gguf.GGMLQuantizationType
QUANTIZED = re.compile(
  r"flow_lm\.transformer\.layers\.\d+\.(linear[12]|self_attn\.(in|out)_proj)\.weight$"
)
ENCODER = ("mimi.encoder", "mimi.downsample")
COPYING_ONLY = (*ENCODER, "flow_lm.speaker_proj_weight")
# The scale and its codes, per block, by packed kind.
PACKED_BLOCK = {"q4": 18, "q5": 22, "q6": 26, "b8": 34, "f8": 34}


def fit_blocks(tensor: torch.Tensor, bits: int) -> tuple[torch.Tensor, torch.Tensor]:
  """Codes in [-2^(bits-1), 2^(bits-1) - 1] and the scale with the least squared
  error for each block of 32."""
  top = 2 ** (bits - 1)
  blocks = tensor.reshape(-1, BLOCK)
  peak = blocks.gather(1, blocks.abs().argmax(1, keepdim=True))
  best = scales = errors = None
  for factor in torch.linspace(0.70, 1.12, 22):
    first = -peak / top * factor
    first = torch.where(first == 0, torch.ones_like(first), first)
    codes = (blocks / first).round().clamp(-top, top - 1)
    power = (codes * codes).sum(1, keepdim=True)
    scale = torch.where(
      power == 0, first, (codes * blocks).sum(1, keepdim=True) / power.clamp(min=1e-9)
    )
    scale = torch.where(scale == 0, first, scale)
    codes = (blocks / scale).round().clamp(-top, top - 1)
    error = ((codes * scale - blocks) ** 2).sum(1, keepdim=True)
    if best is None:
      best, scales, errors = codes, scale, error
      continue
    better = error < errors
    best = torch.where(better, codes, best)
    scales = torch.where(better, scale, scales)
    errors = torch.where(better, error, errors)
  return best + 0.0, scales  # A packed code has no negative zero.


def half(values: torch.Tensor) -> np.ndarray:
  return values.numpy().astype("<f2")


def packed_blocks(scales: np.ndarray, codes: np.ndarray, bits: int) -> bytes:
  """Each block's f16 scale, then its codes as `bits`-bit numbers, low bits first."""
  if bits == 8:
    body = codes.astype(np.int8).view(np.uint8)
  else:
    unsigned = (codes + 2 ** (bits - 1)).astype(np.uint8)
    spread = (unsigned[:, :, None] >> np.arange(bits, dtype=np.uint8)) & 1
    body = np.packbits(spread.reshape(len(codes), -1), axis=1, bitorder="little")
  head = scales.view(np.uint8).reshape(-1, 2)
  return np.concatenate([head, body], axis=1).tobytes()


def packed_file(whole: bytes, payloads: list[tuple[int, int, str, int, bytes]]) -> bytes:
  """`whole` with each `(start, bytes, kind, count, data)` range replaced by its packed data."""
  parts: list[list] = []
  body: list[bytes] = []
  at = 0

  def raw(until: int) -> None:
    if until > at:
      parts.append(["raw", until - at])
      body.append(whole[at:until])

  for start, size, kind, count, data in sorted(payloads):
    if len(data) != count * PACKED_BLOCK[kind]:
      raise SystemExit(f"{kind} at {start}: packed to an unexpected size")
    raw(start)
    parts.append([kind, count])
    body.append(data)
    at = start + size
  raw(len(whole))
  header = json.dumps({"bytes": len(whole), "parts": parts}, separators=(",", ":")).encode()
  return b"MPK1" + struct.pack("<I", len(header)) + header + b"".join(body)


def pack_floats(tensors: dict[str, torch.Tensor]) -> bytes:
  tensors = {name: value.float().contiguous() if value.is_floating_point() else value
             for name, value in tensors.items()}
  whole = save(tensors)
  length = struct.unpack("<Q", whole[:8])[0]
  payloads = []
  for name, entry in json.loads(whole[8:8 + length]).items():
    if entry.get("dtype") != "F32" or tensors[name].numel() < 4096 or tensors[name].numel() % BLOCK:
      continue
    codes, scales = fit_blocks(tensors[name], 8)
    start, end = (8 + length + offset for offset in entry["data_offsets"])
    payloads.append((start, end - start, "f8", len(codes), packed_blocks(half(scales), codes.numpy(), 8)))
  return packed_file(whole, payloads)


def pack_encoder(source: Path) -> bytes:
  tensors = {name: value for name, value in load_file(str(source)).items() if name.startswith(ENCODER)}
  if not tensors or not all(value.abs().max() > 0 for value in tensors.values()):
    raise SystemExit(f"{source}: this checkpoint's encoder is empty")
  return pack_floats(tensors)


def prompts(sources: list[Path]) -> bytes:
  rows = []
  for source in sources:
    weights = load_file(str(source))
    first = weights["flow_lm.bos_before_voice"].float().reshape(1, -1)
    rows.append(torch.cat([first, weights["flow_lm.speaker_proj_weight"].float().T]))
  return half(torch.stack(rows)).tobytes()


def pack(source: Path, bits: int, unpacked: Path, decoder: Path | None = None) -> bytes:
  writer = gguf.GGUFWriter(str(unpacked), "pocket-tts")
  payloads: dict[str, tuple[str, int, bytes]] = {}
  weights = load_file(str(source))
  if decoder:
    weights = {name: value for name, value in weights.items() if not name.startswith("mimi.")}
    weights |= {name: value for name, value in load_file(str(decoder)).items() if name.startswith("mimi.")}
  for name, value in weights.items():
    if name.startswith(COPYING_ONLY):
      continue
    tensor = value.float()
    shape = tuple(tensor.shape)
    if QUANTIZED.search(name):
      codes, scales = fit_blocks(tensor, bits)
      shift = 2 ** (8 - bits)
      stored = half(scales / shift)
      block = np.zeros((len(codes), 34), np.uint8)
      block[:, :2] = stored.view(np.uint8).reshape(-1, 2)
      block[:, 2:] = (codes * shift).numpy().astype(np.int8).view(np.uint8)
      writer.add_tensor(name, block.reshape(shape[0], -1), raw_dtype=TYPES.Q8_0)
      payloads[name] = (f"q{bits}", len(codes), packed_blocks(stored, codes.numpy(), bits))
      continue
    if tensor.ndim >= 2 and tensor.numel() >= 4096 and tensor.numel() % BLOCK == 0:
      codes, scales = fit_blocks(tensor, 8)
      stored = half(scales)
      tensor = (codes * torch.from_numpy(stored.astype(np.float32))).reshape(shape)
      payloads[name] = ("b8", len(codes), packed_blocks(stored, codes.numpy(), 8))
    data = tensor.to(torch.bfloat16).contiguous().view(torch.uint8).numpy()
    writer.add_tensor(name, data.reshape(*shape[:-1], -1), raw_dtype=TYPES.BF16)
  writer.write_header_to_file()
  writer.write_kv_data_to_file()
  writer.write_tensors_to_file()
  writer.close()

  tensors = gguf.GGUFReader(str(unpacked)).tensors
  return packed_file(unpacked.read_bytes(), [
    (int(tensor.data_offset), int(tensor.n_bytes), *payloads[tensor.name])
    for tensor in tensors if tensor.name in payloads
  ])


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument("source", type=Path, nargs="+")
  parser.add_argument("out", type=Path)
  parser.add_argument("--bits", type=int, choices=(4, 5, 6), default=5)
  parser.add_argument("--unpacked", type=Path)
  parser.add_argument("--decoder", type=Path)
  kind = parser.add_mutually_exclusive_group()
  kind.add_argument("--voice", action="store_true")
  kind.add_argument("--encoder", action="store_true")
  kind.add_argument("--prompts", action="store_true")
  args = parser.parse_args()
  [source, *more] = args.source
  if more and not args.prompts:
    parser.error("only --prompts takes several checkpoints")
  if args.voice:
    packed = pack_floats(load_file(str(source)))
  elif args.encoder:
    packed = pack_encoder(source)
  elif args.prompts:
    packed = prompts(args.source)
  else:
    with tempfile.TemporaryDirectory(dir=args.out.resolve().parent) as folder:
      unpacked = args.unpacked or Path(folder) / "unpacked.gguf"
      packed = pack(source, args.bits, unpacked, args.decoder)
  args.out.write_bytes(packed)
  print(f"{args.out}: {len(packed) / 1e6:.1f} MB")


if __name__ == "__main__":
  main()
