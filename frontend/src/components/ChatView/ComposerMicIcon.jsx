/**
 * ComposerMicIcon — the OpenAI Apps SDK microphone at the composer's size.
 *
 * Drawn without an SVG filter: a filter on a glyph inside the frosted composer
 * made Chrome paint the filter's square region as a blurred patch.
 */

import { Mic } from '@openai/apps-sdk-ui/components/Icon'

const SIZE = 22

export default function ComposerMicIcon() {
  return <Mic width={SIZE} height={SIZE} aria-hidden="true" />
}
