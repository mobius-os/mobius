// A wrapped reply, for tests/app-extras.spec.mjs: Möbius's own with a row under it.
export default function Reply({ Original, app, ...props }) {
  return <>
    <Original {...props} />
    <li className="fixture-reply">Under one answer</li>
  </>
}
