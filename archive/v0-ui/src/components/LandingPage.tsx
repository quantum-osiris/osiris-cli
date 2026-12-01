import { useCallback, useState } from 'react'
import { usePrefersReducedMotion } from '../hooks/usePrefersReducedMotion'
import { CyberBackground } from './CyberBackground'
import { RotatingArchAscii } from './RotatingArchAscii'
import { TerminalWindow } from './TerminalWindow'
import { TypewriterLines, type TerminalLine } from './TypewriterLines'

const BOOT_LINES: TerminalLine[] = [
  { text: 'root@elias-terminal:~# ./start_portfolio.sh', tone: 'command' },
  { text: '[✓] Authentification réussie', tone: 'success' },
  { text: "[✓] Chargement de l'environnement BTS SIO SISR 2e année", tone: 'success' },
  { text: '[✓] Ouverture du portfolio de Lotfi Elias...', tone: 'success' },
  { text: 'Système prêt. Accès autorisé.', tone: 'system', cursor: true },
]

const WHOAMI_TEXT =
  "Je m'appelle Lotfi Elias, étudiant en BTS SIO option SISR (Solutions d'Infrastructure, Systèmes et Réseaux) 2e année, en alternance à l'IPSSI. Titulaire d'un baccalauréat général avec les spécialités NSI et Mathématiques, je suis passionné par les infrastructures réseau et la cybersécurité. Je suis actuellement alternant chez Bravestar, entreprise d'import-export, au poste de Technicien IT Administrateur réseaux. J'y ai également effectué un stage auparavant."

type LandingPageProps = {
  onOpenDashboard: () => void
}

export function LandingPage({ onOpenDashboard }: LandingPageProps) {
  const reducedMotion = usePrefersReducedMotion()
  const [terminalComplete, setTerminalComplete] = useState(false)
  const isTerminalReady = terminalComplete || reducedMotion

  const revealTerminalActions = useCallback(() => {
    setTerminalComplete(true)
  }, [])

  return (
    <main className="portfolio-shell">
      <CyberBackground />
      <h1 className="sr-only">Portfolio de Lotfi Elias</h1>

      <div className="landing-layout">
        <section className="hero-grid" aria-label="Terminal portfolio">
          <div className="hero-grid__terminal">
            <TerminalWindow title="elias-terminal" className="terminal-window--primary">
              <TypewriterLines
                lines={BOOT_LINES}
                reducedMotion={reducedMotion}
                onComplete={revealTerminalActions}
              />
              <div className={`terminal-actions ${isTerminalReady ? 'is-visible' : ''}`}>
                <button className="dashboard-cta" type="button" onClick={onOpenDashboard}>
                  Accéder au Dashboard
                </button>
              </div>
            </TerminalWindow>
          </div>

          <RotatingArchAscii />
        </section>

        <section
          id="whoami"
          className={`whoami-section ${isTerminalReady ? 'is-visible' : ''}`}
          aria-hidden={!isTerminalReady}
        >
          <TerminalWindow title="whoami" className="terminal-window--secondary">
            <p className="whoami-section__command">&gt; whoami</p>
            <p className="whoami-section__text">{WHOAMI_TEXT}</p>
          </TerminalWindow>
        </section>
      </div>
    </main>
  )
}
