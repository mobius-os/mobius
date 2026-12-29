/** How many elements the browser restyled during `act` and the frames after it:
 * the count behind the time a gesture takes, the same on any machine. */
export async function restyledBy(page, act) {
  const session = await page.context().newCDPSession(page)
  const events = []
  session.on('Tracing.dataCollected', ({ value }) => events.push(...value))
  await session.send('Tracing.start', { categories: 'devtools.timeline', transferMode: 'ReportEvents' })
  await act()
  await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
  const complete = new Promise(done => session.once('Tracing.tracingComplete', done))
  await session.send('Tracing.end')
  await complete
  await session.detach()
  return events.reduce((sum, event) => sum + (event.name === 'UpdateLayoutTree' ? event.args.elementCount || 0 : 0), 0)
}
