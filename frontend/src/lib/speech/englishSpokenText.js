import { wholeNumber } from './spokenNumbers.js'

// What Pocket TTS is given to read in English. Its models learned from
// transcripts without digits or symbols, so every number, date, time and price
// is put into words here first. Ordinary letters and punctuation are read
// correctly as written.

const read = (digits) => wholeNumber(digits, 'en')
const words = (text) => text.split(' ')
const MONTHS = words('January February March April May June July August September October November December')
const SHORT_MONTHS = 'Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec'
const MONTH_NAME = `(?:${MONTHS.join('|')})`
// "1,499.99", "82.5" and "2.4.1".
const NUMBER = '\\d+(?:[.,]\\d+)*'
const CURRENCIES = Object.freeze({
  $: ['dollar', 'dollars', 'cent', 'cents'], '€': ['euro', 'euros', 'cent', 'cents'], '£': ['pound', 'pounds', 'penny', 'pence'],
  USD: ['dollar', 'dollars', 'cent', 'cents'], EUR: ['euro', 'euros', 'cent', 'cents'], GBP: ['pound', 'pounds', 'penny', 'pence'],
  CHF: ['franc', 'francs', 'centime', 'centimes'],
})
const CURRENCY = '[$€£]|USD|EUR|GBP|CHF'
const SCALES = Object.freeze({ k: 'thousand', m: 'million', b: 'billion', bn: 'billion', t: 'trillion', tn: 'trillion' })
const SCALE = '(?: ?(thousand|million|billion|trillion)\\b|(bn|tn|[KkMBbT])\\b)'
const UNITS = Object.freeze({
  '°C': ['degree Celsius', 'degrees Celsius'], '°F': ['degree Fahrenheit', 'degrees Fahrenheit'], '°': ['degree', 'degrees'],
  km: ['kilometer', 'kilometers'], m: ['meter', 'meters'], cm: ['centimeter', 'centimeters'], mm: ['millimeter', 'millimeters'],
  mi: ['mile', 'miles'], ft: ['foot', 'feet'], kg: ['kilogram', 'kilograms'], g: ['gram', 'grams'], mg: ['milligram', 'milligrams'],
  lb: ['pound', 'pounds'], lbs: ['pound', 'pounds'], oz: ['ounce', 'ounces'], L: ['liter', 'liters'], l: ['liter', 'liters'],
  ml: ['milliliter', 'milliliters'], mL: ['milliliter', 'milliliters'],
  kB: ['kilobyte', 'kilobytes'], KB: ['kilobyte', 'kilobytes'], MB: ['megabyte', 'megabytes'], GB: ['gigabyte', 'gigabytes'], TB: ['terabyte', 'terabytes'],
  h: ['hour', 'hours'], hr: ['hour', 'hours'], hrs: ['hour', 'hours'], min: ['minute', 'minutes'], mins: ['minute', 'minutes'],
  s: ['second', 'seconds'], sec: ['second', 'seconds'], ms: ['millisecond', 'milliseconds'],
  Hz: ['hertz', 'hertz'], kHz: ['kilohertz', 'kilohertz'], MHz: ['megahertz', 'megahertz'], GHz: ['gigahertz', 'gigahertz'],
  W: ['watt', 'watts'], kW: ['kilowatt', 'kilowatts'], kWh: ['kilowatt hour', 'kilowatt hours'],
  'km/h': ['kilometer per hour', 'kilometers per hour'], mph: ['mile per hour', 'miles per hour'], 'm²': ['square meter', 'square meters'],
  px: ['pixel', 'pixels'],
})
const UNIT = Object.keys(UNITS).sort((a, b) => b.length - a.length).join('|')
const ABBREVIATIONS = Object.freeze([
  [/\be\.g\.,?/g, 'for example'], [/\bi\.e\.,?/g, 'that is'], [/\betc\.(?=$|\s+\p{Lu})/gu, 'et cetera.'], [/\betc\./g, 'et cetera'],
  [/\bvs?\.(?= )/g, 'versus'], [/\bapprox\./g, 'approximately'], [/\bNo\. ?(?=\d)/g, 'number '], [/\bDr\./g, 'Doctor'],
  [/\bMr\./g, 'Mister'], [/\bMrs\./g, 'Missus'], [/\bw\/o\b/g, 'without'], [/\bw\/(?= )/g, 'with'],
])
const WEEKDAYS = Object.freeze({ Mon: 'Monday', Tue: 'Tuesday', Tues: 'Tuesday', Wed: 'Wednesday', Thu: 'Thursday', Thur: 'Thursday', Thurs: 'Thursday', Fri: 'Friday', Sat: 'Saturday', Sun: 'Sunday' })
const ORDINALS = Object.freeze({ one: 'first', two: 'second', three: 'third', five: 'fifth', eight: 'eighth', nine: 'ninth', twelve: 'twelfth' })
const BEFORE_DATE = new RegExp(`\\b(${Object.keys(WEEKDAYS).join('|')})\\b\\.?(?=,? (?:\\d|${MONTH_NAME}\\b|(?:${SHORT_MONTHS})\\b))`, 'g')
// What a year follows, even when a noun comes after it ("in 2019 people said").
const BEFORE_YEAR = new RegExp(`(?:\\b(?:in|since|by|from|until|till|before|after|during|year|late|early|mid|of|spring|summer|autumn|fall|winter|${MONTH_NAME}|${SHORT_MONTHS})|©)[ -]$`, 'i')

function ordinal(digits) {
  const spoken = read(String(Number(digits)))
  const last = /[a-z]+$/.exec(spoken)[0]
  const ending = ORDINALS[last] || (last.endsWith('y') ? `${last.slice(0, -1)}ieth` : `${last}th`)
  return spoken.slice(0, -last.length) + ending
}

function year(digits) {
  const century = digits.slice(0, 2)
  const rest = Number(digits.slice(2))
  if (digits.startsWith('200')) return read(digits)
  if (!rest) return `${read(century)} hundred`
  return `${read(century)} ${rest < 10 ? `oh ${read(String(rest))}` : read(String(rest))}`
}
const isYear = (digits) => /^(?:1[1-9]|20)\d\d$/.test(digits)

function amount(written) {
  const grouped = /^\d{1,3}(?:,\d{3})+(?=\.|$)/.test(written) ? written.replaceAll(',', '') : written
  const [whole, ...parts] = grouped.split(/[.,]/)
  if (!parts.length) return read(whole)
  if (parts.length > 1) return [whole, ...parts].map(read).join(' point ')
  return `${read(whole)} point ${[...parts[0]].map(read).join(' ')}`
}

const spelled = (digits) => [...digits].map(read).join(' ')
const count = (written, [one, many]) => `${amount(written)} ${written === '1' ? one : many}`

function money(written, symbol) {
  const names = CURRENCIES[symbol]
  const cents = /^([\d,]+)\.(\d\d)$/.exec(written)
  if (!cents) return count(written, names)
  const small = Number(cents[2]) ? count(String(Number(cents[2])), names.slice(2)) : ''
  if (Number(cents[1]) === 0 && small) return small
  return `${count(cents[1], names)}${small ? ` and ${small}` : ''}`
}

function clock(hour, minute, half) {
  const hours = Number(hour)
  const side = half ? ` ${half[0].toUpperCase()}M` : hours > 12 && hours < 24 ? ' PM' : ''
  const shown = read(String(hours > 12 && hours < 24 ? hours - 12 : hours))
  if (!Number(minute)) return side ? `${shown}${side}` : hours === 0 || hours === 24 ? 'midnight' : `${shown} o'clock`
  return `${shown} ${minute[0] === '0' ? `oh ${read(minute[1])}` : read(minute)}${side}`
}

function dates(text) {
  const day = '(0?[1-9]|[12]\\d|3[01])'
  return text
    .replace(new RegExp(`\\b(${SHORT_MONTHS})\\b\\.?(?= \\d)`, 'g'), (_, short) => MONTHS.find((month) => month.startsWith(short.slice(0, 3))))
    .replace(/(?<![\d-])(\d{4})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?![\d-])/g, (_, y, m, d) => `${MONTHS[m - 1]} ${ordinal(d)}, ${year(y)}`)
    .replace(/(?<![\d/])(\d{1,2})\/(\d{1,2})\/(\d{4})(?![\d/])/g, (match, a, b, y) => {
      const [m, d] = Number(a) > 12 ? [b, a] : [a, b]
      return Number(m) >= 1 && Number(m) <= 12 && Number(d) >= 1 && Number(d) <= 31 ? `${MONTHS[m - 1]} ${ordinal(d)}, ${year(y)}` : match
    })
    .replace(new RegExp(`(${MONTH_NAME}) ${day}(?:st|nd|rd|th)? ?[-–] ?${day}(?:st|nd|rd|th)?(?!\\d)`, 'g'), (_, m, a, b) => `${m} ${ordinal(a)} to ${ordinal(b)}`)
    .replace(new RegExp(`(${MONTH_NAME}) ${day}(?:st|nd|rd|th)?(?![\\d:.]\\d|\\d)`, 'g'), (_, m, d) => `${m} ${ordinal(d)}`)
    .replace(new RegExp(`(?<![\\d.,])${day}(?:st|nd|rd|th)? (?=${MONTH_NAME}\\b)`, 'g'), (_, d) => `${ordinal(d)} of `)
}

export function englishSpokenText(input) {
  let text = input.normalize('NFC').replace(/["“”«»[\]•]/g, '')
    // A bracketed aside is a pause on either side of it.
    .replace(/ \(/g, ', ').replace(/\)(?= ?[\p{L}\d])/gu, ',').replace(/[()]/g, '')
    .replace(/[’‘]/g, "'")
    // "U.S.-China" and "UK-EU" are garbled; "US-China" and "UK EU" are not.
    .replace(/\b(?:[A-Z]\.){2,}(?=-[A-Z])/g, (letters) => letters.replaceAll('.', ''))
    .replace(/(?<=\b[A-Z]{2,3})-(?=[A-Z]{2,3}\b)/g, ' ')
  for (const [pattern, spoken] of ABBREVIATIONS) text = text.replace(pattern, spoken)
  // "Sat, 4 July" and "Mon 9:00", but never "Sat down" or "Sun".
  text = text.replace(BEFORE_DATE, (_, day) => WEEKDAYS[day])
  if (/\d/.test(text)) {
    text = dates(text)
      .replace(/\b24\/7\b/g, 'twenty-four seven')
      // A phone or serial number is read digit by digit, in its groups.
      .replace(/(?<![\w-])(?:\+?\d+(?:[- ]\d{2,}){2,}|\d{3}-\d{4})(?![\w-])/g, (match) => match.replace('+', 'plus ').replace(/\d+/g, spelled).replaceAll('-', ', '))
      .replace(/\b([ap])\.m\.(?=$|\s+\p{Lu})/gu, '$1m.').replace(/\b([ap])\.m\./g, '$1m')
      .replace(/(?<=\d(?: ?[AaPp][Mm])?) ?[–-] ?(?=\d{1,2}(?::\d\d| ?[AaPp][Mm]))/g, ' to ')
      .replace(/(?<![\d:.,])([01]?\d|2[0-4]):([0-5]\d)(?::[0-5]\d)?(?![\d:])(?: ?([AaPp])[Mm]\b)?/g, (_, hour, minute, half) => clock(hour, minute, half))
      .replace(/(?<![\d:.,])(1[0-2]|[1-9]) ?([AaPp])[Mm]\b/g, (_, hour, half) => clock(hour, '00', half))
      // "10–15", "$10-$15" and "4%–5%" are ranges.
      .replace(new RegExp(`(?<![\\w.,:–-])([$€£]?${NUMBER}(?:%|°[CF]?|[KkMB])?) ?[–-] ?(?=[$€£]?\\d)(?!\\d+-)`, 'g'), '$1 to ')
      .replace(/(?<= to |[\d%] )[–-] ?(?=[$€£]?\d)/g, 'to ')
      .replace(/(?<![\p{L}\p{N}.,])[-−](?=[$€£]?\d)/gu, 'minus ')
      .replace(/(?<=\d) ?[x×] ?(?=\d)/g, ' by ')
      .replace(/(?<![\d.,])(\d+)[x×](?![\p{L}\d])/gu, (_, times) => `${read(times)} times`)
      .replace(/#(?=\d)/g, 'number ')
      .replace(/(?<![\d/.])1\/2(?![\d/])/g, 'one half').replace(/(?<![\d/.])1\/4(?![\d/])/g, 'one quarter').replace(/(?<![\d/.])3\/4(?![\d/])/g, 'three quarters')
      .replace(/(?<![\d/.])(\d+)\/(\d+)(?![\d/])/g, '$1 out of $2')
      .replace(/(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)(?:st|nd|rd|th)\b/g, (_, digits) => ordinal(digits.replaceAll(',', '')))
      .replace(/(?<![\w.,])'?((?:1[1-9]|20)?)([1-9]0)'?s\b/g, (_, century, tens) => (
        `${century ? `${read(century)} ` : ''}${read(tens).replace(/y$/, 'ies').replace(/n$/, 'ns')}`))
      // "GPT-5", "A4" and "24-hour": the number stands on its own.
      .replace(/(?<=\p{L})-?(?=\d)/gu, ' ')
      .replace(/(?<=\d)-(?=\p{L})/gu, ' ')
      .replace(new RegExp(`(${CURRENCY}) ?(${NUMBER})${SCALE}`, 'g'), (_, symbol, written, scale, short) => (
        `${amount(written)} ${scale || SCALES[short.toLowerCase()]} ${CURRENCIES[symbol][1]}`))
      .replace(new RegExp(`(${CURRENCY}) ?(${NUMBER})`, 'g'), (_, symbol, written) => money(written, symbol))
      .replace(new RegExp(`(${NUMBER}) ?(${CURRENCY})(?![\\p{L}\\d])`, 'gu'), (_, written, symbol) => money(written, symbol))
      .replace(new RegExp(`(${NUMBER}) ?%`, 'g'), (_, written) => `${amount(written)} percent`)
      .replace(new RegExp(`(${NUMBER}) ?(${UNIT})(?![\\p{L}\\d²/])`, 'gu'), (match, written, unit, at, whole) => (
        // "a 62 MB file", but "62 MB free".
        `${amount(written)} ${UNITS[unit][written === '1' || /^ (?:files?|models?|downloads?|uploads?|limit|disk|drive|image|video)\b/.test(whole.slice(at + match.length)) ? 0 : 1]}`))
      .replace(new RegExp(`(${NUMBER})(bn|tn|[KkMBbT])\\b`, 'g'), (_, written, short) => `${amount(written)} ${SCALES[short.toLowerCase()]}`)
      .replace(/(?<=\d)\+/g, ' plus')
      .replace(new RegExp(`(${NUMBER})(?=( ?)(\\p{L}*))`, 'gu'), (_, written, space, next, at, whole) => {
        const counts = space && /^\p{Ll}{3,}/u.test(next) && !/^(?:and|but|was|were|with|the|for|has|had|will|when|until|onwards?)$/.test(next)
        const spoken = isYear(written) && (!counts || BEFORE_YEAR.test(whole.slice(0, at))) ? year(written) : amount(written)
        return `${spoken}${next && !space ? ' ' : ''}`
      })
  }
  return text.replace(/ ?%/g, ' percent').replace(/ ?(?:→|[–—]) ?/g, ', ')
}
