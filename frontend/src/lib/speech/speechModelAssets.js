// Kyutai's Pocket TTS for English, Dutch, French, German, Italian, Portuguese
// and Spanish (CC BY 4.0), packed for download by scripts/pack-speech-model.py from
// https://huggingface.co/kyutai/pocket-tts-without-voice-cloning at revision
// 0fc18535ef60b43603130f82832a2b6dbbe6b04b (English is its english_2026-10).
// Each has the light audio decoder of that repository's
// english_7m_refl_2026-10, which shares their audio code.
//
// Each config asks for a surer end of speech than Kyutai's (`eos_threshold` -2,
// not -4). At -4 one word in eleven spoken alone ("No.") was cut off mid-sound;
// full sentences are the same length either way.
//
// `voice-encoder` and `voice-prompts` copy a voice from a recording. The encoder
// is Kyutai's own (https://huggingface.co/kyutai/pocket-tts), the one Möbius's
// earlier Pocket TTS files carried.
//
// The voices are that repository's own files of people from the VCTK corpus
// (CC BY 4.0). Its Cosette and Jean come from non-commercial recordings and must
// never be listed here.
//
// Keep these on the public, versioned Voice release rather than an instance
// hostname: a new deployment has no local model volume yet, and the device
// asset relay deliberately rejects a non-public source before it can fetch a
// range. The shell still retains verified chunks locally after the first
// download, so this URL is only needed to populate a device's cache.
const SPEECH_RELEASE_ROOT = 'https://github.com/mobius-os/app-voice/releases/download/models-v3'

export const POCKET_TTS_ASSETS = Object.freeze({
  "dutch-anna.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/dutch-anna.packed`,
    bytes: 2_025_648,
    chunks: Object.freeze([
      Object.freeze({ bytes: 2_025_648, sha256: 'abc7db2fff52c413d7b11065cee3f7270ddc56c09b3af0ea9869a8440f29b010' }),
    ]),
  }),
  "dutch-config.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/dutch-config.json`,
    bytes: 1_128,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_128, sha256: '91c39418b8ff41474a452877e3ef0c0d6c9aae3c14d182321858422693e6b2ef' }),
    ]),
  }),
  "dutch-george.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/dutch-george.packed`,
    bytes: 1_568_688,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_568_688, sha256: '57ed176f37633a4b5569fe60f7892921ad2dcfcb6c9b5ee9935e81907c31991d' }),
    ]),
  }),
  "dutch-jane.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/dutch-jane.packed`,
    bytes: 1_947_312,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_947_312, sha256: '9343e60707086d2aa51869beb7e3e5d6f5908bcaae35332396e4fe314386da8b' }),
    ]),
  }),
  "dutch-michael.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/dutch-michael.packed`,
    bytes: 1_895_088,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_895_088, sha256: '15f819e63bf5a2c1e9c4b8a9af7feb60923ff66b5eb60cfb800f5f7cad43f1ec' }),
    ]),
  }),
  "dutch-paul.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/dutch-paul.packed`,
    bytes: 1_816_752,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_816_752, sha256: 'f26192aa5042f111ac6d5ab3c1d788c687effa9d46e6373cea2e8667e9ca3a5c' }),
    ]),
  }),
  "dutch-q5.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/dutch-q5.packed`,
    bytes: 69_563_876,
    chunks: Object.freeze([
      Object.freeze({ bytes: 8_388_608, sha256: '3286234433dda6aca91db1fb5fa95bd22886b50d19872a0b623e4b6f543d46fc' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'e34b4ae8ab608a74025a8144dd3687b082d6ba214b1d1bca5c8dd3a0d63d2dda' }),
      Object.freeze({ bytes: 8_388_608, sha256: '731c4d894b9ca375a3221143653ab0bd7d9599bdbee3e1bd3f23f528298fa2a6' }),
      Object.freeze({ bytes: 8_388_608, sha256: '93cc83932f79b6fde720ee01d6f8a665bc83b91875d84600844abd7626954990' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'a7f0d29f3ec120f393e18b54360a4067d4199a5fc4683cd9302b15d99bd96109' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'fc0255fe9c8a82ee43d2fb13d725752e29f7e37c953dd0deb8418f9c18f29a6a' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'eb3648a14505b4faad5894ce8be3ed9d1a8ab6af0aa86cefa187be9926e306b5' }),
      Object.freeze({ bytes: 8_388_608, sha256: '116a699f1b9f06e21945f1bbfb9c32b7fe5c101ebba4c18c0e25475e4664d4a1' }),
      Object.freeze({ bytes: 2_455_012, sha256: '98137c564acd13b75e86eca2e424240320fa92f5082d5f97ac1cc1f9d5526090' }),
    ]),
  }),
  "dutch-tokenizer.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/dutch-tokenizer.json`,
    bytes: 245_206,
    chunks: Object.freeze([
      Object.freeze({ bytes: 245_206, sha256: 'e6f610b98c427641b4ab0e1024dca7843e3d6b620871a14b204932e42c5a1736' }),
    ]),
  }),
  "dutch-vera.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/dutch-vera.packed`,
    bytes: 1_777_584,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_777_584, sha256: 'a801735762096701ee60195341063bb211554156d3e37f853831b33bb05d20c3' }),
    ]),
  }),
  "english-anna.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/english-anna.packed`,
    bytes: 2_025_648,
    chunks: Object.freeze([
      Object.freeze({ bytes: 2_025_648, sha256: '29ea6ff9203bd601bc8ae096e970841746deb9234fcfda948bf35f7236d184ec' }),
    ]),
  }),
  "english-config.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/english-config.json`,
    bytes: 1_128,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_128, sha256: '8fa19e8a7767cf52511e18e142d67e8b6192d45bd15a072910d70c0ad55e4e27' }),
    ]),
  }),
  "english-george.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/english-george.packed`,
    bytes: 1_568_688,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_568_688, sha256: '45162e3ecc3917de27f2645065187bc17db057732908d2287035d93b683b9bd7' }),
    ]),
  }),
  "english-jane.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/english-jane.packed`,
    bytes: 1_947_312,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_947_312, sha256: '06c0e575c7d96815c84179f3fc306474b40e38504df77194437c09f95926203e' }),
    ]),
  }),
  "english-michael.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/english-michael.packed`,
    bytes: 1_895_088,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_895_088, sha256: '646c45a04037b6f6a9a07207d6784aa08d8716b6cb4224dc867c54802ee09a6b' }),
    ]),
  }),
  "english-paul.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/english-paul.packed`,
    bytes: 1_816_752,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_816_752, sha256: '7f8fad6fb69e8ce6b210c995b6214cd56fac0e6707da6a6ef5d7b81a957cd61d' }),
    ]),
  }),
  "english-q5.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/english-q5.packed`,
    bytes: 69_563_876,
    chunks: Object.freeze([
      Object.freeze({ bytes: 8_388_608, sha256: '0ba9eeddee5de46772194173f000c3f82121a1a31ca7c71e478dd838eb798759' }),
      Object.freeze({ bytes: 8_388_608, sha256: '07bf15331585f0ac3ccec88d19c812e6751dda8c8fb33e24f9bbf8dc03e7a329' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'cfce3da0fd658df4d4655c9f044d2b128f696dfd96ce679b072c77f04d165103' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'f8ce4fe01abe35ac3eb24a8c48aa15c840748a112887247c7291ec57df66084b' }),
      Object.freeze({ bytes: 8_388_608, sha256: '4fa3ea6fdcfcbda46a1da0a6f79239b27e5e2d23267ebd8faf914c73bf04964a' }),
      Object.freeze({ bytes: 8_388_608, sha256: '98df36efc0b229eba0b62bab16e8a87bf76560e06f06fbcf49d9ab81a838dc2f' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'fdcb035c62c4336183e44b46d0d92f1b110e9f3bafd849aaa57b52127240be4b' }),
      Object.freeze({ bytes: 8_388_608, sha256: '1bb8c2060f812f9b84abb03b7ec997de100399f7c463aec60db0d473a1b3f15a' }),
      Object.freeze({ bytes: 2_455_012, sha256: '15d5653cb516760cf9c603f4481e43ddd3a232c614ba5ddb127869bbeb6e02c4' }),
    ]),
  }),
  "english-tokenizer.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/english-tokenizer.json`,
    bytes: 245_020,
    chunks: Object.freeze([
      Object.freeze({ bytes: 245_020, sha256: 'f498428e1eafee50492f7be13dc9bfafcfc12e508cd0eb1b01c92ecd5d8c6687' }),
    ]),
  }),
  "english-vera.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/english-vera.packed`,
    bytes: 1_777_584,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_777_584, sha256: 'fdf4db9759ec839c58bf3a540e7ef124b07274b4df1e03fc07d9f43b2f0d67b8' }),
    ]),
  }),
  "french-anna.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/french-anna.packed`,
    bytes: 2_025_648,
    chunks: Object.freeze([
      Object.freeze({ bytes: 2_025_648, sha256: '27b112fe6aba01f6b46e8e6d5d07e3ea85ae5d518faf58169cf0a981c57d6cd7' }),
    ]),
  }),
  "french-config.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/french-config.json`,
    bytes: 1_128,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_128, sha256: '74eb7ebedef2f9d7a93169158f68d74eca39e4ee20d2df45ea6c89e0d243e2a0' }),
    ]),
  }),
  "french-george.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/french-george.packed`,
    bytes: 1_568_688,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_568_688, sha256: '821b497334bc62f8e32d4210be400ea6bb409b06434defffc8c7a30ea10e9302' }),
    ]),
  }),
  "french-jane.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/french-jane.packed`,
    bytes: 1_947_312,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_947_312, sha256: 'b45679f70061bb89a9d2b4fdc5fb1d7f470d9b24b1acafd3bf111be77ab9c91e' }),
    ]),
  }),
  "french-michael.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/french-michael.packed`,
    bytes: 1_895_088,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_895_088, sha256: 'ddb8d8ccdba973872fd049bba75b3ba6715d2bfa4d9222d658a5ab341555cd40' }),
    ]),
  }),
  "french-paul.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/french-paul.packed`,
    bytes: 1_816_752,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_816_752, sha256: '2ea1073b1125137be18d265dd36af9840afc8191e5c2bf4b710bc50e9da9031b' }),
    ]),
  }),
  "french-q5.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/french-q5.packed`,
    bytes: 69_563_876,
    chunks: Object.freeze([
      Object.freeze({ bytes: 8_388_608, sha256: 'a0cf182713ded8bddefcad9b332d0580be90e03964214a095214348692265d65' }),
      Object.freeze({ bytes: 8_388_608, sha256: '3d84313e15bf70dc0f1abf896a42675eb1c2e3dd46f152ec46b462e294250aee' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'aa51b01070815831f67ad3e86ffa6cfcd84cb9e35fad1a8b975c5839b5ce07ea' }),
      Object.freeze({ bytes: 8_388_608, sha256: '8d9992c7b32366219052036c906bb456bede0028a0c76541db9cc3199b59e4d6' }),
      Object.freeze({ bytes: 8_388_608, sha256: '0c9b9490fe1bbec9783af6a61f2147002dfb352c616b934cc448abf41d711f17' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'fd5b6d43fbe5afba5f14ad64d4d4eca91357c890e2e3519b8c5594c89978df03' }),
      Object.freeze({ bytes: 8_388_608, sha256: '5136e465ae6a710e92b33f6c79e387be72948d50ee2591ecdf8afec40dd0d344' }),
      Object.freeze({ bytes: 8_388_608, sha256: '32076e7050697233387c6e1ed6c8fe9ada8690fe0be6b0cd96f666f5792b8a2c' }),
      Object.freeze({ bytes: 2_455_012, sha256: '08a1283a70d2bf977a82cc5b90614f765f0f4776623046eaf439e6a8d1e7499b' }),
    ]),
  }),
  "french-tokenizer.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/french-tokenizer.json`,
    bytes: 246_403,
    chunks: Object.freeze([
      Object.freeze({ bytes: 246_403, sha256: '6211acffe9cb95172f71f0051f18e26ea305b2b32ea00b331ee976551c70887f' }),
    ]),
  }),
  "french-vera.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/french-vera.packed`,
    bytes: 1_777_584,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_777_584, sha256: '41d8742c8fd88fd375b650601a813293927fae5f2bad607754fe5bbb0ea7bcea' }),
    ]),
  }),
  "german-anna.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/german-anna.packed`,
    bytes: 2_025_648,
    chunks: Object.freeze([
      Object.freeze({ bytes: 2_025_648, sha256: '08c2abc483a31c1d3ccdf5d312aa743fdc71fab8504bf6f6334aca50bf7c4a82' }),
    ]),
  }),
  "german-config.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/german-config.json`,
    bytes: 1_128,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_128, sha256: 'b93b9a02444dfc78624776c8ce6029887e0d53cedc7aa8c312493469a59b9f5b' }),
    ]),
  }),
  "german-george.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/german-george.packed`,
    bytes: 1_568_688,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_568_688, sha256: '9627872fc77241e2f75887abe06e32a4aa9733ed55074374f33155232c2eb49c' }),
    ]),
  }),
  "german-jane.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/german-jane.packed`,
    bytes: 1_947_312,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_947_312, sha256: '1ea82944942c8d363dda77215d640beebc6cf6b89d73ce7d868cc5a0aa448a71' }),
    ]),
  }),
  "german-michael.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/german-michael.packed`,
    bytes: 1_895_088,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_895_088, sha256: '067440fcb92545ffa86f44ddccc304082b73fe29862ca4161e4c61d136e8bea9' }),
    ]),
  }),
  "german-paul.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/german-paul.packed`,
    bytes: 1_816_752,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_816_752, sha256: '441e351f8f361e575aa957b39278705e44cbe9ed8f96910a750acae4fa551448' }),
    ]),
  }),
  "german-q5.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/german-q5.packed`,
    bytes: 69_563_875,
    chunks: Object.freeze([
      Object.freeze({ bytes: 8_388_608, sha256: '2bd27471950d90269e1d66d9cf5fa4ef4d432d701f2363d27e728b61291cbc50' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'f0848361565509be504ea768c5f5d5891b80b9e279a9b997d7012c0977e032a7' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'c6e615d619a7e9ba817ea52956997d4689f0d0cf2b228ab6f0d396962b86554e' }),
      Object.freeze({ bytes: 8_388_608, sha256: '15024eabbae258cc85fd588f9d04dd7333ddf5d79c39415b3ae7ce776f456529' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'dd56857310064b39b7e46c93e9ff21d5dcba2a4f8d921691c3a25f763d20962d' }),
      Object.freeze({ bytes: 8_388_608, sha256: '5a133f4e9643f5d4ed6565b2dd7b5cc1c4017ff4ca1064a693fa5fd17734a19b' }),
      Object.freeze({ bytes: 8_388_608, sha256: '279d8f2175ff0b67b194f434ee958b7d97e69d048410b7dc8db1223b253486f2' }),
      Object.freeze({ bytes: 8_388_608, sha256: '7a4e771451530c0a3a25a9c18ce0f687ec403bec6dee9477c0cb2c65542aefd9' }),
      Object.freeze({ bytes: 2_455_011, sha256: '2305bbce5c35de31491f65857a10c0f66351cc24bc4ba08fba789c2bfc3e7c85' }),
    ]),
  }),
  "german-tokenizer.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/german-tokenizer.json`,
    bytes: 245_966,
    chunks: Object.freeze([
      Object.freeze({ bytes: 245_966, sha256: '2d77849811e3d1b6ae80e5b11b203f57e1847901104d8a0573b34f46f8dddb53' }),
    ]),
  }),
  "german-vera.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/german-vera.packed`,
    bytes: 1_777_584,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_777_584, sha256: 'c0b6ad6e1fa7ff8b865da4d689729a7e46e08e4f6c9ab6bd5e6ecb24fe7286ed' }),
    ]),
  }),
  "italian-anna.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/italian-anna.packed`,
    bytes: 2_025_648,
    chunks: Object.freeze([
      Object.freeze({ bytes: 2_025_648, sha256: 'ba809b1b08c7f277e51f8b10020be18e5321c44857f814b8d179e404332b9b04' }),
    ]),
  }),
  "italian-config.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/italian-config.json`,
    bytes: 1_128,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_128, sha256: '776c6f40590b6bd54bee4fdd9166dfa8b6a9938ae8e22611dd0b7f2c67150983' }),
    ]),
  }),
  "italian-george.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/italian-george.packed`,
    bytes: 1_568_688,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_568_688, sha256: '54afe8f073e00fd5ec7f0cc4aefb4d8c756d1de9443495146bff1c09d9757ea5' }),
    ]),
  }),
  "italian-jane.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/italian-jane.packed`,
    bytes: 1_947_312,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_947_312, sha256: 'e50f3996b3750426dfa4a66ee74dacf376d7e3b86c346f7ffee43318f15e8b83' }),
    ]),
  }),
  "italian-michael.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/italian-michael.packed`,
    bytes: 1_895_088,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_895_088, sha256: '1feeacdbe8c399bb6b131cb992012a8c948e6d450d0b18016846206e4f3e20d2' }),
    ]),
  }),
  "italian-paul.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/italian-paul.packed`,
    bytes: 1_816_752,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_816_752, sha256: '8825c7d01ac14d06b64d279e32efaa4124473acf71b4e25b233b158b6ea1ba94' }),
    ]),
  }),
  "italian-q5.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/italian-q5.packed`,
    bytes: 69_563_875,
    chunks: Object.freeze([
      Object.freeze({ bytes: 8_388_608, sha256: 'db4d8b71713c0db1461643af990c8a99762754e2b5af64c75f770d4b7917269b' }),
      Object.freeze({ bytes: 8_388_608, sha256: '705294ae44f7e6cb2ca9fbba4a14a49ee5a4100162a35e47d33e978ca481b41a' }),
      Object.freeze({ bytes: 8_388_608, sha256: '7283b83e1067f682d7b8688d492634fed94a0bb93a0a75b204f125af9e843520' }),
      Object.freeze({ bytes: 8_388_608, sha256: '94b42a2cda17216d6451346205253d89b7e5a3db8a97bd7106c82a3d1f42c1fc' }),
      Object.freeze({ bytes: 8_388_608, sha256: '28e69f60bf570c0c31bd7a58b67da7e1540fb1a89ca5492dd27bb55b17cbf1ba' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'c2c303dca56e94a8296703b84a5e0f7d926bf2992634144574106ba79138dc60' }),
      Object.freeze({ bytes: 8_388_608, sha256: '6e04a82451a063235b6b0738250f8a3e14e6fe6f03d882492b124ae506a2ad83' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'fe8cf997e1211023bda2677bc58302a67b4f334069ecf28b47b57acaa056c747' }),
      Object.freeze({ bytes: 2_455_011, sha256: '2305bbce5c35de31491f65857a10c0f66351cc24bc4ba08fba789c2bfc3e7c85' }),
    ]),
  }),
  "italian-tokenizer.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/italian-tokenizer.json`,
    bytes: 246_586,
    chunks: Object.freeze([
      Object.freeze({ bytes: 246_586, sha256: '4bc1c0d4d54f9480183e94c94cfabf74fd89b0912537d4ef607d1982c4a381ec' }),
    ]),
  }),
  "italian-vera.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/italian-vera.packed`,
    bytes: 1_777_584,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_777_584, sha256: '62ce71d5eb3a4a701e5009f595acf733d8ccf502f256eb33cec4a7259a940f7f' }),
    ]),
  }),
  "portuguese-anna.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/portuguese-anna.packed`,
    bytes: 2_025_648,
    chunks: Object.freeze([
      Object.freeze({ bytes: 2_025_648, sha256: '9dfa4984c72076333afd3ceb78f992c58c32c37beebd4e25057cfa9455a1e466' }),
    ]),
  }),
  "portuguese-config.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/portuguese-config.json`,
    bytes: 1_128,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_128, sha256: 'febf8884348f1f8d9cb58f1351d9ea86170ced6266af61135f41441ead04db89' }),
    ]),
  }),
  "portuguese-george.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/portuguese-george.packed`,
    bytes: 1_568_688,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_568_688, sha256: '35551221ca6fe62f62009624f088d22081a60a2db42d6b69a053b0cf4596f385' }),
    ]),
  }),
  "portuguese-jane.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/portuguese-jane.packed`,
    bytes: 1_947_312,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_947_312, sha256: '5e41e636577470dc03a436d4d68a0b0f55200a0674fd43b7ea9a60d842290ee8' }),
    ]),
  }),
  "portuguese-michael.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/portuguese-michael.packed`,
    bytes: 1_895_088,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_895_088, sha256: '412c6397c37bd3b4c01b1813e7e79ddbaee4fb36cf87ccbb3f88b6b1de56fba3' }),
    ]),
  }),
  "portuguese-paul.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/portuguese-paul.packed`,
    bytes: 1_816_752,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_816_752, sha256: 'ec02797eeb75b12a1530c1767eb0c48cfb49bfd057ae4e64766d9b559f643606' }),
    ]),
  }),
  "portuguese-q5.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/portuguese-q5.packed`,
    bytes: 69_563_875,
    chunks: Object.freeze([
      Object.freeze({ bytes: 8_388_608, sha256: 'b0789375e4aff950e689608b2cc4dd6c354c5663391bd6315f72371b24a8f2a9' }),
      Object.freeze({ bytes: 8_388_608, sha256: '2a3b101e826c98332a74e82972ca1e49913bfa31bc9e47e2234dae7179e3314d' }),
      Object.freeze({ bytes: 8_388_608, sha256: '9184e2f2173a77b68a4fd680885639bbaa24fad400650a0ca74267a10e0d70d2' }),
      Object.freeze({ bytes: 8_388_608, sha256: '710c17c0da6366c16159406b0861def045b2aab2dd0745a23fdf1b23ca26ecc4' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'e1d5f00e5325efb9d5835041707f01edfc9b4bd42b406a00003ee2db06fe4522' }),
      Object.freeze({ bytes: 8_388_608, sha256: '8f735adfc6f4aca84423da2ff5cc67fb8648f5253f458ede1a32f886fb87ce53' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'da209658a7b20fbe29c1d392f786205cc4ce75e3d5f7196225726954ab5e0adf' }),
      Object.freeze({ bytes: 8_388_608, sha256: '61e4eb3805f37be9427d204d3c5f2cc47ec4b58a51d2cd5c129a8a93eba968ba' }),
      Object.freeze({ bytes: 2_455_011, sha256: '2305bbce5c35de31491f65857a10c0f66351cc24bc4ba08fba789c2bfc3e7c85' }),
    ]),
  }),
  "portuguese-tokenizer.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/portuguese-tokenizer.json`,
    bytes: 247_014,
    chunks: Object.freeze([
      Object.freeze({ bytes: 247_014, sha256: 'b33e269f7f042a763080d71ba087d74d2f6759674b238a723c028e436b1a25ab' }),
    ]),
  }),
  "portuguese-vera.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/portuguese-vera.packed`,
    bytes: 1_777_584,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_777_584, sha256: 'c6865f08a26a2c51df31f6cee63bd8acb52353ea9e6e0375e6e85fbb45010259' }),
    ]),
  }),
  "spanish-anna.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/spanish-anna.packed`,
    bytes: 2_025_648,
    chunks: Object.freeze([
      Object.freeze({ bytes: 2_025_648, sha256: '31af74fca5e7591c75a6bf3d43ecba8f7998a09d3fc02f715842defeeb27fe10' }),
    ]),
  }),
  "spanish-config.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/spanish-config.json`,
    bytes: 1_128,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_128, sha256: '659caa9e6ac2db2936c5a7a0a02ab4c594e776f6115b6e06e9e7fc1e4032f24f' }),
    ]),
  }),
  "spanish-george.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/spanish-george.packed`,
    bytes: 1_568_688,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_568_688, sha256: 'c4c1daeb6441613c13c909f75320a7ecb200d3ea9743fcbb21253786fe35190d' }),
    ]),
  }),
  "spanish-jane.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/spanish-jane.packed`,
    bytes: 1_947_312,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_947_312, sha256: 'dd2baadd908f2b1c96527cace160366d4b3f2cdc75398cff1322cf3dee51665f' }),
    ]),
  }),
  "spanish-michael.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/spanish-michael.packed`,
    bytes: 1_895_088,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_895_088, sha256: 'c1d18a537cc4eb415334356266d72c6e59e066ab8ee4a6f86b35269b4b912e37' }),
    ]),
  }),
  "spanish-paul.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/spanish-paul.packed`,
    bytes: 1_816_752,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_816_752, sha256: 'f003d00764362b6e1fd7a149359d50a3afd1a0a2f33828ca185e192584f4a0aa' }),
    ]),
  }),
  "spanish-q5.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/spanish-q5.packed`,
    bytes: 69_563_875,
    chunks: Object.freeze([
      Object.freeze({ bytes: 8_388_608, sha256: '48fa13dd37e288e5ae29ac4470cce7f112ea378462da5d6d864963afe4386ef6' }),
      Object.freeze({ bytes: 8_388_608, sha256: 'b2c6e7b4742cdc40e1fadb8c2e3b589a6264f0d35336bbad94a67a616931e48a' }),
      Object.freeze({ bytes: 8_388_608, sha256: '18054e888d2996ba5e949813e74d3ead88927ed31efed79236eea07b584c71b2' }),
      Object.freeze({ bytes: 8_388_608, sha256: '69c88ea37a8ccd54418f38cd07ff3ceb3955d42a05c2b18a03193f08c59d9d5b' }),
      Object.freeze({ bytes: 8_388_608, sha256: '673203d3ab2c62bea7ce9c029868487f370882aeeabe9b520ea42d02657d16e4' }),
      Object.freeze({ bytes: 8_388_608, sha256: '3d488a54b3b2b8172ec771fb0e15b5b11314edbfbe9d613f378c6c4191c617b8' }),
      Object.freeze({ bytes: 8_388_608, sha256: '05a8211c164e01d71e41583dd86df58f0870744e7de62e1ff68ca60f7dfe43ad' }),
      Object.freeze({ bytes: 8_388_608, sha256: '42bdec6b8cfca6bb2bd14b979f63e083afec45c507f7020d50e3585e5177eec3' }),
      Object.freeze({ bytes: 2_455_011, sha256: '2305bbce5c35de31491f65857a10c0f66351cc24bc4ba08fba789c2bfc3e7c85' }),
    ]),
  }),
  "spanish-tokenizer.json": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/spanish-tokenizer.json`,
    bytes: 246_610,
    chunks: Object.freeze([
      Object.freeze({ bytes: 246_610, sha256: '9ade09bbdc64ab2b59952b90773fa0890b780ece4fd5aef0d36a00c6ad5f0531' }),
    ]),
  }),
  "spanish-vera.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/spanish-vera.packed`,
    bytes: 1_777_584,
    chunks: Object.freeze([
      Object.freeze({ bytes: 1_777_584, sha256: '0c30f45f6191bee34b5a9a2c6c75c05ab0119c14fb3577fd5bcf61e9bc18c075' }),
    ]),
  }),
  "voice-encoder.packed": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/voice-encoder.packed`,
    bytes: 10_395_486,
    chunks: Object.freeze([
      Object.freeze({ bytes: 8_388_608, sha256: 'd2d46e6bac7ec559d55332240e0d71c3c121e5b72f1b71a4fbb764f7a345558f' }),
      Object.freeze({ bytes: 2_006_878, sha256: '50e2ab3c90506f7aed62bc973c35af2c9a525101679cfd00b4d50755d7c3cdbb' }),
    ]),
  }),
  "voice-prompts.bin": Object.freeze({
    url: `${SPEECH_RELEASE_ROOT}/voice-prompts.bin`,
    bytes: 473_088,
    chunks: Object.freeze([
      Object.freeze({ bytes: 473_088, sha256: 'ccdfc8847e1582d3681841118c6a48ee4d829140b5712053dabcc5e66ec514d5' }),
    ]),
  }),
})
