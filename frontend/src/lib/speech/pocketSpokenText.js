import { wholeNumber } from './spokenNumbers.js'

// What Pocket TTS is given to read in every language but English, which has its
// own rules in englishSpokenText.js. Its models learned from
// transcripts without digits, symbols or quotation marks, and turn them into
// noise, so everything with a digit in it is put into words here first.
// Letters, even rare ones, are read correctly as written.

const words = (text) => text.split(' ')
const DAY = '(0?[1-9]|[12]\\d|3[01])'
const MONTH = '(0?[1-9]|1[0-2])'
// "1.499,99", "82,5", "3.5" and "2.4.1"; a no-break space may group thousands.
const NUMBER = '\\d+(?:[.,\\u00a0\\u202f]\\d+)*'
const CURRENCY = '[€$£]|EUR|USD|GBP|CHF'
const CURRENCY_CODES = Object.freeze({ EUR: '€', USD: '$', GBP: '£', CHF: 'CHF' })

function frenchOrdinal(digits) {
  if (digits === '1') return 'premier'
  const count = wholeNumber(digits, 'fr').replace(/s$/, (s, at, whole) => (/vingts$|cents$/.test(whole) ? '' : s))
  return `${count.replace(/cinq$/, 'cinqu').replace(/neuf$/, 'neuv').replace(/e$/, '')}ième`
}

const DUTCH_ORDINALS = Object.freeze({ 0: 'nulde', 1: 'eerste', 3: 'derde', 8: 'achtste' })
function dutchOrdinal(digits) {
  const last = Number(digits) % 100
  const count = wholeNumber(digits, 'nl')
  const small = last ? last < 20 : Number(digits) === 0
  if (small && DUTCH_ORDINALS[last]) return count.slice(0, -wholeNumber(String(last), 'nl').length) + DUTCH_ORDINALS[last]
  return `${count}${small ? 'de' : 'ste'}`
}

// Units are `[one, many]`, in the feminine list when "1" and "2" agree with it.
const LANGUAGES = Object.freeze({
  de: {
    point: 'Punkt', comma: 'Komma', minus: 'minus', to: 'bis', against: 'zu', percent: 'Prozent', times: 'mal',
    months: words('Januar Februar März April Mai Juni Juli August September Oktober November Dezember'),
    currencies: { '€': ['Euro', 'Euro'], $: ['Dollar', 'Dollar'], '£': ['Pfund', 'Pfund'], CHF: ['Franken', 'Franken'] },
    cents: ' ',
    scales: /^(?:Millionen|Million|Milliarden|Milliarde|Tausend)$/,
    abbreviations: [
      [/\bz\. ?B\./g, 'zum Beispiel'], [/\bd\. ?h\./g, 'das heißt'], [/\bu\. ?a\./g, 'unter anderem'],
      [/\bca\./g, 'circa'], [/\bbzw\./g, 'beziehungsweise'], [/\busw\./g, 'und so weiter'], [/\bggf\./g, 'gegebenenfalls'],
      [/\bevtl\./g, 'eventuell'], [/\binkl\./g, 'inklusive'], [/\bNr\./g, 'Nummer'], [/\bDr\./g, 'Doktor'],
      [/\bMio\./g, 'Millionen'], [/\bMrd\./g, 'Milliarden'], [/\bStd\./g, 'Stunden'], [/\bMin\./g, 'Minuten'],
    ],
    units: {
      '°C': ['Grad Celsius', 'Grad Celsius'], '°': ['Grad', 'Grad'], km: ['Kilometer', 'Kilometer'], m: ['Meter', 'Meter'],
      cm: ['Zentimeter', 'Zentimeter'], mm: ['Millimeter', 'Millimeter'], kg: ['Kilogramm', 'Kilogramm'], g: ['Gramm', 'Gramm'],
      mg: ['Milligramm', 'Milligramm'], l: ['Liter', 'Liter'], ml: ['Milliliter', 'Milliliter'],
      kB: ['Kilobyte', 'Kilobyte'], KB: ['Kilobyte', 'Kilobyte'], MB: ['Megabyte', 'Megabyte'], GB: ['Gigabyte', 'Gigabyte'],
      TB: ['Terabyte', 'Terabyte'], ms: ['Millisekunden', 'Millisekunden'], MHz: ['Megahertz', 'Megahertz'],
      GHz: ['Gigahertz', 'Gigahertz'], W: ['Watt', 'Watt'], kW: ['Kilowatt', 'Kilowatt'], kWh: ['Kilowattstunden', 'Kilowattstunden'],
      'km/h': ['Kilometer pro Stunde', 'Kilometer pro Stunde'], 'm²': ['Quadratmeter', 'Quadratmeter'],
    },
    feminineUnits: { h: ['Stunde', 'Stunden'], min: ['Minute', 'Minuten'], s: ['Sekunde', 'Sekunden'] },
    // German agrees only on "1", and only in front of a noun or its adjective.
    feminine: /(?:e|ei|ung|heit|keit|schaft|ion|tät|App|Mail|Nacht|Zahl|Person|Art)$/,
    alone: /^(?!\p{Lu}|\p{Ll}+e[rs]?$)|^(?:oder|aber|eine?[rs]?)$/u,
    label: /(?:Kapitel|Seite|Nummer|Schritt|Version|Teil|Stufe|Punkt|Phase|Option|Platz) $/i,
  },
  es: {
    point: 'punto', comma: 'coma', minus: 'menos', to: 'a', against: 'a', percent: 'por ciento', times: 'por',
    months: words('enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre'), of: ' de ',
    currencies: { '€': ['euro', 'euros'], $: ['dólar', 'dólares'], '£': ['libra', 'libras'], CHF: ['franco suizo', 'francos suizos'] },
    cents: ' con ',
    scales: /^(?:millones|millón)$/, scaleOf: ' de ',
    ordinals: words('primero segundo tercero cuarto quinto sexto séptimo octavo noveno décimo'),
    abbreviations: [
      [/\bp\. ?ej\./g, 'por ejemplo'], [/\betc\.(?=$|\s+\p{Lu})/gu, 'etcétera.'], [/\betc\./g, 'etcétera'],
      [/\bSra\./g, 'señora'], [/\bSr\./g, 'señor'], [/\bDra\./g, 'doctora'], [/\bDr\./g, 'doctor'],
      [/\b[Nn](?:\.º|º|úm\.)/g, 'número'], [/\bEE\. ?UU\./g, 'Estados Unidos'], [/\baprox\./g, 'aproximadamente'],
    ],
    units: {
      '°C': ['grado centígrado', 'grados centígrados'], '°': ['grado', 'grados'], km: ['kilómetro', 'kilómetros'],
      m: ['metro', 'metros'], cm: ['centímetro', 'centímetros'], mm: ['milímetro', 'milímetros'], kg: ['kilo', 'kilos'],
      g: ['gramo', 'gramos'], mg: ['miligramo', 'miligramos'], l: ['litro', 'litros'], ml: ['mililitro', 'mililitros'],
      kB: ['kilobyte', 'kilobytes'], KB: ['kilobyte', 'kilobytes'], MB: ['megabyte', 'megabytes'], GB: ['gigabyte', 'gigabytes'],
      TB: ['terabyte', 'terabytes'], min: ['minuto', 'minutos'], s: ['segundo', 'segundos'], ms: ['milisegundo', 'milisegundos'],
      MHz: ['megahercio', 'megahercios'], GHz: ['gigahercio', 'gigahercios'], W: ['vatio', 'vatios'], kW: ['kilovatio', 'kilovatios'],
      kWh: ['kilovatio hora', 'kilovatios hora'], 'km/h': ['kilómetro por hora', 'kilómetros por hora'],
      'm²': ['metro cuadrado', 'metros cuadrados'],
    },
    feminineUnits: { h: ['hora', 'horas'] },
    feminine: /(?:as?|ción|ciones|dad|dades)$/,
    alone: /^(?:[yoae]|de|del|en|por|con|es|son|que|al|para|más)$/,
    label: /(?:capítulo|página|número|paso|versión|nivel|parte|opción|punto|fase|artículo) $/i,
  },
  fr: {
    point: 'point', comma: 'virgule', minus: 'moins', to: 'à', against: 'à', percent: 'pour cent', times: 'fois',
    months: words('janvier février mars avril mai juin juillet août septembre octobre novembre décembre'), of: ' ',
    currencies: { '€': ['euro', 'euros'], $: ['dollar', 'dollars'], '£': ['livre', 'livres'], CHF: ['franc suisse', 'francs suisses'] },
    cents: ' ',
    scales: /^(?:millions?|milliards?)$/, scaleOf: ' de ', firstDay: 'premier',
    abbreviations: [
      [/\bp\. ?ex\./g, 'par exemple'], [/\bc\.-à-d\./g, "c'est-à-dire"], [/\benv\./g, 'environ'],
      [/\betc\.(?=$|\s+\p{Lu})/gu, 'et cetera.'], [/\betc\./g, 'et cetera'],
      [/\bM\. (?=\p{Lu})/gu, 'monsieur '], [/\bMme\b/g, 'madame'], [/\bMlle\b/g, 'mademoiselle'], [/\bDr\.? (?=\p{Lu})/gu, 'docteur '],
      [/\b[Nn][°º] ?(?=\d)/g, 'numéro '],
      [/\b1(?:re|ère)\b/g, 'première'], [/\b(\d+)(?:er|e|ème)\b/g, (_, digits) => frenchOrdinal(digits)],
      // "14h30" and "14 h 30" are how French writes a time.
      [/\b(\d{1,2}) ?h ?([0-5]\d)\b/g, '$1:$2'],
    ],
    units: {
      '°C': ['degré Celsius', 'degrés Celsius'], '°': ['degré', 'degrés'], km: ['kilomètre', 'kilomètres'], m: ['mètre', 'mètres'],
      cm: ['centimètre', 'centimètres'], mm: ['millimètre', 'millimètres'], kg: ['kilo', 'kilos'], g: ['gramme', 'grammes'],
      mg: ['milligramme', 'milligrammes'], l: ['litre', 'litres'], L: ['litre', 'litres'], ml: ['millilitre', 'millilitres'],
      kB: ['kilooctet', 'kilooctets'], KB: ['kilooctet', 'kilooctets'], MB: ['mégaoctet', 'mégaoctets'], GB: ['gigaoctet', 'gigaoctets'],
      TB: ['téraoctet', 'téraoctets'], ko: ['kilooctet', 'kilooctets'], Ko: ['kilooctet', 'kilooctets'], Mo: ['mégaoctet', 'mégaoctets'],
      Go: ['gigaoctet', 'gigaoctets'], To: ['téraoctet', 'téraoctets'], MHz: ['mégahertz', 'mégahertz'], GHz: ['gigahertz', 'gigahertz'],
      W: ['watt', 'watts'], kW: ['kilowatt', 'kilowatts'], kWh: ['kilowattheure', 'kilowattheures'],
      'km/h': ['kilomètre heure', 'kilomètres heure'], 'm²': ['mètre carré', 'mètres carrés'],
    },
    feminineUnits: { h: ['heure', 'heures'], min: ['minute', 'minutes'], s: ['seconde', 'secondes'], ms: ['milliseconde', 'millisecondes'] },
    // French agrees only on "1"; the ending rarely tells, so the common words do.
    feminine: /(?:[st]ions?|tés?|ées?|ettes?|ures?|[ae]nces?|elles?|aines?|euses?|ices?|^(?:fois|heures?|minutes?|secondes?|personnes?|pages?|lignes?|étapes?|choses?|réponses?|images?|applis?|apps?|erreurs?|photos?|tâches?|cartes?|places?|parties?|notes?|voix|langues?|nuits?|villes?|tables?|vidéos?|lettres?|listes?|pièces?|copies?|marches?|routes?|clés?|chambres?|parts?|colonnes?))$/i,
    alone: /^(?:et|ou|de|du|des|en|par|avec|est|sont|que|à|au|aux|pour|plus|sur)$/,
    label: /(?:chapitre|page|numéro|étape|version|niveau|partie|option|point|phase|article) $/i,
  },
  it: {
    point: 'punto', comma: 'virgola', minus: 'meno', to: 'a', against: 'a', percent: 'per cento', times: 'per',
    months: words('gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre'), of: ' ',
    currencies: { '€': ['euro', 'euro'], $: ['dollaro', 'dollari'], '£': ['sterlina', 'sterline'], CHF: ['franco svizzero', 'franchi svizzeri'] },
    cents: ' e ',
    scales: /^(?:milioni|milione|miliardi|miliardo)$/, scaleOf: ' di ',
    ordinals: words('primo secondo terzo quarto quinto sesto settimo ottavo nono decimo'), firstDay: 'primo',
    abbreviations: [
      [/\becc\.(?=$|\s+\p{Lu})/gu, 'eccetera.'], [/\becc\./g, 'eccetera'], [/\bad es\./g, 'ad esempio'], [/\bes\./g, 'esempio'],
      [/\bsig\.ra/gi, 'signora'], [/\bsig\./gi, 'signor'], [/\bdott\./gi, 'dottor'], [/\bn(?:\.º|º|°|\.) ?(?=\d)/g, 'numero '],
      [/\bca\./g, 'circa'],
    ],
    units: {
      '°C': ['grado centigrado', 'gradi centigradi'], '°': ['grado', 'gradi'], km: ['chilometro', 'chilometri'], m: ['metro', 'metri'],
      cm: ['centimetro', 'centimetri'], mm: ['millimetro', 'millimetri'], kg: ['chilo', 'chili'], g: ['grammo', 'grammi'],
      mg: ['milligrammo', 'milligrammi'], l: ['litro', 'litri'], ml: ['millilitro', 'millilitri'],
      kB: ['kilobyte', 'kilobyte'], KB: ['kilobyte', 'kilobyte'], MB: ['megabyte', 'megabyte'], GB: ['gigabyte', 'gigabyte'],
      TB: ['terabyte', 'terabyte'], min: ['minuto', 'minuti'], s: ['secondo', 'secondi'], ms: ['millisecondo', 'millisecondi'],
      MHz: ['megahertz', 'megahertz'], GHz: ['gigahertz', 'gigahertz'], W: ['watt', 'watt'], kW: ['chilowatt', 'chilowatt'],
      kWh: ['chilowattora', 'chilowattora'], 'km/h': ['chilometro orario', 'chilometri orari'], 'm²': ['metro quadrato', 'metri quadrati'],
    },
    feminineUnits: { h: ['ora', 'ore'] },
    feminine: /(?:a|ione|tà)$/,
    alone: /^(?:[eoaè]|di|del|da|in|su|per|con|sono|che|al)$/,
    label: /(?:capitolo|pagina|numero|passo|passaggio|versione|livello|parte|opzione|punto|fase|articolo) $/i,
  },
  nl: {
    point: 'punt', comma: 'komma', minus: 'min', to: 'tot', against: 'tegen', percent: 'procent', times: 'keer',
    months: words('januari februari maart april mei juni juli augustus september oktober november december'), of: ' ',
    currencies: { '€': ['euro', 'euro'], $: ['dollar', 'dollar'], '£': ['pond', 'pond'], CHF: ['frank', 'frank'] },
    cents: ' ',
    scales: /^(?:miljoen|miljard|duizend)$/,
    abbreviations: [
      [/\b(?:bijv|bv)\./g, 'bijvoorbeeld'], [/\bd\. ?w\. ?z\./g, 'dat wil zeggen'], [/\bo\. ?a\./g, 'onder andere'],
      [/\benz\.(?=$|\s+\p{Lu})/gu, 'enzovoort.'], [/\benz\./g, 'enzovoort'], [/\bca\./g, 'circa'], [/\bnr\. ?(?=\d)/gi, 'nummer '],
      [/\b[Dd]hr\./g, 'de heer'], [/\bmevr\./gi, 'mevrouw'], [/\bdr\./gi, 'dokter'], [/\bi\. ?p\. ?v\./g, 'in plaats van'],
      [/\bm\. ?b\. ?t\./g, 'met betrekking tot'], [/\bt\/m\b/g, 'tot en met'], [/\bevt\./g, 'eventueel'], [/\bincl\./g, 'inclusief'],
      [/\bmln\b\.?/g, 'miljoen'], [/\bmld\b\.?/g, 'miljard'],
      [/\b(\d+)(?:e|ste|de)\b/g, (_, digits) => dutchOrdinal(digits)],
    ],
    units: {
      '°C': ['graad Celsius', 'graden Celsius'], '°': ['graad', 'graden'], km: ['kilometer', 'kilometer'], m: ['meter', 'meter'],
      cm: ['centimeter', 'centimeter'], mm: ['millimeter', 'millimeter'], kg: ['kilo', 'kilo'], g: ['gram', 'gram'],
      mg: ['milligram', 'milligram'], l: ['liter', 'liter'], ml: ['milliliter', 'milliliter'],
      kB: ['kilobyte', 'kilobyte'], KB: ['kilobyte', 'kilobyte'], MB: ['megabyte', 'megabyte'], GB: ['gigabyte', 'gigabyte'],
      TB: ['terabyte', 'terabyte'], u: ['uur', 'uur'], h: ['uur', 'uur'], min: ['minuut', 'minuten'], s: ['seconde', 'seconden'],
      ms: ['milliseconde', 'milliseconden'], MHz: ['megahertz', 'megahertz'], GHz: ['gigahertz', 'gigahertz'],
      W: ['watt', 'watt'], kW: ['kilowatt', 'kilowatt'], kWh: ['kilowattuur', 'kilowattuur'],
      'km/h': ['kilometer per uur', 'kilometer per uur'], 'km/u': ['kilometer per uur', 'kilometer per uur'], 'm²': ['vierkante meter', 'vierkante meter'],
    },
    // Dutch numbers never change with the noun.
    feminineUnits: {}, feminine: /(?!)/, alone: /(?!)/, label: /(?!)/,
  },
  pt: {
    point: 'ponto', comma: 'vírgula', minus: 'menos', to: 'a', against: 'a', percent: 'por cento', times: 'por',
    months: words('janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro'), of: ' de ',
    currencies: { '€': ['euro', 'euros'], $: ['dólar', 'dólares'], '£': ['libra', 'libras'], CHF: ['franco suíço', 'francos suíços'], R$: ['real', 'reais'] },
    cents: ' e ',
    scales: /^(?:milhões|milhão|bilhões|bilhão)$/, scaleOf: ' de ',
    ordinals: words('primeiro segundo terceiro quarto quinto sexto sétimo oitavo nono décimo'), firstDay: 'primeiro',
    abbreviations: [
      [/\bp\. ?ex\./g, 'por exemplo'], [/\betc\.(?=$|\s+\p{Lu})/gu, 'etcétera.'], [/\betc\./g, 'etcétera'],
      [/\bSra\./g, 'senhora'], [/\bSr\./g, 'senhor'], [/\bDra\./g, 'doutora'], [/\bDr\./g, 'doutor'],
      [/\b[Nn](?:\.º|º|\.) ?(?=\d)/g, 'número '], [/\baprox\./g, 'aproximadamente'],
      // "14h30" is how Portuguese writes a time.
      [/\b(\d{1,2})h([0-5]\d)\b/g, '$1:$2'],
    ],
    units: {
      '°C': ['grau Celsius', 'graus Celsius'], '°': ['grau', 'graus'], km: ['quilômetro', 'quilômetros'], m: ['metro', 'metros'],
      cm: ['centímetro', 'centímetros'], mm: ['milímetro', 'milímetros'], kg: ['quilo', 'quilos'], g: ['grama', 'gramas'],
      mg: ['miligrama', 'miligramas'], l: ['litro', 'litros'], ml: ['mililitro', 'mililitros'],
      kB: ['quilobyte', 'quilobytes'], KB: ['quilobyte', 'quilobytes'], MB: ['megabyte', 'megabytes'], GB: ['gigabyte', 'gigabytes'],
      TB: ['terabyte', 'terabytes'], min: ['minuto', 'minutos'], s: ['segundo', 'segundos'], ms: ['milissegundo', 'milissegundos'],
      MHz: ['mega-hertz', 'mega-hertz'], GHz: ['giga-hertz', 'giga-hertz'], W: ['watt', 'watts'], kW: ['quilowatt', 'quilowatts'],
      kWh: ['quilowatt-hora', 'quilowatts-hora'], 'km/h': ['quilômetro por hora', 'quilômetros por hora'],
      'm²': ['metro quadrado', 'metros quadrados'],
    },
    feminineUnits: { h: ['hora', 'horas'] },
    feminine: /(?:as?|ção|ções|dade|dades|gem|gens)$/,
    alone: /^(?:[eoaé]|ou|de|do|da|em|por|com|são|que|ao|para|mais)$/,
    label: /(?:capítulo|página|número|passo|versão|nível|parte|opção|ponto|fase|artigo) $/i,
  },
})
// Masculine words that end like feminine ones, in Spanish, Italian and Portuguese.
const MASCULINE = /^(?:d[ií]as?|(?:proble|siste|progra|te|dra|cli|idio|diplo)mas?|mapas?|(?:quilo|mili)?gramas?)$/i

function decimals(digits, language) {
  // "82,45" is read "coma cuarenta y cinco"; German names the digits.
  const together = language !== 'de' && digits.length <= 2 && !digits.startsWith('0')
  return together ? wholeNumber(digits, language) : [...digits].map((digit) => wholeNumber(digit, language)).join(' ')
}

/** `{ whole, fraction, mark }` for one written number, or null for a list like "2.4.1". */
function parseNumber(written) {
  const text = written.replace(/[\u00a0\u202f]/g, '.')
  const grouped = /^(\d{1,3}(?:\.\d{3})+)(?:,(\d+))?$/.exec(text) || /^(\d{1,3}(?:,\d{3})+)\.(\d+)$/.exec(text)
  if (grouped) return { whole: grouped[1].replace(/\D/g, ''), fraction: grouped[2] || '', mark: ',' }
  const plain = /^(\d+)(?:([.,])(\d+))?$/.exec(text)
  return plain && { whole: plain[1], fraction: plain[3] || '', mark: plain[2] || ',' }
}

// "neunzehnhundertneunzig" and "negentienhonderdnegentig".
const HUNDREDS = Object.freeze({ de: 'hundert', nl: 'honderd' })
function yearInHundreds(digits, language) {
  const read = (part) => wholeNumber(String(Number(part)), language)
  const rest = digits.slice(2)
  return `${read(digits.slice(0, 2))}${HUNDREDS[language]}${rest === '00' ? '' : read(rest)}`
}

function readNumber(written, language, form = 'count') {
  const rules = LANGUAGES[language]
  const number = parseNumber(written)
  if (!number) {
    return written.split(/[.,\u00a0\u202f]/).map((part) => wholeNumber(part, language)).join(` ${rules.point} `)
  }
  if (number.fraction) {
    const mark = number.mark === ',' ? rules.comma : rules.point
    return `${wholeNumber(number.whole, language)} ${mark} ${decimals(number.fraction, language)}`
  }
  if (HUNDREDS[language] && /^1[1-9]\d\d$/.test(written)) return yearInHundreds(written, language)
  return wholeNumber(number.whole, language, form)
}

/** `written` with the unit or currency `[one, many]` after it, the number agreeing with it. */
function measured(written, [one, many], form, language) {
  return `${readNumber(written, language, form)} ${written === '1' ? one : many}`
}

function money(written, symbol, language) {
  const rules = LANGUAGES[language]
  const names = rules.currencies[CURRENCY_CODES[symbol] || symbol]
  const form = /as?$|^livre/.test(names[0]) ? 'f' : 'm'
  const number = parseNumber(written)
  if (number?.fraction.length !== 2) return measured(written, names, form, language)
  const whole = measured(number.whole, names, form, language)
  return number.fraction === '00' ? whole : `${whole}${rules.cents}${wholeNumber(String(Number(number.fraction)), language)}`
}

/** How a bare number stands before `next`, the word that follows it. */
function formBefore(next, before, rules, language) {
  if (!next || rules.alone.test(next) || rules.label.test(before)) return 'count'
  return rules.feminine.test(next) && !(language !== 'de' && MASCULINE.test(next)) ? 'f' : 'm'
}

function clock(hour, minute, language) {
  const read = (n, form) => wholeNumber(String(Number(n)), language, form)
  const minutes = Number(minute)
  if (language === 'de') return `${read(hour, 'm')} Uhr${minutes ? ` ${read(minute)}` : ''}`
  if (language === 'nl') return `${read(hour)} uur${minutes ? ` ${read(minute)}` : ''}`
  if (language === 'fr') return `${read(hour, 'f')} heure${Number(hour) > 1 ? 's' : ''}${minutes ? ` ${read(minute)}` : ''}`
  if (language === 'pt') return `${read(hour, 'f')}${minutes ? ` e ${read(minute)}` : Number(hour) === 1 ? ' hora' : ' horas'}`
  if (language === 'it') return `${read(hour, 'f')}${minutes ? ` e ${read(minute)}` : ''}`
  return `${read(hour, 'f')}${minutes ? ` ${minutes < 10 ? 'cero ' : ''}${read(minute)}` : ''}`
}

const GERMAN_ORDINALS = Object.freeze({ 1: 'erst', 3: 'dritt', 7: 'siebt', 8: 'acht' })
function germanOrdinal(digits, before) {
  const n = Number(digits)
  const stem = GERMAN_ORDINALS[n] || `${wholeNumber(String(n), 'de')}${n < 20 ? 't' : 'st'}`
  // "der dritte Oktober", "am dritten Oktober", and "Dritter Oktober" on its own.
  if (/\b(?:der|die|das) $/i.test(before)) return `${stem}e`
  return /\p{L} $/u.test(before) ? `${stem}en` : `${stem}er`
}

function germanDates(text) {
  const { months } = LANGUAGES.de
  const named = `(?:${months.join('|')}|Jahrhundert)`
  return text
    .replace(new RegExp(`(?<![\\d.,])${DAY}\\.${MONTH}\\.(\\d{4})(?!\\d)`, 'g'), (_, day, month, year, at, whole) => (
      `${germanOrdinal(day, whole.slice(0, at))} ${months[month - 1]} ${year}`))
    .replace(new RegExp(`(?<=\\b(?:am|vom|zum|ab|bis|den|der|seit) )${DAY}\\.${MONTH}\\.(?!\\d)`, 'gi'), (_, day, month, at, whole) => (
      `${germanOrdinal(day, whole.slice(0, at))} ${months[month - 1]}`))
    .replace(new RegExp(`(?<![\\d.,])(\\d{1,2})\\.(?= (?:(?:und|bis|oder) (?:zum )?\\d{1,2}\\. )?${named})`, 'g'), (_, day, at, whole) => (
      germanOrdinal(day, whole.slice(0, at))))
}

function romanceDates(text, rules) {
  const named = rules.months.join('|')
  const dated = text.replace(new RegExp(`(?<![\\d./-])${DAY}([./-])${MONTH}\\2(\\d{4}|\\d{2})(?![\\d./-]\\d|\\d)`, 'g'), (_, day, mark, month, year) => (
    `${Number(day)}${rules.of}${rules.months[month - 1]}${rules.of}${year.length === 2 ? `20${year}` : year}`))
  const read = dated.replace(/(\d+)\.?([ºª])/g, (match, digits, mark, at, whole) => {
    const after = whole.slice(at + match.length)
    const ordinal = rules.ordinals?.[Number(digits) - 1]
    if (!ordinal) return digits
    if (mark === 'ª') return ordinal.replace(/o$/, 'a')
    // "primer piso", but "el primero".
    return rules === LANGUAGES.es && /^ \p{Ll}/u.test(after) ? ordinal.replace(/ero$/, 'er') : ordinal
  })
  return rules.firstDay
    ? read.replace(new RegExp(`(?<![\\d.,])1(?=${rules.of}(?:${named})\\b)`, 'g'), rules.firstDay)
    : read
}

export function pocketSpokenText(input, language) {
  const rules = LANGUAGES[language]
  const units = { ...rules.units, ...rules.feminineUnits }
  const symbols = Object.keys(units).sort((a, b) => b.length - a.length).join('|')
  const currency = language === 'pt' ? `R\\$|${CURRENCY}` : CURRENCY

  let text = input.normalize('NFC')
    .replace(/["“”„«»‹›()[\]¡¿•]/g, '')
    .replace(/[’‘]/g, "'")
    // A no-break space is a plain one, unless it groups thousands.
    .replace(/(?<!\d)[\u00a0\u202f]|[\u00a0\u202f](?!\d)/g, ' ')
  for (const [pattern, spoken] of rules.abbreviations) text = text.replace(pattern, spoken)
  if (/\d/.test(text)) {
    text = text.replace(/(?<![\d-])(\d{4})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?![\d-])/g, '$3.$2.$1')
    text = language === 'de' ? germanDates(text) : romanceDates(text, rules)
    text = text
      // "21 000": only whole thousands, since "17 256" may be two numbers.
      .replace(/(?<![\d.,])\d{1,3}(?: \d{3})* 000(?!\d)/g, (number) => number.replaceAll(' ', ''))
      // A range whose first end carries its own unit: "10:00–11:30", "10 %–15 %".
      .replace(/(?<=\d(?::\d\d| ?(?:%|€|°C?))) ?[–-] ?(?=[$€£]?\d)/g, ` ${rules.to} `)
      .replace(/(?<![\d:.,])([01]?\d|2[0-4]):([0-5]\d)(?::[0-5]\d)?(?![\d:])(?: ?(?:Uhr|uur|horas|heures|h)\b)?/g, (_, hour, minute) => clock(hour, minute, language))
      .replace(/(?<![\d:.,])([01]?\d|2[0-4])\.([0-5]\d)(?= (?:Uhr|uur)\b) (?:Uhr|uur)/g, (_, hour, minute) => clock(hour, minute, language))
      // "10–15" and "10-15" are ranges, "3-1" and "3:1" a result.
      .replace(new RegExp(`(?<![\\d.,:\\p{L}–-])(${NUMBER}) ?– ?(?=[$€£]?\\d)`, 'gu'), `$1 ${rules.to} `)
      .replace(/(?<![\d.,:\p{L}–-])(\d+)([-:])(?=(\d+)(?![\d–:-]))/gu, (_, from, mark, to) => (
        `${from} ${mark === '-' && Number(from) < Number(to) ? rules.to : rules.against} `))
      .replace(/(?<![\p{L}\p{N}.,])[-−](?=[$€£]?\d)/gu, `${rules.minus} `)
      .replace(/(?<=\d) ?[x×] ?(?=\d)/g, ` ${rules.times} `)
      // "GPT-5", "A4" and "24-Stunden": the number stands on its own.
      .replace(/(?<=\p{L})-?(?=\d)/gu, ' ')
      .replace(/(?<=\d)-(?=\p{L})/gu, ' ')
    text = text
      .replace(new RegExp(`(${currency}) ?(${NUMBER})(?: (\\p{L}+))?`, 'gu'), (match, symbol, written, next) => {
        if (next && rules.scales.test(next)) return `${readNumber(written, language, 'm')} ${next} ${symbol}`
        return `${money(written, symbol, language)}${next ? ` ${next}` : ''}`
      })
      .replace(new RegExp(`(${NUMBER}) ?(${currency})(?![\\p{L}\\d])`, 'gu'), (_, written, symbol) => money(written, symbol, language))
      .replace(new RegExp(`(${NUMBER}) ?%`, 'g'), (_, written) => `${readNumber(written, language)} ${rules.percent}`)
      .replace(new RegExp(`(${NUMBER}) ?(${symbols})(?![\\p{L}\\d²/])`, 'gu'), (_, written, unit) => (
        measured(written, units[unit], unit in rules.feminineUnits ? 'f' : 'm', language)))
      .replace(new RegExp(`(${NUMBER})(?=( ?)(\\p{L}*))`, 'gu'), (_, written, space, next, at, whole) => (
        `${readNumber(written, language, formBefore(next, whole.slice(0, at), rules, language))}${next && !space ? ' ' : ''}`))
  }
  return text
    .replace(new RegExp(`(\\p{L}+) ?(${currency})(?!\\p{L})`, 'gu'), (_, word, symbol) => (
      `${word}${rules.scales.test(word) && rules.scaleOf || ' '}${rules.currencies[CURRENCY_CODES[symbol] || symbol][1]}`))
    .replace(/ de euros/g, language === 'fr' ? " d'euros" : ' de euros')
    .replace(/ ?%/g, ` ${rules.percent}`)
    .replace(/ ?(?:→|[–—]) ?/g, ', ')
    // Marks some of these models never saw: a semicolon, and in French a colon.
    .replace(language === 'fr' ? / ?[;:](?=\s|$)/g : /;/g, ',')
    // Spelled the English way, "byte" is misread in all these languages.
    .replace(/byte/gi, { fr: 'baïte', pt: 'baite' }[language] || 'bait')
}
