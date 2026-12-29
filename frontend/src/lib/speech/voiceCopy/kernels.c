// The arithmetic behind voiceEncoder.js: Kyutai's Mimi encoder needs only a few
// dense kernels, so they live here instead of a second speech engine.
// Build with scripts/build-voice-kernels.mjs; every array is float32, row major.

#include <wasm_simd128.h>

typedef unsigned int u32;
typedef v128_t f4;

#define EXPORT(name) __attribute__((export_name(#name)))
#define PANEL 8
#define ROWS 4
#define DEPTH 512

#define load(p) wasm_v128_load(p)
#define store(p, v) wasm_v128_store(p, v)
#define splat(x) wasm_f32x4_splat(x)
#define add(a, b) wasm_f32x4_add(a, b)
#define sub(a, b) wasm_f32x4_sub(a, b)
#define mul(a, b) wasm_f32x4_mul(a, b)

static inline float total(f4 v) {
  f4 pair = add(v, wasm_i32x4_shuffle(v, v, 2, 3, 0, 1));
  return wasm_f32x4_extract_lane(add(pair, wasm_i32x4_shuffle(pair, pair, 1, 0, 3, 2)), 0);
}

// Cephes expf: exact to about 2e-7 for the range these layers use.
static inline f4 expv(f4 x) {
  x = wasm_f32x4_min(wasm_f32x4_max(x, splat(-87.0f)), splat(88.0f));
  f4 n = wasm_f32x4_nearest(mul(x, splat(1.44269504088896341f)));
  x = sub(sub(x, mul(n, splat(0.693359375f))), mul(n, splat(-2.12194440e-4f)));
  f4 y = splat(1.9875691500e-4f);
  y = add(mul(y, x), splat(1.3981999507e-3f));
  y = add(mul(y, x), splat(8.3334519073e-3f));
  y = add(mul(y, x), splat(4.1665795894e-2f));
  y = add(mul(y, x), splat(1.6666665459e-1f));
  y = add(mul(y, x), splat(5.0000001201e-1f));
  y = add(add(mul(mul(y, x), x), x), splat(1.0f));
  f4 power = wasm_i32x4_shl(wasm_i32x4_add(wasm_i32x4_trunc_sat_f32x4(n), wasm_i32x4_splat(127)), 23);
  return mul(y, power);
}

// out[row][o] = bias[o] + sum over j of in[row][j] * weight[j][o], for `rows`
// rows that start `step` floats apart, so a convolution is this product over
// overlapping rows. `weight` holds panels of 8 outputs: [outputs / 8][depth][8].
EXPORT(product) void product(float *out, const float *in, u32 rows, u32 step, u32 depth,
                             const float *weight, u32 outputs, const float *bias) {
  for (u32 row = 0; row < rows; row++)
    for (u32 o = 0; o < outputs; o += 4)
      store(out + row * outputs + o, bias ? load(bias + o) : splat(0));
  for (u32 from = 0; from < depth; from += DEPTH) {
    u32 to = from + DEPTH < depth ? from + DEPTH : depth;
    for (u32 o = 0; o < outputs; o += PANEL) {
      const float *panel = weight + o * depth;
      u32 row = 0;
      for (; row + ROWS <= rows; row += ROWS) {
        const float *a = in + row * step, *b = a + step, *c = b + step, *d = c + step;
        float *oa = out + row * outputs + o, *ob = oa + outputs, *oc = ob + outputs, *od = oc + outputs;
        f4 a0 = load(oa), a1 = load(oa + 4), b0 = load(ob), b1 = load(ob + 4);
        f4 c0 = load(oc), c1 = load(oc + 4), d0 = load(od), d1 = load(od + 4);
        for (u32 j = from; j < to; j++) {
          f4 w0 = load(panel + j * PANEL), w1 = load(panel + j * PANEL + 4), x;
          x = wasm_v128_load32_splat(a + j); a0 = add(a0, mul(w0, x)); a1 = add(a1, mul(w1, x));
          x = wasm_v128_load32_splat(b + j); b0 = add(b0, mul(w0, x)); b1 = add(b1, mul(w1, x));
          x = wasm_v128_load32_splat(c + j); c0 = add(c0, mul(w0, x)); c1 = add(c1, mul(w1, x));
          x = wasm_v128_load32_splat(d + j); d0 = add(d0, mul(w0, x)); d1 = add(d1, mul(w1, x));
        }
        store(oa, a0); store(oa + 4, a1); store(ob, b0); store(ob + 4, b1);
        store(oc, c0); store(oc + 4, c1); store(od, d0); store(od + 4, d1);
      }
      for (; row < rows; row++) {
        const float *a = in + row * step;
        float *oa = out + row * outputs + o;
        f4 a0 = load(oa), a1 = load(oa + 4);
        for (u32 j = from; j < to; j++) {
          f4 x = wasm_v128_load32_splat(a + j);
          a0 = add(a0, mul(load(panel + j * PANEL), x));
          a1 = add(a1, mul(load(panel + j * PANEL + 4), x));
        }
        store(oa, a0); store(oa + 4, a1);
      }
    }
  }
}

EXPORT(elu) void elu(float *out, const float *in, u32 count) {
  for (u32 i = 0; i < count; i += 4) {
    f4 x = load(in + i);
    store(out + i, wasm_v128_bitselect(x, sub(expv(x), splat(1)), wasm_f32x4_gt(x, splat(0))));
  }
}

// The tanh approximation of GELU, in place.
EXPORT(gelu) void gelu(float *values, u32 count) {
  for (u32 i = 0; i < count; i += 4) {
    f4 x = load(values + i);
    f4 inner = mul(splat(0.7978845608028654f), add(x, mul(splat(0.044715f), mul(x, mul(x, x)))));
    f4 tanh = sub(splat(1), wasm_f32x4_div(splat(2), add(expv(add(inner, inner)), splat(1))));
    store(values + i, mul(mul(splat(0.5f), x), add(splat(1), tanh)));
  }
}

EXPORT(normalize) void normalize(float *out, const float *in, u32 rows, u32 width,
                                 const float *weight, const float *bias) {
  for (u32 row = 0; row < rows; row++, in += width, out += width) {
    f4 sum = splat(0), power = splat(0);
    for (u32 i = 0; i < width; i += 4) sum = add(sum, load(in + i));
    f4 mean = splat(total(sum) / width);
    for (u32 i = 0; i < width; i += 4) {
      f4 x = sub(load(in + i), mean);
      power = add(power, mul(x, x));
    }
    f4 scale = splat(1.0f / __builtin_sqrtf(total(power) / width + 1e-5f));
    for (u32 i = 0; i < width; i += 4)
      store(out + i, add(mul(mul(sub(load(in + i), mean), scale), load(weight + i)), load(bias + i)));
  }
}

// out += in * scale, per column.
EXPORT(accumulate) void accumulate(float *out, const float *in, u32 rows, u32 width, const float *scale) {
  for (u32 row = 0; row < rows; row++, in += width, out += width)
    for (u32 i = 0; i < width; i += 4) {
      f4 x = load(in + i);
      store(out + i, add(load(out + i), scale ? mul(x, load(scale + i)) : x));
    }
}

// Causal attention over the last `context` rows. `qkv` is [rows][3][width];
// `turns` is [rows][size / 2][cos, sin], the rotary position of each row.
EXPORT(attend) void attend(float *out, float *qkv, u32 rows, u32 width, u32 heads, u32 context,
                           const float *turns, float *scores) {
  u32 size = width / heads;
  for (u32 row = 0; row < rows; row++)
    for (u32 part = 0; part < 2; part++)
      for (u32 head = 0; head < heads; head++) {
        float *x = qkv + (row * 3 + part) * width + head * size;
        const float *turn = turns + row * size;
        for (u32 i = 0; i < size; i += 2) {
          float real = x[i], imaginary = x[i + 1];
          x[i] = real * turn[i] - imaginary * turn[i + 1];
          x[i + 1] = real * turn[i + 1] + imaginary * turn[i];
        }
      }
  float scale = 1.0f / __builtin_sqrtf(size);
  for (u32 row = 0; row < rows; row++) {
    u32 first = row + 1 > context ? row + 1 - context : 0, count = row + 1 - first;
    for (u32 head = 0; head < heads; head++) {
      const float *query = qkv + row * 3 * width + head * size;
      float top = -1e30f;
      for (u32 at = 0; at < count; at++) {
        const float *key = qkv + ((first + at) * 3 + 1) * width + head * size;
        f4 sum = splat(0);
        for (u32 i = 0; i < size; i += 4) sum = add(sum, mul(load(query + i), load(key + i)));
        scores[at] = total(sum) * scale;
        if (scores[at] > top) top = scores[at];
      }
      f4 sum = splat(0);
      for (u32 at = count; at & 3; at++) scores[at] = -1e30f;
      for (u32 at = 0; at < count; at += 4) {
        f4 weight = expv(sub(load(scores + at), splat(top)));
        store(scores + at, weight);
        sum = add(sum, weight);
      }
      float inverse = 1.0f / total(sum);
      float *target = out + row * width + head * size;
      for (u32 i = 0; i < size; i += 4) store(target + i, splat(0));
      for (u32 at = 0; at < count; at++) {
        const float *value = qkv + ((first + at) * 3 + 2) * width + head * size;
        f4 weight = splat(scores[at] * inverse);
        for (u32 i = 0; i < size; i += 4) store(target + i, add(load(target + i), mul(weight, load(value + i))));
      }
    }
  }
}
