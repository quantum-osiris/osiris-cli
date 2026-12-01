import { useCallback, useRef } from 'react'
import Fishanimation from './fishanimation'
import { usePrefersReducedMotion } from '../hooks/usePrefersReducedMotion'

type PlaybackApi = {
  play: () => void
  pause: () => void
  togglePlay: () => void
  restart: () => void
}

export function SynthesisFishBackdrop() {
  const reducedMotion = usePrefersReducedMotion()
  const playbackRef = useRef<PlaybackApi | null>(null)

  const handleReady = useCallback(
    (api: PlaybackApi) => {
      playbackRef.current = api

      if (!reducedMotion) {
        api.restart()
        api.play()
      }
    },
    [reducedMotion],
  )

  if (reducedMotion) {
    return null
  }

  return (
    <div className="synthesis-fish-backdrop" aria-hidden="true">
      <Fishanimation showControls={false} autoPlay={false} onReady={handleReady} />
    </div>
  )
}
