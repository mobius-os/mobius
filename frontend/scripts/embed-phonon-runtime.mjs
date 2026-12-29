import { createHash } from 'node:crypto'
import { copyFile, mkdir, readFile, writeFile } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

// Gradium's Phonon runtime, vendored from the published npm package
// `phonon-tts` and served by Möbius itself: no runtime code is loaded from a
// CDN. Only the single-threaded CPU build is taken (the shell is not
// cross-origin isolated, so threads could not start), in both of its builds:
// one using WebAssembly Relaxed SIMD and a baseline-SIMD one for browsers that
// lack it (Safari, so every iOS browser). The worker picks one at runtime.
//
// To update: download the tarball, check its integrity against the registry,
// extract it, then run
//   node scripts/embed-phonon-runtime.mjs <extracted package dir>
// after changing every pin below. Without arguments (or with --check) this only
// proves the shipped files still match their pins.
export const PHONON_TTS_VERSION = '0.10.2'
// npm's own integrity value for phonon-tts-0.10.2.tgz (registry `dist.integrity`).
export const PHONON_TTS_TARBALL_INTEGRITY = 'sha512-qb86pUVU0WB/gvSys4WlsIqSUU0ofagTtl2nEk8VWsiUhf1IttdVEl82SkVDH09qazh2Vj97lltIrXjFVQ2Geg=='

// Package path -> [shipped path, SHA-256]. The glue module is adapted (below),
// so its shipped copy is pinned separately.
const VENDORED = Object.freeze({
  'wasm/phonon_tts_bg.wasm': ['public/speech/phonon-tts-relaxed.wasm', 'dc707e6d8cb749a4361dbc5c793735c4e0d59aa5285bb779744dc0c22e241b48'],
  'wasm/phonon_tts_simd_bg.wasm': ['public/speech/phonon-tts-simd.wasm', 'aa9643e4980e3fa1315966caa3defaee90b02c1e1f2c235c10f44a393f1efd90'],
  'LICENSE-APACHE': ['public/speech/phonon-tts-LICENSE-APACHE.txt', 'c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4'],
  'LICENSE-MIT': ['public/speech/phonon-tts-LICENSE-MIT.txt', '23f18e03dc49df91622fe2a76176497404e46ced8a715d9d2b67a7446571cca3'],
  'THIRD_PARTY_LICENSES.md': ['public/speech/phonon-tts-THIRD_PARTY_LICENSES.md', '3be96f9b86c23a5266a34dec9f09947848dc087cca1c381193b5713de9420f56'],
})
const UPSTREAM_MODULE = 'wasm/phonon_tts.js'
const EXPECTED_MODULE_SHA256 = 'eb82e51be84ef9771ccd64faf9eaf8f9546dfaab0cb21fceb2b4b85e3da2879f'
// The adapted module is a pure function of the pinned upstream one, so its own
// hash is pinned too and `--check` needs no upstream input on disk.
const EXPECTED_RUNTIME_SHA256 = 'e770c3d738ac118eb9979db17377c0b3ea3f06e2b0bc27ec5404a0997a08d415'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const runtimePath = resolve(root, 'src/lib/speech/phononTtsRuntime.js')

function sha256(value) {
  return createHash('sha256').update(value).digest('hex')
}

function assertSha(content, expected, label) {
  const actual = sha256(content)
  if (actual !== expected) throw new Error(`${label}: expected SHA-256 ${expected}, got ${actual}`)
}

// `Model.load` copies the whole checkpoint from a JavaScript array into the
// Wasm heap. Streamed chunk by chunk from the device cache, that would hold the
// 64 MB model twice. These exports let the worker reserve the final Wasm buffer
// first, write each verified chunk straight into it, and hand that allocation
// to Rust, which takes ownership of it exactly as it would of the copy.
const ADAPTER_ANCHOR = '}\nif (Symbol.dispose) Model.prototype[Symbol.dispose] = Model.prototype.free;'
const ADAPTER = `}

export function allocate_model_weights(length) {
    if (!Number.isSafeInteger(length) || length < 1) throw new Error('Invalid model allocation.');
    const allocation = { ptr: wasm.__wbindgen_malloc(length, 1) >>> 0, length };
    // A fresh view each time: growing the Wasm memory detaches older ones.
    Object.defineProperty(allocation, 'bytes', {
        get() { return this.ptr ? getUint8ArrayMemory0().subarray(this.ptr, this.ptr + this.length) : null; },
    });
    return allocation;
}

export function model_load_from_allocated_weights(allocation, tokenizer_json, config_json, quant, lang) {
    const ptr0 = allocation.ptr >>> 0;
    const len0 = allocation.length >>> 0;
    if (!ptr0 || !len0) throw new Error('The streamed model allocation is unavailable.');
    allocation.ptr = 0;
    allocation.length = 0;
    const ptr1 = passArray8ToWasm0(tokenizer_json, wasm.__wbindgen_malloc);
    const len1 = WASM_VECTOR_LEN;
    const ptr2 = passArray8ToWasm0(config_json, wasm.__wbindgen_malloc);
    const len2 = WASM_VECTOR_LEN;
    const ptr3 = passStringToWasm0(quant, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
    const len3 = WASM_VECTOR_LEN;
    const ptr4 = passStringToWasm0(lang, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
    const len4 = WASM_VECTOR_LEN;
    const ptr7 = passStringToWasm0('cpu', wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
    const len7 = WASM_VECTOR_LEN;
    // Rust owns the model buffer from here, as it owns Model.load's copy.
    return wasm.model_load(ptr0, len0, ptr1, len1, ptr2, len2, ptr3, len3, ptr4, len4, 0, 0, 0, 0, ptr7, len7);
}

export function free_allocated_model_weights(allocation) {
    const ptr = allocation?.ptr >>> 0;
    const length = allocation?.length >>> 0;
    if (ptr && length) wasm.__wbindgen_free(ptr, length, 1);
    if (allocation) {
        allocation.ptr = 0;
        allocation.length = 0;
    }
}
if (Symbol.dispose) Model.prototype[Symbol.dispose] = Model.prototype.free;`

function adaptedRuntime(moduleSource) {
  assertSha(moduleSource, EXPECTED_MODULE_SHA256, `upstream ${UPSTREAM_MODULE}`)
  if (!moduleSource.includes(ADAPTER_ANCHOR)) {
    throw new Error('The pinned Phonon module no longer exposes the streaming adapter anchor.')
  }
  return `// Generated by scripts/embed-phonon-runtime.mjs from phonon-tts ${PHONON_TTS_VERSION} (${UPSTREAM_MODULE}).\n`
    + `// Upstream module SHA-256: ${EXPECTED_MODULE_SHA256}\n`
    + '// Companion binaries: public/speech/phonon-tts-relaxed.wasm and phonon-tts-simd.wasm.\n'
    + moduleSource.replace(ADAPTER_ANCHOR, ADAPTER)
}

const check = process.argv.includes('--check')
const paths = process.argv.slice(2).filter((value) => value !== '--check')

if (paths.length === 1) {
  const pkg = resolve(paths[0])
  const manifest = JSON.parse(await readFile(resolve(pkg, 'package.json'), 'utf8'))
  if (manifest.name !== 'phonon-tts' || manifest.version !== PHONON_TTS_VERSION) {
    throw new Error(`Expected phonon-tts ${PHONON_TTS_VERSION}, got ${manifest.name} ${manifest.version}`)
  }
  const runtime = adaptedRuntime(await readFile(resolve(pkg, UPSTREAM_MODULE), 'utf8'))
  assertSha(runtime, EXPECTED_RUNTIME_SHA256, 'adapted runtime')
  for (const [source, [, expected]] of Object.entries(VENDORED)) {
    assertSha(await readFile(resolve(pkg, source)), expected, `upstream ${source}`)
  }
  if (!check) {
    await mkdir(resolve(root, 'public/speech'), { recursive: true })
    await writeFile(runtimePath, runtime)
    for (const [source, [target]] of Object.entries(VENDORED)) {
      await copyFile(resolve(pkg, source), resolve(root, target))
    }
  }
} else if (paths.length || !check) {
  throw new Error('Usage: node scripts/embed-phonon-runtime.mjs [--check] [<extracted phonon-tts package dir>]')
}

// Every mode ends by proving the files that actually ship match their pins.
assertSha(await readFile(runtimePath, 'utf8'), EXPECTED_RUNTIME_SHA256, 'src/lib/speech/phononTtsRuntime.js')
for (const [target, expected] of Object.values(VENDORED)) {
  assertSha(await readFile(resolve(root, target)), expected, target)
}
