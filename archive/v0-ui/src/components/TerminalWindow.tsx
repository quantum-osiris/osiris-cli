import type { ReactNode } from 'react'

type TerminalWindowProps = {
  title: string
  children: ReactNode
  className?: string
}

export function TerminalWindow({ title, children, className = '' }: TerminalWindowProps) {
  return (
    <section className={`terminal-window ${className}`} aria-label={title}>
      <div className="terminal-window__bar">
        <div className="terminal-window__controls" aria-hidden="true">
          <span className="terminal-window__dot terminal-window__dot--red" />
          <span className="terminal-window__dot terminal-window__dot--amber" />
          <span className="terminal-window__dot terminal-window__dot--green" />
        </div>
        <p className="terminal-window__title">{title}</p>
      </div>
      <div className="terminal-window__body">{children}</div>
    </section>
  )
}
