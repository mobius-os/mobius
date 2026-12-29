import { test } from 'node:test'
import assert from 'node:assert/strict'

import { pocketSpokenText } from '../speech/pocketSpokenText.js'
import { wholeNumber } from '../speech/spokenNumbers.js'

function reads(language, pairs) {
  for (const [written, spoken] of pairs) assert.equal(pocketSpokenText(written, language), spoken, written)
}

// The models have no digits or symbols in their vocabulary, so none may be left.
test('no digit or money, percent or degree sign survives in any language', () => {
  const text = '3.5, 2.4.1, 1.250,99 €, $5, 10–15 %, -3 °C, 14:30, 28/12/2026, 2026-12-28, GPT-5, 030 1234567, 7×24, R$ 5'
  for (const language of ['de', 'es', 'fr', 'it', 'nl', 'pt']) {
    assert.doesNotMatch(pocketSpokenText(text, language), /[\d€$%°×–]/, language)
  }
})

test('German numbers, dates, times and abbreviations are read as spoken', () => {
  reads('de', [
    ['Am 3. Oktober 1990, vor 36 Jahren.', 'Am dritten Oktober neunzehnhundertneunzig, vor sechsunddreißig Jahren.'],
    ['Der 1. Januar und vom 28.12.2026 an.', 'Der erste Januar und vom achtundzwanzigsten Dezember zweitausendsechsundzwanzig an.'],
    ['1.499,99 € statt 1 €', 'vierzehnhundertneunundneunzig Euro neunundneunzig statt ein Euro'],
    ['5 Mio. € und 82,5 %', 'fünf Millionen Euro und zweiundachtzig Komma fünf Prozent'],
    ['Um 14:30 Uhr, z. B. in 2 Stunden.', 'Um vierzehn Uhr dreißig, zum Beispiel in zwei Stunden.'],
    ['Von 10:00–11:30, ca. 10–15 Minuten.', 'Von zehn Uhr bis elf Uhr dreißig, circa zehn bis fünfzehn Minuten.'],
    ['Kapitel 1 beschreibt 1 Datei.', 'Kapitel eins beschreibt eine Datei.'],
    ['Version 2.4.1 bei -5 °C, 3:1', 'Version zwei Punkt vier Punkt eins bei minus fünf Grad Celsius, drei zu eins'],
  ])
})

test('Spanish, Italian and Portuguese numbers agree with their nouns', () => {
  reads('es', [
    ['1 hora, 21 días, 200 páginas', 'una hora, veintiún días, doscientas páginas'],
    ['El 28/12/2026 a la 1:15', 'El veintiocho de diciembre de dos mil veintiséis a la una quince'],
    ['5 millones € y 21 000 €', 'cinco millones de euros y veintiún mil euros'],
    ['1.º piso, 2.ª planta', 'primer piso, segunda planta'],
  ])
  reads('it', [
    ['1 ora, 23 giorni, 45 MB', 'una ora, ventitré giorni, quarantacinque megabait'],
    ['1 gennaio alle 9:05, 1.250 €', 'primo gennaio alle nove e cinque, milleduecentocinquanta euro'],
  ])
  reads('pt', [
    ['2 horas, 2 dias, 200 páginas', 'duas horas, dois dias, duzentas páginas'],
    ['às 14h30, R$ 3,50', 'às catorze e trinta, três reais e cinquenta'],
  ])
})

test('French and Dutch numbers, dates, times and abbreviations are read as spoken', () => {
  reads('fr', [
    ['Le 1er janvier et le 28/12/2026, à 14h30.', 'Le premier janvier et le vingt-huit décembre deux mille vingt-six, à quatorze heures trente.'],
    ['1\u202f499,99\u00a0€ au lieu de 1 €', 'mille quatre cent quatre-vingt-dix-neuf euros quatre-vingt-dix-neuf au lieu de un euro'],
    ['5 millions € et 82,5\u00a0%', "cinq millions d'euros et quatre-vingt-deux virgule cinq pour cent"],
    ['1 fois, 21 pages, 71 jours, 81 minutes', 'une fois, vingt et une pages, soixante et onze jours, quatre-vingt-une minutes'],
    ['Le 5e étage, p. ex. chez M. Petit.', 'Le cinquième étage, par exemple chez monsieur Petit.'],
    ['Prêt : tout marche ; et toi ?', 'Prêt, tout marche, et toi ?'],
    ['De 10:00–11:30, 45 Mo, page 1', 'De dix heures à onze heures trente, quarante-cinq mégaoctets, page un'],
  ])
  reads('nl', [
    ['Op 3 oktober 1990 en 28-12-2026 om 14:30 uur.', 'Op drie oktober negentienhonderdnegentig en achtentwintig december tweeduizend zesentwintig om veertien uur dertig.'],
    ['€ 1.499,99 en 22,5%', 'veertienhonderdnegenennegentig euro negenennegentig en tweeëntwintig komma vijf procent'],
    ['De 0e, 1e, 3e, 8e en 20e keer, bijv. 10–15 min.', 'De nulde, eerste, derde, achtste en twintigste keer, bijvoorbeeld tien tot vijftien minuten.'],
  ])
})

test('large numbers use each language\'s own scale words', () => {
  assert.equal(wholeNumber('21001000', 'de'), 'einundzwanzig Millionen eintausend')
  assert.equal(wholeNumber('1021000000', 'es'), 'mil veintiún millones')
  assert.equal(wholeNumber('2001003', 'it'), 'due milioni milletré')
  assert.equal(wholeNumber('1500000000', 'pt'), 'um bilhão quinhentos milhões')
  assert.equal(wholeNumber('200280000', 'fr'), 'deux cents millions deux cent quatre-vingt mille')
  assert.equal(wholeNumber('2001101', 'nl'), 'twee miljoen duizend honderdeen')
  assert.equal(wholeNumber('007', 'de'), 'null null sieben', 'a code is read digit by digit')
})

test('quotation marks and brackets go, and a dash becomes a pause', () => {
  reads('de', [['„Komm“, sagte sie (leise) – und ging.', 'Komm, sagte sie leise, und ging.']])
  reads('es', [['¿Qué dices? ¡Vamos!', 'Qué dices? Vamos!']])
  reads('it', [['L’acqua è «fredda».', "L'acqua è fredda."]])
})
