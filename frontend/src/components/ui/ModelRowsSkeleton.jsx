import './ModelOption.css'
import './ModelRowsSkeleton.css'

/**
 * Model rows whose content has not arrived. Built from ModelOption's own
 * classes, so the real rows replace these without moving anything.
 */
export default function ModelRowsSkeleton({ rows = 6 }) {
  return (
    <>
      <span className="model-rows-skeleton__status" role="status">Loading models…</span>
      <div className="model-rows-skeleton" aria-hidden="true">
        {Array.from({ length: rows }, (_, index) => (
          <div className="model-option" key={index}>
            <span className="model-option__button model-option__button--whole">
              <span className="model-option__icon" />
              <span className="model-option__main">
                <span className="model-option__title"><span className="model-rows-skeleton__bar">&nbsp;</span></span>
                <span className="model-option__sub"><span className="model-rows-skeleton__bar model-rows-skeleton__bar--short">&nbsp;</span></span>
              </span>
            </span>
          </div>
        ))}
      </div>
    </>
  )
}
