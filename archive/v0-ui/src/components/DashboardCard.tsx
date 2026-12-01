import type { CSSProperties } from 'react'

type DashboardCardProps = {
  icon: string
  title: string
  subtitle: string
  index: number
  featured?: boolean
  onActivate?: () => void
}

type CardStyle = CSSProperties & {
  '--card-delay': string
  '--card-accent-x': string
}

export function DashboardCard({
  icon,
  title,
  subtitle,
  index,
  featured = false,
  onActivate,
}: DashboardCardProps) {
  const accentX = featured ? '18%' : `${18 + (index % 3) * 26}%`

  return (
    <button
      className={`dashboard-card ${featured ? 'dashboard-card--featured' : ''}`}
      style={{ '--card-delay': `${140 + index * 95}ms`, '--card-accent-x': accentX } as CardStyle}
      type="button"
      onClick={onActivate}
      aria-label={`${title} - ${subtitle}`}
    >
      <span className="dashboard-card__shine" aria-hidden="true" />
      <span className="dashboard-card__edge" aria-hidden="true" />
      <span className="dashboard-card__icon" aria-hidden="true">
        {icon}
      </span>
      <span className="dashboard-card__content">
        <span className="dashboard-card__title">{title}</span>
        <span className="dashboard-card__subtitle">{subtitle}</span>
      </span>
      <span className="dashboard-card__index" aria-hidden="true">
        mod_{String(index + 1).padStart(2, '0')}
      </span>
    </button>
  )
}
