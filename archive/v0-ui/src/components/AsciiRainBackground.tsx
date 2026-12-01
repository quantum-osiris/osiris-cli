import { useEffect, useRef } from 'react'
import { usePrefersReducedMotion } from '../hooks/usePrefersReducedMotion'

type RainVariant = 'dashboard' | 'internal' | 'compact'

type RainConfig = {
  columnWidth: number
  rowHeight: number
  density: number
  minSpeed: number
  maxSpeed: number
  minTrail: number
  maxTrail: number
  fps: number
  diagonal: number
  headAlpha: number
}

type RainStream = {
  x: number
  y: number
  speed: number
  trail: number
  seed: number
  alpha: number
}

type AsciiRainBackgroundProps = {
  variant?: RainVariant
}

const CHARACTERS = '01[]{}<>+-=/_\\|'

const RAIN_CONFIG: Record<RainVariant, RainConfig> = {
  dashboard: {
    columnWidth: 34,
    rowHeight: 22,
    density: 0.34,
    minSpeed: 10,
    maxSpeed: 24,
    minTrail: 5,
    maxTrail: 11,
    fps: 18,
    diagonal: 0.23,
    headAlpha: 0.58,
  },
  internal: {
    columnWidth: 40,
    rowHeight: 24,
    density: 0.24,
    minSpeed: 8,
    maxSpeed: 18,
    minTrail: 4,
    maxTrail: 9,
    fps: 16,
    diagonal: 0.16,
    headAlpha: 0.42,
  },
  compact: {
    columnWidth: 46,
    rowHeight: 26,
    density: 0.18,
    minSpeed: 7,
    maxSpeed: 14,
    minTrail: 3,
    maxTrail: 7,
    fps: 14,
    diagonal: 0.1,
    headAlpha: 0.34,
  },
}

const randomBetween = (min: number, max: number) => min + Math.random() * (max - min)

const createStreams = (width: number, height: number, config: RainConfig) => {
  const columnCount = Math.max(1, Math.floor(width / config.columnWidth))
  const streamCount = Math.max(8, Math.floor(columnCount * config.density))
  const usedColumns = new Set<number>()
  const streams: RainStream[] = []

  while (streams.length < streamCount && usedColumns.size < columnCount) {
    const column = Math.floor(Math.random() * columnCount)

    if (usedColumns.has(column)) {
      continue
    }

    usedColumns.add(column)
    streams.push({
      x: column * config.columnWidth + randomBetween(-5, 5),
      y: randomBetween(-height, height),
      speed: randomBetween(config.minSpeed, config.maxSpeed),
      trail: Math.floor(randomBetween(config.minTrail, config.maxTrail)),
      seed: Math.floor(randomBetween(0, CHARACTERS.length)),
      alpha: randomBetween(config.headAlpha * 0.62, config.headAlpha),
    })
  }

  return streams
}

export function AsciiRainBackground({ variant = 'internal' }: AsciiRainBackgroundProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const reducedMotion = usePrefersReducedMotion()

  useEffect(() => {
    if (reducedMotion) {
      return undefined
    }

    const canvas = canvasRef.current

    if (!canvas) {
      return undefined
    }

    const context = canvas.getContext('2d', { alpha: true })

    if (!context) {
      return undefined
    }

    const config = RAIN_CONFIG[variant]
    let animationFrame = 0
    let lastFrame = 0
    let streams: RainStream[] = []
    let width = 0
    let height = 0
    let pixelRatio = 1

    const resize = () => {
      const bounds = canvas.getBoundingClientRect()
      pixelRatio = Math.min(window.devicePixelRatio || 1, 1.75)
      width = Math.max(1, bounds.width)
      height = Math.max(1, bounds.height)
      canvas.width = Math.floor(width * pixelRatio)
      canvas.height = Math.floor(height * pixelRatio)
      context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0)
      context.font = '600 13px "SF Mono", "Cascadia Code", Consolas, monospace'
      context.textBaseline = 'top'
      streams = createStreams(width, height, config)
    }

    const draw = (timestamp: number) => {
      animationFrame = window.requestAnimationFrame(draw)

      if (timestamp - lastFrame < 1000 / config.fps) {
        return
      }

      const delta = lastFrame === 0 ? 1000 / config.fps : timestamp - lastFrame
      lastFrame = timestamp

      context.clearRect(0, 0, width, height)

      streams.forEach((stream) => {
        stream.y += stream.speed * (delta / 1000)

        if (stream.y - stream.trail * config.rowHeight > height + config.rowHeight) {
          stream.y = randomBetween(-height * 0.48, -config.rowHeight)
          stream.speed = randomBetween(config.minSpeed, config.maxSpeed)
          stream.trail = Math.floor(randomBetween(config.minTrail, config.maxTrail))
          stream.seed = Math.floor(randomBetween(0, CHARACTERS.length))
        }

        for (let index = 0; index < stream.trail; index += 1) {
          const y = stream.y - index * config.rowHeight

          if (y < -config.rowHeight || y > height + config.rowHeight) {
            continue
          }

          const falloff = 1 - index / stream.trail
          const alpha = stream.alpha * falloff * falloff
          const charIndex =
            Math.abs(Math.floor(stream.seed + index + timestamp * 0.0012)) % CHARACTERS.length
          const x = stream.x + index * config.diagonal * config.rowHeight
          const green = index === 0 ? 255 : 210
          const blue = index === 0 ? 188 : 145

          context.fillStyle = `rgba(96, ${green}, ${blue}, ${alpha})`
          context.fillText(CHARACTERS[charIndex], x, y)
        }
      })
    }

    resize()

    const resizeObserver = new ResizeObserver(resize)
    resizeObserver.observe(canvas)
    animationFrame = window.requestAnimationFrame(draw)

    return () => {
      window.cancelAnimationFrame(animationFrame)
      resizeObserver.disconnect()
    }
  }, [reducedMotion, variant])

  if (reducedMotion) {
    return null
  }

  return <canvas className={`ascii-rain ascii-rain--${variant}`} ref={canvasRef} aria-hidden="true" />
}
