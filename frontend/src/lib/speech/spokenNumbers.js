// Whole numbers in words, for the Pocket TTS languages: those models learned
// from transcripts almost without digits and misread or skip them.
//
// `form` is how the number stands in its sentence: 'count' on its own ("uno"),
// or 'm' and 'f' in front of a masculine or feminine noun ("un", "una").

const split = (words) => words.split(' ')

const GERMAN = Object.freeze({
  small: split('null eins zwei drei vier fünf sechs sieben acht neun zehn elf zwölf dreizehn vierzehn fünfzehn sechzehn siebzehn achtzehn neunzehn'),
  tens: split('- - zwanzig dreißig vierzig fünfzig sechzig siebzig achtzig neunzig'),
})

function germanBelowThousand(n, one) {
  if (n === 1) return one
  if (n < 20) return GERMAN.small[n]
  if (n < 100) return `${n % 10 ? `${germanBelowThousand(n % 10, 'ein')}und` : ''}${GERMAN.tens[Math.floor(n / 10)]}`
  return `${germanBelowThousand(Math.floor(n / 100), 'ein')}hundert${n % 100 ? germanBelowThousand(n % 100, one) : ''}`
}

function german(n, form) {
  if (n === 1 && form !== 'count') return form === 'f' ? 'eine' : 'ein'
  return withScales(n, [['eine Milliarde', 'Milliarden'], ['eine Million', 'Millionen']], (rest) => {
    const thousands = Math.floor(rest / 1000)
    return `${thousands ? `${germanBelowThousand(thousands, 'ein')}tausend` : ''}${
      rest % 1000 || !thousands ? germanBelowThousand(rest % 1000, 'eins') : ''}`
  })
}

const SPANISH = Object.freeze({
  small: split('cero uno dos tres cuatro cinco seis siete ocho nueve diez once doce trece catorce quince dieciséis diecisiete dieciocho diecinueve veinte veintiuno veintidós veintitrés veinticuatro veinticinco veintiséis veintisiete veintiocho veintinueve'),
  tens: split('- - - treinta cuarenta cincuenta sesenta setenta ochenta noventa'),
  hundreds: split('- ciento doscientos trescientos cuatrocientos quinientos seiscientos setecientos ochocientos novecientos'),
})

function spanishBelowThousand(n, form) {
  if (n === 100) return 'cien'
  if (n >= 100) {
    const hundreds = SPANISH.hundreds[Math.floor(n / 100)]
    return `${form === 'f' ? hundreds.replace(/os$/, 'as') : hundreds}${n % 100 ? ` ${spanishBelowThousand(n % 100, form)}` : ''}`
  }
  const words = n < 30
    ? SPANISH.small[n]
    : `${SPANISH.tens[Math.floor(n / 10)]}${n % 10 ? ` y ${SPANISH.small[n % 10]}` : ''}`
  if (form === 'count') return words
  return form === 'f' ? words.replace(/uno$/, 'una') : words.replace(/veintiuno$/, 'veintiún').replace(/uno$/, 'un')
}

function spanish(n, form) {
  // A Spanish "billón" is a million millions, so a thousand millions is "mil millones".
  return withScales(n, [null, ['un millón', 'millones']], (rest, scaling) => {
    const thousands = Math.floor(rest / 1000)
    return [
      thousands > 1 && spanishBelowThousand(thousands, 'm'),
      thousands && 'mil',
      (rest % 1000 || !thousands) && spanishBelowThousand(rest % 1000, scaling ? 'm' : form),
    ].filter(Boolean).join(' ')
  })
}

const ITALIAN = Object.freeze({
  small: split('zero uno due tre quattro cinque sei sette otto nove dieci undici dodici tredici quattordici quindici sedici diciassette diciotto diciannove'),
  tens: split('- - venti trenta quaranta cinquanta sessanta settanta ottanta novanta'),
})

function italianBelowThousand(n) {
  if (n < 20) return ITALIAN.small[n]
  if (n < 100) {
    const tens = ITALIAN.tens[Math.floor(n / 10)]
    // "ventuno" and "ventotto" drop the vowel, "ventitré" gains an accent.
    if (n % 10 === 1 || n % 10 === 8) return tens.slice(0, -1) + ITALIAN.small[n % 10]
    return tens + (n % 10 === 3 ? 'tré' : n % 10 ? ITALIAN.small[n % 10] : '')
  }
  const rest = n % 100 ? italianBelowThousand(n % 100) : ''
  const hundreds = `${n < 200 ? '' : ITALIAN.small[Math.floor(n / 100)]}cento`
  return hundreds + (rest === 'tre' ? 'tré' : rest)
}

function italian(n, form) {
  if (n === 1 && form !== 'count') return form === 'f' ? 'una' : 'un'
  return withScales(n, [['un miliardo', 'miliardi'], ['un milione', 'milioni']], (rest) => {
    const thousands = Math.floor(rest / 1000)
    const last = rest % 1000 || !thousands ? italianBelowThousand(rest % 1000) : ''
    if (!thousands) return last
    const head = thousands === 1 ? 'mille' : `${italianBelowThousand(thousands).replace(/é$/, 'e')}mila`
    return head + (last === 'tre' ? 'tré' : last)
  })
}

// Brazilian forms ("dezesseis", "bilhão"), which most speakers use.
const PORTUGUESE = Object.freeze({
  small: split('zero um dois três quatro cinco seis sete oito nove dez onze doze treze catorze quinze dezesseis dezessete dezoito dezenove'),
  tens: split('- - vinte trinta quarenta cinquenta sessenta setenta oitenta noventa'),
  hundreds: split('- cento duzentos trezentos quatrocentos quinhentos seiscentos setecentos oitocentos novecentos'),
})

function portugueseBelowThousand(n, form) {
  if (n === 100) return 'cem'
  if (n >= 100) {
    const hundreds = PORTUGUESE.hundreds[Math.floor(n / 100)]
    return `${form === 'f' ? hundreds.replace(/os$/, 'as') : hundreds}${n % 100 ? ` e ${portugueseBelowThousand(n % 100, form)}` : ''}`
  }
  if (n >= 20) return `${PORTUGUESE.tens[Math.floor(n / 10)]}${n % 10 ? ` e ${portugueseBelowThousand(n % 10, form)}` : ''}`
  if (form === 'f' && n === 1) return 'uma'
  return form === 'f' && n === 2 ? 'duas' : PORTUGUESE.small[n]
}

function portuguese(n, form) {
  return withScales(n, [['um bilhão', 'bilhões'], ['um milhão', 'milhões']], (rest, scaling) => {
    const agreed = scaling ? 'm' : form
    const thousands = Math.floor(rest / 1000)
    const last = rest % 1000
    if (!thousands) return portugueseBelowThousand(last, agreed)
    const head = thousands === 1 ? 'mil' : `${portugueseBelowThousand(thousands, agreed)} mil`
    if (!last) return head
    return `${head}${last < 100 || last % 100 === 0 ? ' e ' : ' '}${portugueseBelowThousand(last, agreed)}`
  })
}

const FRENCH = Object.freeze({
  small: split('zéro un deux trois quatre cinq six sept huit neuf dix onze douze treize quatorze quinze seize dix-sept dix-huit dix-neuf'),
  tens: split('- - vingt trente quarante cinquante soixante soixante quatre-vingt quatre-vingt'),
})

function frenchBelowHundred(n) {
  if (n < 20) return FRENCH.small[n]
  // Seventy-one is "sixty and eleven", ninety-one "four twenties eleven".
  const tens = Math.floor(n / 10)
  const rest = tens === 7 || tens === 9 ? n % 20 : n % 10
  if (!rest) return `${FRENCH.tens[tens]}${tens === 8 ? 's' : ''}`
  return `${FRENCH.tens[tens]}${(rest === 1 || rest === 11) && tens < 8 ? ' et ' : '-'}${FRENCH.small[rest]}`
}

function frenchBelowThousand(n) {
  if (n < 100) return frenchBelowHundred(n)
  const hundreds = Math.floor(n / 100)
  const many = hundreds > 1 ? `${FRENCH.small[hundreds]} cent` : 'cent'
  return n % 100 ? `${many} ${frenchBelowHundred(n % 100)}` : `${many}${hundreds > 1 ? 's' : ''}`
}

function french(n, form) {
  const words = withScales(n, [['un milliard', 'milliards'], ['un million', 'millions']], (rest) => {
    const thousands = Math.floor(rest / 1000)
    return [
      // "deux cents", but "deux cent mille".
      thousands > 1 && frenchBelowThousand(thousands).replace(/(cent|vingt)s$/, '$1'),
      thousands && 'mille',
      (rest % 1000 || !thousands) && frenchBelowThousand(rest % 1000),
    ].filter(Boolean).join(' ')
  })
  return form === 'f' ? words.replace(/(^|[ -])un$/, '$1une') : words
}

const DUTCH = Object.freeze({
  small: split('nul een twee drie vier vijf zes zeven acht negen tien elf twaalf dertien veertien vijftien zestien zeventien achttien negentien'),
  tens: split('- - twintig dertig veertig vijftig zestig zeventig tachtig negentig'),
})

function dutchBelowThousand(n) {
  if (n < 20) return DUTCH.small[n]
  if (n < 100) {
    const unit = n % 10 ? DUTCH.small[n % 10] : ''
    return `${unit}${unit && (unit.endsWith('e') ? 'ën' : 'en')}${DUTCH.tens[Math.floor(n / 10)]}`
  }
  const hundreds = `${n < 200 ? '' : DUTCH.small[Math.floor(n / 100)]}honderd`
  return `${hundreds}${n % 100 ? dutchBelowThousand(n % 100) : ''}`
}

function dutch(n) {
  return withScales(n, [['een miljard', 'miljard'], ['een miljoen', 'miljoen']], (rest) => {
    const thousands = Math.floor(rest / 1000)
    return [
      thousands && `${thousands > 1 ? dutchBelowThousand(thousands) : ''}duizend`,
      (rest % 1000 || !thousands) && dutchBelowThousand(rest % 1000),
    ].filter(Boolean).join(' ')
  })
}

const ENGLISH = Object.freeze({
  small: split('zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'),
  tens: split('- - twenty thirty forty fifty sixty seventy eighty ninety'),
})

function englishBelowThousand(n) {
  if (n < 20) return ENGLISH.small[n]
  if (n < 100) return `${ENGLISH.tens[Math.floor(n / 10)]}${n % 10 ? `-${ENGLISH.small[n % 10]}` : ''}`
  return `${ENGLISH.small[Math.floor(n / 100)]} hundred${n % 100 ? ` ${englishBelowThousand(n % 100)}` : ''}`
}

function english(n) {
  return withScales(n, [['one billion', 'billion'], ['one million', 'million']], (rest) => {
    const thousands = Math.floor(rest / 1000)
    return [
      thousands && `${englishBelowThousand(thousands)} thousand`,
      (rest % 1000 || !thousands) && englishBelowThousand(rest % 1000),
    ].filter(Boolean).join(' ')
  })
}

/** `n` with its thousand millions and millions named, what is left read by `small`. */
function withScales(n, [billions, millions], small) {
  const words = []
  let rest = n
  for (const [size, names] of [[1e9, billions], [1e6, millions]]) {
    if (!names) continue
    const count = Math.floor(rest / size)
    rest %= size
    if (count) words.push(count === 1 ? names[0] : `${small(count, true)} ${names[1]}`)
  }
  if (rest || !words.length) words.push(small(rest, false))
  return words.join(' ')
}

const LANGUAGES = Object.freeze({
  en: english, de: german, es: spanish, fr: french, it: italian, nl: dutch, pt: portuguese,
})

/** Digits past this many are read one by one, like a phone number. */
const MAX_SPOKEN_DIGITS = 12

export function wholeNumber(digits, language, form = 'count') {
  const read = LANGUAGES[language]
  if (digits.length > MAX_SPOKEN_DIGITS || (digits.length > 1 && digits.startsWith('0'))) {
    return [...digits].map((digit) => read(Number(digit), 'count')).join(' ')
  }
  return read(Number(digits), form)
}
