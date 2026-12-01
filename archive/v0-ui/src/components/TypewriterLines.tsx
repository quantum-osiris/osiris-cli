import { useEffect, useRef, useState } from 'react'

export type TerminalLine = {
  text: string
  tone?: 'command' | 'success' | 'system'
  cursor?: boolean
}

type TypewriterLinesProps = {
  lines: TerminalLine[]
  reducedMotion: boolean
  onComplete: () => void
}

const TYPE_SPEED_MS = 24
const LINE_PAUSE_MS = 260

export function TypewriterLines({ lines, reducedMotion, onComplete }: TypewriterLinesProps) {
  const [completedLines, setCompletedLines] = useState(0)
  const [visibleCharacters, setVisibleCharacters] = useState(0)
  const hasCalledComplete = useRef(false)
  const effectiveCompletedLines = reducedMotion ? lines.length : completedLines
  const effectiveIsComplete = reducedMotion || completedLines >= lines.length

  useEffect(() => {
    if (reducedMotion) {
      return
    }

    if (completedLines >= lines.length) {
      return
    }

    const currentLine = lines[completedLines]
    const lineComplete = visibleCharacters >= currentLine.text.length
    const timeout = window.setTimeout(
      () => {
        if (lineComplete) {
          setCompletedLines((value) => value + 1)
          setVisibleCharacters(0)
          return
        }

        setVisibleCharacters((value) => value + 1)
      },
      lineComplete ? LINE_PAUSE_MS : TYPE_SPEED_MS,
    )

    return () => window.clearTimeout(timeout)
  }, [completedLines, lines, reducedMotion, visibleCharacters])

  useEffect(() => {
    if (!effectiveIsComplete || hasCalledComplete.current) {
      return
    }

    hasCalledComplete.current = true
    onComplete()
  }, [effectiveIsComplete, onComplete])

  return (
    <div className="typewriter-lines" aria-live="polite">
      {lines.map((line, index) => {
        const isCompleted = index < effectiveCompletedLines
        const isActive = !reducedMotion && index === completedLines

        if (!isCompleted && !isActive) {
          return null
        }

        const content = isActive ? line.text.slice(0, visibleCharacters) : line.text
        const shouldShowCursor = line.cursor && (isActive || isCompleted)

        return (
          <p key={line.text} className={`terminal-line terminal-line--${line.tone ?? 'system'}`}>
            <span>{content}</span>
            {shouldShowCursor && <span className="terminal-cursor" aria-hidden="true">_</span>}
          </p>
        )
      })}
    </div>
  )
}
