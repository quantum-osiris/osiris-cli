import type { CSSProperties } from 'react'

const STATUS_LINES = [
  'system@portfolio:~$ uptime',
  'Portfolio actif - Status: En ligne',
  'Portfolio BTS SIO SISR - Lotfi Elias',
]

const STATUS_STREAM = [
  'routes hash synchronisees',
  'modules dashboard disponibles',
  'console motion online',
  'lecture stable',
  'matrix layer low opacity',
]

type StatusLineStyle = CSSProperties & {
  '--status-delay': string
}

export function TerminalStatusBar() {
  return (
    <section className="terminal-status" aria-label="Statut du portfolio">
      <span className="terminal-status__chrome" aria-hidden="true" />
      <span className="terminal-status__indicator" aria-hidden="true" />
      <div className="terminal-status__lines">
        <span className="terminal-status__label">runtime</span>
        {STATUS_LINES.map((line, index) => (
          <p key={line} style={{ '--status-delay': `${520 + index * 160}ms` } as StatusLineStyle}>
            {line}
            {index === STATUS_LINES.length - 1 && (
              <span className="terminal-cursor" aria-hidden="true">
                _
              </span>
            )}
          </p>
        ))}
        <p
          className="terminal-status__typing"
          style={{ '--status-delay': '1060ms' } as StatusLineStyle}
        >
          <span className="terminal-status__typing-text">
            dashboard.kernel: motion system armed / panels synced / console live
          </span>
          <span className="terminal-cursor" aria-hidden="true">
            _
          </span>
        </p>
      </div>
      <div className="terminal-status__stream" aria-hidden="true">
        <div className="terminal-status__stream-track">
          {[...STATUS_STREAM, ...STATUS_STREAM].map((item, index) => (
            <span key={`${item}-${index}`}>{item}</span>
          ))}
        </div>
      </div>
    </section>
  )
}
