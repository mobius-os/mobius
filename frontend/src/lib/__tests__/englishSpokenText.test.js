import test from 'node:test'
import assert from 'node:assert/strict'
import { englishSpokenText } from '../speech/englishSpokenText.js'

function reads(pairs) {
  for (const [written, spoken] of pairs) assert.equal(englishSpokenText(written), spoken, written)
}

test('dates, weekdays and times are read as spoken', () => {
  reads([
    ['On Dec 28, 2026 at 10:30 am we met.', 'On December twenty-eighth, twenty twenty-six at ten thirty AM we met.'],
    ['Your flight on Mar 3 leaves at 6:05 pm.', 'Your flight on March third leaves at six oh five PM.'],
    ['Due by 31 Jan 2027.', 'Due by thirty-first of January twenty twenty-seven.'],
    ['Meet from 14:00–15:30.', 'Meet from two PM to three thirty PM.'],
    ['On Sat, 4 July or Fri, Dec 4.', 'On Saturday, fourth of July or Friday, December fourth.'],
    ['On 2026-08-12 it rained.', 'On August twelfth, twenty twenty-six it rained.'],
  ])
})

test('ordinary words that look like short weekdays and months stay as they are', () => {
  reads([['She sat in the sun.', 'She sat in the sun.'], ['Sat down in May.', 'Sat down in May.'], ['The Sun rises.', 'The Sun rises.']])
})

test('prices, sizes, amounts and ranges are read as spoken', () => {
  reads([
    ['$1,499.99, down from $1.8M', 'one thousand four hundred ninety-nine dollars and ninety-nine cents, down from one point eight million dollars'],
    ['The 62 MB file is 6.4 MB.', 'The sixty-two megabyte file is six point four megabytes.'],
    ['He ran 42.2 km in 3 h 25 min.', 'He ran forty-two point two kilometers in three hours twenty-five minutes.'],
    ['a 4.00%–4.25% range', 'a four point zero zero percent to four point two five percent range'],
    ['It takes 5-10 minutes.', 'It takes five to ten minutes.'],
    ['It is -5°C.', 'It is minus five degrees Celsius.'],
  ])
})

test('years, versions, names and phone numbers are told apart', () => {
  reads([
    ['In 1998, 1500 people came.', 'In nineteen ninety-eight, one thousand five hundred people came.'],
    ['GPT-5.2 and version 2.4.1', 'GPT five point two and version two point four point one'],
    ['Call 555-0142 or 387-061-123.', 'Call five five five, zero one four two or three eight seven, zero six one, one two three.'],
    ['COVID-19 and an F-16', 'COVID nineteen and an F sixteen'],
    ['U.S.-China and UK-EU talks on “AI”', 'US-China and UK EU talks on AI'],
  ])
})

test('no digit is left for the voice to guess at', () => {
  const text = '3.5, 2.4.1, 1,250.99, $5, 10–15%, -3°C, 14:30, 12/28/2026, 2026-12-28, 030 1234567, 7×24, 1990s, 5th, 1/2, 12 km/h'
  assert.doesNotMatch(englishSpokenText(text), /[\d$%°×–]/)
})
