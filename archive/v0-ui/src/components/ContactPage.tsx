import type { CSSProperties } from 'react'
import { AsciiRainBackground } from './AsciiRainBackground'
import { ContactFireBackdrop } from './ContactFireBackdrop'
import { CyberBackground } from './CyberBackground'

type ContactPageProps = {
  onReturnDashboard: () => void
}

type ContactMethod = {
  label: string
  value: string
  href: string
  command: string
  icon: string
}

type ContactStyle = CSSProperties & {
  '--contact-delay': string
}

const CONTACT_METHODS: ContactMethod[] = [
  {
    label: 'Email',
    value: 'elias.lotfi7@gmail.com',
    href: 'mailto:elias.lotfi7@gmail.com',
    command: 'mail --send',
    icon: '@',
  },
  {
    label: 'GitHub',
    value: 'github.com/eliaslotfi',
    href: 'https://github.com/eliaslotfi/',
    command: 'git remote --profile',
    icon: 'git',
  },
]

const CONTACT_TERMINAL_LINES = [
  'lotfi@portfolio:~$ contact --list',
  '[✓] Email disponible : elias.lotfi7@gmail.com',
  '[✓] GitHub disponible : github.com/eliaslotfi',
  '[✓] Statut : prêt à échanger',
]

export function ContactPage({ onReturnDashboard }: ContactPageProps) {
  return (
    <main className="portfolio-shell contact-shell">
      <CyberBackground />
      <AsciiRainBackground variant="internal" />
      <ContactFireBackdrop />
      <div className="contact-layout">
        <header className="contact-hero">
          <button className="dashboard-back" type="button" onClick={onReturnDashboard}>
            Retour au dashboard
          </button>

          <div className="contact-hero__panel">
            <div className="contact-hero__copy">
              <p className="contact-kicker">Canaux disponibles</p>
              <h1>Contact</h1>
              <p>
                Pour un échange professionnel, une opportunité d’alternance ou une prise de
                contact autour de mon portfolio BTS SIO SISR.
              </p>
            </div>

            <pre className="contact-ascii" aria-hidden="true">{`[ CONTACT NODE ]
 mail ........ online
 github ...... synced
 status ...... reachable`}</pre>
          </div>
        </header>

        <section className="contact-methods" aria-label="Informations de contact">
          {CONTACT_METHODS.map((method, index) => (
            <article
              className="contact-method-card"
              key={method.href}
              style={{ '--contact-delay': `${150 + index * 90}ms` } as ContactStyle}
            >
              <span className="contact-method-card__scanner" aria-hidden="true" />
              <div className="contact-method-card__header">
                <span className="contact-method-card__icon" aria-hidden="true">
                  {method.icon}
                </span>
                <div>
                  <p>{method.command}</p>
                  <h2>{method.label}</h2>
                </div>
              </div>
              <a href={method.href} target={method.href.startsWith('http') ? '_blank' : undefined} rel="noreferrer">
                {method.value}
              </a>
            </article>
          ))}
        </section>

        <section className="contact-terminal" aria-label="Statut contact">
          <span className="contact-terminal__indicator" aria-hidden="true" />
          <div>
            {CONTACT_TERMINAL_LINES.map((line, index) => (
              <p
                key={line}
                style={{ '--contact-delay': `${index * 90}ms` } as ContactStyle}
                className={index === 0 ? 'contact-terminal__command' : undefined}
              >
                {line}
              </p>
            ))}
          </div>
        </section>
      </div>
    </main>
  )
}
