import test from 'node:test'
import assert from 'node:assert/strict'
import { Marked } from 'marked'
import { mathTokens } from '../markdown/mathTokens.js'

const [inline, block] = mathTokens().extensions

test('math tokenizer preserves inline and display delimiters', () => {
  assert.deepEqual(inline.tokenizer('$x + 1$ after'), {
    type: 'inlineKatex',
    raw: '$x + 1$',
    text: 'x + 1',
    displayMode: false,
  })
  assert.deepEqual(inline.tokenizer('$$x + 1$$ after'), {
    type: 'inlineKatex',
    raw: '$$x + 1$$',
    text: 'x + 1',
    displayMode: true,
  })
})

test('math tokenizer keeps escaped and unmatched delimiters as text', () => {
  assert.equal(inline.tokenizer('$x \\$ y$ after')?.text, 'x \\$ y')
  assert.equal(inline.tokenizer('$not closed'), undefined)
  assert.equal(inline.tokenizer('$5 without a close'), undefined)
})

test('math tokenizer leaves currency amounts as text', () => {
  assert.equal(inline.tokenizer('$5 and $10 per month'), undefined)
  assert.equal(inline.tokenizer('$5-$10'), undefined)
  assert.equal(inline.tokenizer('$6.40 for delivery ($x$)'), undefined)
  assert.equal(inline.tokenizer('$ x $'), undefined)
  assert.equal(inline.tokenizer('$5 or $x$')?.text, undefined)
  assert.equal(inline.tokenizer('$$ x + 1 $$')?.text, 'x + 1')
  assert.equal(inline.tokenizer('$0.43$')?.text, '0.43')
  assert.equal(inline.tokenizer('$2 + 2$')?.text, '2 + 2')
  assert.equal(inline.tokenizer('$0.43\\times 2$')?.text, '0.43\\times 2')
})

test('math tokenizer preserves fenced block math', () => {
  assert.deepEqual(block.tokenizer('$$\nx + 1\n$$\nafter'), {
    type: 'blockKatex',
    raw: '$$\nx + 1\n$$\n',
    text: 'x + 1',
    displayMode: true,
  })
  assert.equal(block.tokenizer('$$\nx + 1'), undefined)
})

// What each input lexes to. `start` only says where math might begin; the
// tokenizer decides, so these hold whatever `start` returns.
const lexed = text => {
  const md = new Marked()
  md.use(mathTokens())
  return md.lexer(text)[0].tokens.map(token => [token.type, token.text])
}

test('math tokenizer decides every candidate dollar in running text', () => {
  assert.deepEqual(lexed('price $5 without a close'), [['text', 'price $5 without a close']])
  assert.deepEqual(lexed('costs $5 and $10 per month'), [['text', 'costs $5 and $10 per month']])
  assert.deepEqual(lexed('Pay $3.50 for parts and $6.40 for delivery ($x$).'), [
    ['text', 'Pay $3.50 for parts and $6.40 for delivery ('],
    ['inlineKatex', 'x'], ['text', ').'],
  ])
  assert.deepEqual(lexed('between $5 and $x$'), [['text', 'between $5 and '], ['inlineKatex', 'x']])
  assert.deepEqual(lexed('Pay \\$5, then $a+b$ and $$c$$.'), [
    ['text', 'Pay '], ['escape', '$'], ['text', '5, then '], ['inlineKatex', 'a+b'],
    ['text', ' and '], ['inlineKatex', 'c'], ['text', '.'],
  ])
  assert.deepEqual(lexed('Run `echo $HOME` then $y$'), [
    ['text', 'Run '], ['codespan', 'echo $HOME'], ['text', ' then '], ['inlineKatex', 'y'],
  ])
  assert.deepEqual(lexed('**$5** or *$x$*'), [['strong', '$5'], ['text', ' or '], ['em', '$x$']])
})

test('a line of escaped dollars lexes in linear time', () => {
  // Each `\$` used to make `start` rescan every later dollar to the end of
  // the line, so 800 of them took seconds (cubic in their count).
  const text = `Prices: ${Array.from({ length: 800 }, (_, i) => `\\$${i}`).join(' ')} and $x^2$`
  const started = performance.now()
  const tokens = lexed(text)
  const elapsed = performance.now() - started
  assert.equal(tokens.filter(([type]) => type === 'escape').length, 800)
  assert.deepEqual(tokens.at(-1), ['inlineKatex', 'x^2'])
  assert.ok(elapsed < 200, `lexing took ${Math.round(elapsed)} ms`)
})

test('prices with punctuation or units leave the next bracketed formula intact', () => {
  for (const prefix of ['Costs $5, plus tax (', 'It is $5. See the rate (', 'Costs $5/month (', 'Costs $5k (', '($5) each (', 'Costs $5 [']) {
    const end = prefix.endsWith('[') ? ']' : ')'
    assert.deepEqual(lexed(prefix + '$x$' + end), [
      ['text', prefix], ['inlineKatex', 'x'], ['text', end],
    ])
  }
})

test('an interval ending in a reversed bracket still closes before punctuation', () => {
  for (const formula of ['0 \\in ]-1,1[', '1 \\notin [0,1[']) {
    assert.deepEqual(lexed('$' + formula + '$.'), [['inlineKatex', formula], ['text', '.']])
  }
})
