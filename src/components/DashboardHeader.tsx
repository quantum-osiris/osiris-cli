type DashboardHeaderProps = {
  onReturnTerminal: () => void
}

export function DashboardHeader({ onReturnTerminal }: DashboardHeaderProps) {
  return (
    <header className="dashboard-header">
      <button className="dashboard-back" type="button" onClick={onReturnTerminal}>
        Retour au terminal
      </button>
      <div className="dashboard-header__title-group">
        <h1 className="dashboard-title">
          <span className="dashboard-title__text">Dashboard - Lotfi Elias</span>
          <span className="dashboard-title__scan" aria-hidden="true" />
        </h1>
        <p>BTS SIO SISR 2e année - Alternant chez Bravestar</p>
      </div>
    </header>
  )
}
