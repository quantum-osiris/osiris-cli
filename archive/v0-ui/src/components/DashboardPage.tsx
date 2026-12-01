import { AsciiRainBackground } from './AsciiRainBackground'
import { CyberBackground } from './CyberBackground'
import { DashboardCard } from './DashboardCard'
import { DashboardHeader } from './DashboardHeader'
import { TerminalStatusBar } from './TerminalStatusBar'

type DashboardPageProps = {
  onReturnTerminal: () => void
  onOpenProjects: () => void
  onOpenSkills: () => void
  onOpenContact: () => void
  onOpenSynthesisTable: () => void
  onOpenTechnologyWatch: () => void
}

const DASHBOARD_MODULES = [
  {
    icon: '>_',
    title: 'Compétences',
    subtitle: 'Technologies et certifications',
    action: 'skills',
  },
  {
    icon: '◇',
    title: 'Projets',
    subtitle: 'Réalisations techniques',
    action: 'projects',
  },
  {
    icon: '▦',
    title: 'Tableau de synthèse',
    subtitle: 'Compétences BTS SIO',
    featured: true,
    action: 'synthesis',
  },
  {
    icon: '◉',
    title: 'Veille technologique',
    subtitle: 'EDR en PME',
    action: 'watch',
  },
  {
    icon: '@',
    title: 'Contact',
    subtitle: 'Informations de contact',
    action: 'contact',
  },
]

export function DashboardPage({
  onReturnTerminal,
  onOpenProjects,
  onOpenSkills,
  onOpenContact,
  onOpenSynthesisTable,
  onOpenTechnologyWatch,
}: DashboardPageProps) {
  return (
    <main className="portfolio-shell dashboard-shell">
      <CyberBackground />
      <AsciiRainBackground variant="dashboard" />
      <div className="dashboard-layout">
        <DashboardHeader onReturnTerminal={onReturnTerminal} />

        <section className="dashboard-grid" aria-label="Modules du dashboard">
          {DASHBOARD_MODULES.map((module, index) => (
            <DashboardCard
              key={module.title}
              icon={module.icon}
              title={module.title}
              subtitle={module.subtitle}
              index={index}
              featured={module.featured}
              onActivate={
                module.action === 'skills'
                  ? onOpenSkills
                  : module.action === 'projects'
                    ? onOpenProjects
                  : module.action === 'contact'
                    ? onOpenContact
                  : module.action === 'watch'
                    ? onOpenTechnologyWatch
                  : module.action === 'synthesis'
                    ? onOpenSynthesisTable
                    : undefined
              }
            />
          ))}
        </section>

        <TerminalStatusBar />
      </div>
    </main>
  )
}
