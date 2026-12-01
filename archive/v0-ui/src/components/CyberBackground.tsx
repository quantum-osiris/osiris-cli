import type { CSSProperties } from 'react'

type CyberStyle = CSSProperties & {
  '--x'?: string
  '--y'?: string
  '--size'?: string
  '--duration'?: string
  '--delay'?: string
}

const MATRIX_COLUMNS = [
  '011010010101001',
  '101100101001011',
  '010011001101010',
  '110010100101101',
  '001101010011010',
  '101011001010110',
  '010100111010010',
  '111001010010101',
  '001010110011010',
  '100101011001101',
  '011001010110010',
  '101010011010101',
]

const PARTICLES = [
  { x: 8, y: 18, size: 2, duration: 18, delay: -2 },
  { x: 16, y: 72, size: 1, duration: 22, delay: -9 },
  { x: 24, y: 42, size: 2, duration: 20, delay: -5 },
  { x: 39, y: 12, size: 1, duration: 26, delay: -12 },
  { x: 47, y: 68, size: 2, duration: 24, delay: -7 },
  { x: 58, y: 28, size: 1, duration: 21, delay: -4 },
  { x: 69, y: 78, size: 2, duration: 25, delay: -15 },
  { x: 81, y: 33, size: 1, duration: 19, delay: -6 },
  { x: 92, y: 60, size: 2, duration: 23, delay: -11 },
]

export function CyberBackground() {
  return (
    <div className="cyber-background" aria-hidden="true">
      <div className="cyber-background__grid" />
      <div className="cyber-background__scanlines" />
      <div className="cyber-background__noise" />
      <div className="cyber-background__matrix">
        {MATRIX_COLUMNS.map((column, index) => (
          <span
            key={`${column}-${index}`}
            style={
              {
                '--x': `${6 + index * 8}%`,
                '--duration': `${18 + (index % 5) * 4}s`,
                '--delay': `${-index * 1.7}s`,
              } as CyberStyle
            }
          >
            {column}
          </span>
        ))}
      </div>
      <div className="cyber-background__particles">
        {PARTICLES.map((particle) => (
          <span
            key={`${particle.x}-${particle.y}`}
            style={
              {
                '--x': `${particle.x}%`,
                '--y': `${particle.y}%`,
                '--size': `${particle.size}px`,
                '--duration': `${particle.duration}s`,
                '--delay': `${particle.delay}s`,
              } as CyberStyle
            }
          />
        ))}
      </div>
    </div>
  )
}
