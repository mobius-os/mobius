/* @mobius/ui controls: Button, IconButton, Field, Input, Textarea, Select,
   SearchField, Checkbox, RadioGroup, Radio, Switch, Slider, SegmentedControl,
   Tabs, Tab, TabPanel. */
import { Children, createContext, forwardRef, isValidElement, useContext, useRef, useState } from 'react'
import { Search, X } from '@openai/apps-sdk-ui/components/Icon'
import { cx, rovingKeyDown, useIsoLayoutEffect, useStableId } from './internal.js'
import { Spinner } from './feedback.jsx'

/* variant: filled (default, the one main action) | outline | ghost | strong
   (the inverted circle-style main action, e.g. Send or New).
   color: "danger" is a tone (red label and edge), never a red fill.
   size: sm 32 | md 36 (default) | lg 44. A thumb gets 44px either way. */
export const Button = forwardRef(function Button(
  { variant = 'filled', color, size = 'md', block, loading, disabled, icon, iconEnd, type = 'button', className, children, href, ...rest },
  ref,
) {
  const props = {
    ref,
    className: cx('m-btn', className),
    'data-variant': variant === 'filled' ? undefined : variant,
    'data-color': color || undefined,
    'data-size': size === 'md' ? undefined : size,
    'data-block': block ? '' : undefined,
    'data-loading': loading ? '' : undefined,
    'aria-busy': loading || undefined,
    ...rest,
  }
  const content = <>{icon}{children}{iconEnd}{loading ? <Spinner size={16} label="" /> : null}</>
  if (href) {
    // A link has no disabled state of its own: without an address and a click
    // handler it neither opens nor runs anything, and still reads as a link.
    if (disabled || loading) return <a {...props} role="link" aria-disabled="true" onClick={undefined}>{content}</a>
    return <a href={href} {...props}>{content}</a>
  }
  return <button type={type} disabled={disabled || loading} {...props}>{content}</button>
})

/* An icon-only button always carries a name for screen readers. */
export const IconButton = forwardRef(function IconButton({ label, icon, variant = 'ghost', size = 'md', children, ...rest }, ref) {
  return (
    <Button ref={ref} variant={variant} size={size} aria-label={label} title={rest.title ?? label} data-icon-only="" {...rest}>
      {icon || children}
    </Button>
  )
})

/* Label, hint and error around one control. The control gets the ids; one
   with an id of its own reports it, so the label still names it. */
const FieldContext = createContext(null)
export function Field({ label, hint, error, children, id, className }) {
  const controlId = useStableId(id, 'field')
  const [ownId, setOwnId] = useState(null)
  const hintId = hint ? `${controlId}-hint` : undefined
  const errorId = error ? `${controlId}-error` : undefined
  const describedBy = [hintId, errorId].filter(Boolean).join(' ') || undefined
  return (
    <FieldContext.Provider value={{ id: controlId, labelId: label ? `${controlId}-label` : undefined, describedBy, invalid: !!error, setOwnId }}>
      <div className={cx('m-field', className)}>
        {label ? <label className="m-field__label" id={`${controlId}-label`} htmlFor={ownId ?? controlId}>{label}</label> : null}
        {children}
        {hint ? <p className="m-field__hint" id={hintId}>{hint}</p> : null}
        {error ? <p className="m-field__error" id={errorId} role="alert">{error}</p> : null}
      </div>
    </FieldContext.Provider>
  )
}
function useFieldProps(rest) {
  const field = useContext(FieldContext)
  const setOwnId = field?.setOwnId
  useIsoLayoutEffect(() => {
    if (!setOwnId || rest.id === undefined) return undefined
    setOwnId(rest.id)
    return () => setOwnId(null)
  }, [setOwnId, rest.id])
  if (!field) return rest
  return {
    ...rest,
    id: rest.id ?? field.id,
    'aria-describedby': rest['aria-describedby'] ?? field.describedBy,
    'aria-invalid': rest['aria-invalid'] ?? (field.invalid || undefined),
  }
}
/* The same for a group, which a <label for> cannot name: the field's label and
   the group's own one together. */
function useGroupProps(rest, ownLabelId) {
  const field = useContext(FieldContext)
  const labels = [field?.labelId, ownLabelId].filter(Boolean).join(' ')
  return { ...useFieldProps(rest), 'aria-labelledby': rest['aria-labelledby'] ?? (labels || undefined) }
}

export const Input = forwardRef(function Input({ className, ...rest }, ref) {
  return <input ref={ref} className={cx('m-input', className)} {...useFieldProps(rest)} />
})

export const Textarea = forwardRef(function Textarea({ className, ...rest }, ref) {
  return <textarea ref={ref} className={cx('m-textarea', className)} {...useFieldProps(rest)} />
})

/* options: [{ value, label, disabled }] or <option> children. */
export const Select = forwardRef(function Select({ options, className, children, ...rest }, ref) {
  return (
    <select ref={ref} className={cx('m-select', className)} {...useFieldProps(rest)}>
      {options ? options.map((o) => <option key={o.value} value={o.value} disabled={o.disabled}>{o.label}</option>) : children}
    </select>
  )
})

/* One search control: icon, field and × in one rounded box with one ring.
   × clears, gives focus back to the field and keeps its own focus ring. A
   disabled or read-only field has nothing to clear. */
export const SearchField = forwardRef(function SearchField(
  { value, defaultValue = '', onChange, onClear, clearLabel = 'Clear search', placeholder = 'Search', label, className, onKeyDown, ...rest },
  ref,
) {
  const inner = useRef(null)
  const field = useContext(FieldContext)
  const [own, setOwn] = useState(defaultValue)
  const controlled = value !== undefined
  const current = controlled ? value : own
  const clearable = !!current && !rest.disabled && !rest.readOnly
  const set = (next) => { if (!controlled) setOwn(next); onChange?.(next) }
  const setRef = (el) => { inner.current = el; if (typeof ref === 'function') ref(el); else if (ref) ref.current = el }
  return (
    <div className={cx('m-search', className)}>
      <Search className="m-search__icon" aria-hidden="true" />
      <input
        ref={setRef} type="search" className="m-search__input" placeholder={placeholder}
        aria-label={label || (field?.labelId ? undefined : placeholder)} value={current}
        onChange={(e) => set(e.target.value)}
        onKeyDown={(e) => {
          onKeyDown?.(e)
          if (e.key === 'Escape' && clearable && !e.defaultPrevented) { e.preventDefault(); set(''); onClear?.() }
        }}
        {...useFieldProps(rest)}
      />
      {clearable ? (
        <button type="button" className="m-search__clear" aria-label={clearLabel}
          onClick={() => { set(''); onClear?.(); inner.current?.focus() }}>
          <X aria-hidden="true" />
        </button>
      ) : null}
    </div>
  )
})

export const Checkbox = forwardRef(function Checkbox({ label, description, className, disabled, ...rest }, ref) {
  return (
    <label className={cx('m-check', className)}>
      <input ref={ref} type="checkbox" disabled={disabled} {...useFieldProps(rest)} />
      <span>{label}{description ? <span className="m-field__hint" style={{ display: 'block' }}>{description}</span> : null}</span>
    </label>
  )
})

const RadioContext = createContext(null)
export function RadioGroup({ label, name, value, defaultValue, onChange, disabled, children, className, ...rest }) {
  const groupName = useStableId(name, 'radio')
  const legendId = useStableId(undefined, 'legend')
  const props = useGroupProps(rest, label ? legendId : undefined)
  const [own, setOwn] = useState(defaultValue)
  const current = value !== undefined ? value : own
  const set = (next) => { if (value === undefined) setOwn(next); onChange?.(next) }
  return (
    <fieldset role="radiogroup" className={cx('m-radio-group', className)} disabled={disabled} {...props}>
      {label ? <legend id={legendId}>{label}</legend> : null}
      <RadioContext.Provider value={{ name: groupName, current, set, disabled }}>{children}</RadioContext.Provider>
    </fieldset>
  )
}
export function Radio({ value, label, description, disabled, className, ...rest }) {
  const group = useContext(RadioContext)
  const off = disabled || group?.disabled
  return (
    <label className={cx('m-check', className)}>
      <input type="radio" name={group?.name} value={value} disabled={off} {...rest}
        checked={group ? group.current === value : rest.checked}
        onChange={(e) => { rest.onChange?.(e); group?.set(value) }} />
      <span>{label}{description ? <span className="m-field__hint" style={{ display: 'block' }}>{description}</span> : null}</span>
    </label>
  )
}

/* On is the accent track with the knob on the right; the knob's place says
   it again without colour. With `label` it is a whole 44px row. */
export const Switch = forwardRef(function Switch({ checked, defaultChecked = false, onChange, label, description, disabled, className, onClick, 'aria-describedby': describedBy, 'aria-invalid': invalid, ...rest }, ref) {
  const [own, setOwn] = useState(defaultChecked)
  const field = useContext(FieldContext)
  const inField = useFieldProps({ id: label ? undefined : rest.id, 'aria-describedby': describedBy, 'aria-invalid': invalid })
  const labelId = useStableId(undefined, 'switch')
  const on = checked !== undefined ? checked : own
  const toggle = () => { if (disabled) return; const next = !on; if (checked === undefined) setOwn(next); onChange?.(next) }
  if (!label) {
    return (
      <button ref={ref} type="button" role="switch" aria-checked={on} disabled={disabled} className={cx('m-switch', className)}
        {...inField} {...rest} onClick={(e) => { e.stopPropagation(); onClick?.(e); toggle() }} />
    )
  }
  // One handler on the row: a press on the switch itself bubbles up to it. A
  // disabled fieldset turns only the button off, so the row asks the button.
  return (
    <div className={cx('m-switch-row', className)} {...rest}
      onClick={(e) => { onClick?.(e); if (!e.currentTarget.querySelector('.m-switch').matches(':disabled')) toggle() }}>
      <span className="m-switch-row__text" id={labelId}>
        <span style={{ display: 'block' }}>{label}</span>
        {description ? <span className="m-field__hint">{description}</span> : null}
      </span>
      <button ref={ref} type="button" role="switch" aria-checked={on} disabled={disabled} className="m-switch"
        {...inField} aria-labelledby={[field?.labelId, labelId].filter(Boolean).join(' ')} />
    </div>
  )
})

export const Slider = forwardRef(function Slider({ min = 0, max = 100, step = 1, value, defaultValue, onChange, className, ...rest }, ref) {
  return (
    <input ref={ref} type="range" className={cx('m-slider', className)} min={min} max={max} step={step}
      value={value} defaultValue={defaultValue} onChange={(e) => onChange?.(Number(e.target.value))} {...useFieldProps(rest)} />
  )
})

/* The one Tab stop of a group: the chosen item, or the first that can be
   chosen when the value matches none of them. */
function tabStop(items, value) {
  const chosen = items.findIndex((item) => item.value === value && !item.disabled)
  return chosen >= 0 ? chosen : items.findIndex((item) => !item.disabled)
}

/* A strip that scrolls sideways shows its chosen item. Only the strip moves,
   never the page around it. */
function useChosenInView(list, items, index) {
  useIsoLayoutEffect(() => {
    const strip = list.current
    const item = items.current[index]
    if (!strip || !item || strip.scrollWidth <= strip.clientWidth) return
    const outer = strip.getBoundingClientRect()
    const inner = item.getBoundingClientRect()
    if (inner.left < outer.left) strip.scrollLeft += inner.left - outer.left - 12
    else if (inner.right > outer.right) strip.scrollLeft += inner.right - outer.right + 12
  }, [list, items, index])
}

/* Two to five choices of one setting. options: [{ value, label, title, disabled }]. */
export function SegmentedControl({ options, value, onChange, label, block, disabled, className, ...rest }) {
  const refs = useRef([])
  const props = useGroupProps(rest)
  const items = disabled ? options.map((o) => ({ ...o, disabled: true })) : options
  const stop = tabStop(items, value)
  const strip = useRef(null)
  useChosenInView(strip, refs, items.findIndex((o) => o.value === value))
  return (
    <div ref={strip} role="radiogroup" aria-label={label} aria-disabled={disabled ? 'true' : undefined} className={cx('m-seg', className)} data-block={block ? '' : undefined}
      {...props} aria-labelledby={label ? rest['aria-labelledby'] : props['aria-labelledby']}
      onKeyDown={(e) => { rest.onKeyDown?.(e); rovingKeyDown(e, refs.current, { orientation: 'both', onMove: (el) => onChange?.(options[refs.current.indexOf(el)].value) }) }}>
      {items.map((o, i) => {
        const on = o.value === value
        return (
          <button key={o.value} ref={(el) => { refs.current[i] = el }} type="button" role="radio"
            aria-checked={on} tabIndex={i === stop ? 0 : -1} data-value={o.value}
            disabled={o.disabled} title={o.title} className="m-seg__item" onClick={() => onChange?.(o.value)}>{o.label}</button>
        )
      })}
    </div>
  )
}

/* Tabs: one tab stop for the whole list, arrows move and select (the ARIA
   pattern Reflection was missing), Home and End jump to the ends.
   <Tabs value onChange label><Tab value="a">A</Tab>… <TabPanel value="a">…</TabPanel></Tabs>
   The panels stand inside <Tabs>. When the content is elsewhere (tabs in
   AppHeader), give `idPrefix` and the content's element role="tabpanel",
   id `${idPrefix}-panel-${encodeURIComponent(value)}` and aria-labelledby
   `${idPrefix}-tab-${encodeURIComponent(value)}`.
   variant="segmented" draws the same tabs as a segmented bar (grey thumb),
   block stretches it to the full width. */
const TabsContext = createContext(null)
// References between ids split on spaces, so a value like "In progress" is encoded.
const tabId = (base, part, value) => `${base}-${part}-${encodeURIComponent(value)}`
export function Tabs({ value, onChange, label, children, className, idPrefix, variant, block, ...rest }) {
  const seg = variant === 'segmented'
  const base = useStableId(idPrefix, 'tabs')
  const refs = useRef([])
  const tabs = Children.toArray(children).filter((c) => isValidElement(c) && c.type === Tab)
  const stop = tabStop(tabs.map((tab) => tab.props), value)
  const strip = useRef(null)
  useChosenInView(strip, refs, tabs.findIndex((tab) => tab.props.value === value))
  const panels = Children.toArray(children).filter((c) => !(isValidElement(c) && c.type === Tab))
  return (
    <TabsContext.Provider value={{ base, value }}>
      <div className={cx('m-tabs', className)} {...rest}>
        <div ref={strip} role="tablist" aria-label={label} className={cx('m-tabs__list', seg && 'm-seg')}
          data-block={seg && block ? '' : undefined}
          onKeyDown={(e) => rovingKeyDown(e, refs.current, { onMove: (el) => onChange?.(tabs[refs.current.indexOf(el)].props.value) })}>
          {tabs.map((tab, i) => {
            const on = tab.props.value === value
            return (
              <button key={tab.props.value} ref={(el) => { refs.current[i] = el }} type="button" role="tab"
                id={tabId(base, 'tab', tab.props.value)} aria-controls={tabId(base, 'panel', tab.props.value)}
                aria-selected={on} tabIndex={i === stop ? 0 : -1} data-value={tab.props.value} disabled={tab.props.disabled}
                title={tab.props.title} aria-label={tab.props['aria-label']}
                className={seg ? 'm-seg__item' : 'm-tabs__tab'} onClick={() => onChange?.(tab.props.value)}>{tab.props.children}</button>
            )
          })}
        </div>
        {panels}
      </div>
    </TabsContext.Provider>
  )
}
export function Tab() { return null }
export function TabPanel({ value, children, className, ...rest }) {
  const ctx = useContext(TabsContext)
  if (!ctx || ctx.value !== value) return null
  return (
    <div role="tabpanel" id={tabId(ctx.base, 'panel', value)} aria-labelledby={tabId(ctx.base, 'tab', value)}
      tabIndex={0} className={cx('m-tabs__panel', className)} {...rest}>{children}</div>
  )
}
