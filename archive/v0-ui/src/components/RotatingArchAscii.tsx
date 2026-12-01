import { useCallback, useEffect, useRef } from 'react'
import { usePrefersReducedMotion } from '../hooks/usePrefersReducedMotion'
import AsciiMotionAnimation from './ascii-motion-animation'

type PlaybackApi = {
  play: () => void
  pause: () => void
  togglePlay: () => void
  restart: () => void
}

export function RotatingArchAscii() {
  const reducedMotion = usePrefersReducedMotion()
  const playbackRef = useRef<PlaybackApi | null>(null)

  const handleReady = useCallback(
    (api: PlaybackApi) => {
      playbackRef.current = api

      if (!reducedMotion) {
        api.play()
      }
    },
    [reducedMotion],
  )

  useEffect(() => {
    const playback = playbackRef.current

    if (!playback) {
      return
    }

    if (reducedMotion) {
      playback.pause()
      return
    }

    playback.play()
  }, [reducedMotion])

  return (
    <aside className="arch-stage" aria-label="Logo ASCII Arch Linux">
      <div className="arch-stage__ring" aria-hidden="true" />
      <div className="arch-motion" aria-hidden="true">
        <AsciiMotionAnimation showControls={false} autoPlay={false} onReady={handleReady} />
      </div>
    </aside>
  )
}
