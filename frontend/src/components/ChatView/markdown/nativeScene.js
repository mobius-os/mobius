/* Named Three.js scenes the assistant may place in a reply with a mobius-3d fence. */

export const NATIVE_SCENES = Object.freeze(['christmas-tree', 'ball'])

export function nativeSceneFromToken(token) {
  if (token?.type !== 'code' || token.lang !== 'mobius-3d'
    || typeof token.text !== 'string' || token.text.length > 512) return null
  try {
    const scene = JSON.parse(token.text)?.scene
    return NATIVE_SCENES.includes(scene) ? scene : null
  } catch { return null }
}
