import { lazy, Suspense, useCallback, useRef } from 'react'
import { usePrefersReducedMotion } from '../hooks/usePrefersReducedMotion'

const Fireanimation = lazy(() => import('./fireanimation'))

type PlaybackApi = {
  play: () => void
  pause: () => void
  togglePlay: () => void
  restart: () => void
}

export function ContactFireBackdrop() {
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
    <div className="contact-fire-backdrop" aria-hidden="true">
      <Suspense fallback={null}>
        <Fireanimation
          showControls={false}
          autoPlay={false}
          playbackRate={0.58}
          onReady={handleReady}
        />
      </Suspense>
    </div>
  )
}
