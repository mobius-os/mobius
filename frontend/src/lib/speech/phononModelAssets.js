// Phonon 31M (English) by Gradium, 8-bit, and eight of its catalogue voices.
//
// Both repositories are public under Apache 2.0, and every URL names an exact
// commit, so the bytes can never change under these digests. Gradium's Phonon
// models for other languages are CC BY-NC and need a signed-in download, so
// they cannot be added here the same way.
const MODEL_ROOT = 'https://huggingface.co/gradium/phonon-31m-en/resolve/a924866d9e6e2ad91fc3c797d3ef28587f021026'
const VOICE_ROOT = 'https://huggingface.co/gradium/phonon-voices/resolve/6eb682034a8b7ddf8b0cc14664975b93f1bcb403/voices'

export const PHONON_ASSETS = Object.freeze({
  'model.q8.gguf': Object.freeze({
    url: `${MODEL_ROOT}/model.q8.gguf`,
    bytes: 64_512_352,
    chunks: Object.freeze([
      Object.freeze({ bytes: 8_388_608, sha256: '71b26f9c635866ad596d2a60dcb55444c5330befe66089155ee2845723d79092' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'd0dbbcc05b381a9443ebe7837deff8f89402df6979c04731455c7bfe41beeac9' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'ff3cc9fd7167f5ce6be46c0b442b5fcc61723ef475a2889db6c81711d0d24c3d' }),
      Object.freeze({ bytes: 8_388_608, sha256: '37014e60b4068ae1ae7033515c09d086c6981c9b5d949c42404e5ce8a16c7e4e' }),
      Object.freeze({ bytes: 8_388_608, sha256: '291e25e4b74de9dd61c0dce0167e79fb1637a7d3bc158f529c196f6ee91dca24' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'e41c9dfe8fc77d5320127be842e3d54d2ae1343c572be6db44bfa5d441dd99dd' }),
      Object.freeze({ bytes: 8_388_608, sha256: '9171ad56be84bca43f846baa124360a424a474596cd56f3cef1fd5324861764d' }),
      Object.freeze({ bytes: 5_792_096, sha256: '4398aa40d22a397d41f705d2a96d12b3a0c96e1f73b243ea48aa47719fc49ae2' }),
    ]),
  }),
  'tokenizer.json': Object.freeze({
    url: `${MODEL_ROOT}/tokenizer.json`,
    bytes: 277_967,
    chunks: Object.freeze([
      Object.freeze({ bytes: 277_967, sha256: '691a00068fa7b989f2f3e5ae5daa2d1a5bb319f2d5360deafcfb19a8bb6e7936' }),
    ]),
  }),
  'config.json': Object.freeze({
    url: `${MODEL_ROOT}/config.json`,
    bytes: 4_634,
    chunks: Object.freeze([
      Object.freeze({ bytes: 4_634, sha256: 'b5d0f88353638370d94035b7d73d7d6577c0554d78f8d7ecfd40490aae39ae85' }),
    ]),
  }),
  'harper.safetensors': Object.freeze({
    url: `${VOICE_ROOT}/4SZHfMpw-p46Ywgs.safetensors`,
    bytes: 256_136,
    chunks: Object.freeze([
      Object.freeze({ bytes: 256_136, sha256: '6b3da6e2d796a20c51af892c482bd6509fb88267a221aff83c870843dee2a123' }),
    ]),
  }),
  'hadley.safetensors': Object.freeze({
    url: `${VOICE_ROOT}/bXwrkHhURL1VFJdG.safetensors`,
    bytes: 256_136,
    chunks: Object.freeze([
      Object.freeze({ bytes: 256_136, sha256: 'a879938aa9a2df0a8220bdadef88137929f71e887bd91e7db205bd5fa11661d2' }),
    ]),
  }),
  'juniper.safetensors': Object.freeze({
    url: `${VOICE_ROOT}/NIWIOv5vTi5eRMj8.safetensors`,
    bytes: 256_136,
    chunks: Object.freeze([
      Object.freeze({ bytes: 256_136, sha256: '444378eb06b7c492b86e8fc7d13e4db1a3c0cf3e68891a960bf6f0a41a13ef35' }),
    ]),
  }),
  'everly.safetensors': Object.freeze({
    url: `${VOICE_ROOT}/vjFyp2BcCyTlUmYb.safetensors`,
    bytes: 256_136,
    chunks: Object.freeze([
      Object.freeze({ bytes: 256_136, sha256: '958ea94da14f46dd48c7f64adac11ed2ad2aa45f7ccd165dfebab5272664402e' }),
    ]),
  }),
  'miles.safetensors': Object.freeze({
    url: `${VOICE_ROOT}/d9XCyhjo4JhkHF1d.safetensors`,
    bytes: 256_136,
    chunks: Object.freeze([
      Object.freeze({ bytes: 256_136, sha256: 'eab20e4f159b48cfbc01b1885804e24f681f80e7a64f909182763a4e3361bee8' }),
    ]),
  }),
  'trevor.safetensors': Object.freeze({
    url: `${VOICE_ROOT}/0zLApsZfVLLNaEGl.safetensors`,
    bytes: 256_136,
    chunks: Object.freeze([
      Object.freeze({ bytes: 256_136, sha256: 'dc1341c8937af5534e6bbcc5c0fc5e7c10312229b59061228074f93683fe2261' }),
    ]),
  }),
  'maeve.safetensors': Object.freeze({
    url: `${VOICE_ROOT}/6PWnV0Nq4wu7RVBT.safetensors`,
    bytes: 256_136,
    chunks: Object.freeze([
      Object.freeze({ bytes: 256_136, sha256: '56494ee67d533ad227ff0dfd0b1c13ff5aa91f1ad6e596e66c2986ba3005e844' }),
    ]),
  }),
  'hugh.safetensors': Object.freeze({
    url: `${VOICE_ROOT}/YyKcxPG7iIgS3jsK.safetensors`,
    bytes: 256_136,
    chunks: Object.freeze([
      Object.freeze({ bytes: 256_136, sha256: '3169d74b47a54d1eb15e4c243f56393abe9fe90c7e1c308ecf96ee67618b152a' }),
    ]),
  }),
})
