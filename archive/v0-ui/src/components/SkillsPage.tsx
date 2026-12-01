import type { CSSProperties } from 'react'
import { AsciiRainBackground } from './AsciiRainBackground'
import { CyberBackground } from './CyberBackground'

type SkillsPageProps = {
  onReturnDashboard: () => void
}

type SkillCard = {
  icon: string
  title: string
  level: string
  description: string
  bullets: string[]
}

type SkillStyle = CSSProperties & {
  '--skill-delay': string
}

const SKILLS: SkillCard[] = [
  {
    icon: '🔧',
    title: 'Cisco / Réseaux',
    level: 'Niveau intermédiaire - Pratique en laboratoire',
    description:
      'Configuration et administration d’équipements réseau Cisco en environnement simulé avec Packet Tracer.',
    bullets: [
      'Configuration de VLAN, routage inter-VLAN, adressage IPv4, DHCP, NAT et protocoles de routage de base',
      'Analyse de topologies réseau et résolution d’incidents de connectivité',
      'Mise en place de scénarios réseau cohérents avec les besoins d’une infrastructure d’entreprise',
    ],
  },
  {
    icon: '🐧',
    title: 'Linux Debian / Ubuntu',
    level: 'Niveau opérationnel',
    description:
      'Administration de systèmes Linux pour des usages serveur, réseau et cybersécurité.',
    bullets: [
      'Gestion des utilisateurs, groupes, permissions et services système',
      'Configuration réseau, installation de paquets, gestion SSH et supervision de base',
      'Utilisation régulière de la ligne de commande et création de scripts simples',
      'Déploiement de services en environnement virtualisé',
    ],
  },
  {
    icon: '🪟',
    title: 'Microsoft Windows Server',
    level: 'Niveau intermédiaire - Administration système',
    description:
      'Installation, configuration et administration de Windows Server 2022 dans un contexte BTS SIO SISR.',
    bullets: [
      'Mise en place d’un contrôleur de domaine Active Directory',
      'Configuration des rôles DHCP, DNS et AD DS',
      'Gestion des utilisateurs, groupes, OU et droits d’accès',
      'Création et application de stratégies de groupe GPO',
      'Sécurisation de base d’un environnement Windows Server',
    ],
  },
  {
    icon: '💻',
    title: 'PowerShell',
    level: 'Niveau intermédiaire - Automatisation administrative',
    description:
      'Utilisation de PowerShell pour automatiser des tâches d’administration Windows.',
    bullets: [
      'Création, modification et gestion d’utilisateurs Active Directory',
      'Scripts simples pour la collecte d’informations système',
      'Automatisation de tâches répétitives d’administration',
      'Manipulation des services, processus, journaux d’événements et fichiers',
    ],
  },
  {
    icon: '📦',
    title: 'VirtualBox',
    level: 'Bonne maîtrise - Environnements de test',
    description:
      'Création et gestion de machines virtuelles pour les travaux pratiques systèmes et réseaux.',
    bullets: [
      'Déploiement de machines Windows Server, Windows Client et Linux',
      'Configuration de réseaux NAT, pont, interne et hôte uniquement',
      'Mise en place de laboratoires complets pour tester des infrastructures',
      'Utilisation de snapshots pour sécuriser les manipulations techniques',
    ],
  },
  {
    icon: '☁️',
    title: 'VMware Workstation / ESXi',
    level: 'Niveau intermédiaire - Virtualisation professionnelle',
    description:
      'Découverte et utilisation de solutions de virtualisation proches d’un environnement professionnel.',
    bullets: [
      'Création et gestion de machines virtuelles sous VMware Workstation',
      'Initiation à VMware ESXi et aux principes d’hyperviseur',
      'Organisation de ressources CPU, RAM, stockage et réseau',
      'Mise en place de scénarios d’infrastructure virtualisée',
    ],
  },
  {
    icon: '🛡️',
    title: 'Cybersécurité',
    level: 'Bases solides - Sensibilisation et bonnes pratiques',
    description:
      'Compréhension des fondamentaux de la sécurité informatique appliquée aux systèmes et réseaux.',
    bullets: [
      'Identification des principales menaces : phishing, malware, ransomware, attaques réseau',
      'Application des bonnes pratiques de sécurisation des comptes, postes et serveurs',
      'Notions de pare-feu, segmentation réseau, sauvegarde et durcissement système',
      'Intérêt particulier pour les solutions EDR et la protection des PME',
    ],
  },
  {
    icon: '🧰',
    title: 'Support IT / Administration réseau',
    level: 'Expérience en alternance',
    description:
      'Mise en pratique des compétences techniques en entreprise chez Bravestar, au poste de Technicien IT Administrateur réseaux.',
    bullets: [
      'Assistance utilisateurs et résolution d’incidents techniques',
      'Gestion de postes de travail, comptes utilisateurs et accès réseau',
      'Participation au maintien en condition opérationnelle de l’infrastructure',
      'Application des procédures internes et amélioration continue du support informatique',
    ],
  },
]

const PROGRESSION_ITEMS = [
  {
    title: 'Expérience professionnelle :',
    text: 'Mon alternance chez Bravestar me permet d’appliquer mes compétences dans un contexte réel : support IT, administration réseau, gestion des postes, résolution d’incidents et participation à l’évolution de l’infrastructure informatique.',
  },
  {
    title: 'Objectif professionnel :',
    text: 'Évoluer vers un poste d’administrateur systèmes et réseaux, avec une spécialisation progressive en cybersécurité et en protection des infrastructures d’entreprise.',
  },
]

const TERMINAL_LINES = [
  'lotfi@portfolio:~$ skills --status --level',
  '[✓] 8 compétences techniques principales en consolidation',
  '[✓] 1 certification obtenue',
  '[✓] Niveau : Alternant BTS SIO SISR - 2e année',
  '[✓] Expérience : Administration systèmes, réseaux et support IT',
  '[i] Progression : Formation théorique, pratique encadrée et expérience professionnelle',
  'Portfolio BTS SIO SISR - Lotfi Elias',
]

const SKILL_TICKER_ITEMS = [
  'Cisco / Réseaux',
  'Linux Debian / Ubuntu',
  'Windows Server 2022',
  'PowerShell',
  'VirtualBox',
  'VMware ESXi',
  'Cybersécurité',
  'Support IT',
  'Active Directory',
  'DHCP / DNS',
  'Automatisation',
  'Supervision',
]

function SkillPanel({ skill, index }: { skill: SkillCard; index: number }) {
  return (
    <article
      className="skill-card"
      style={{ '--skill-delay': `${180 + index * 70}ms` } as SkillStyle}
    >
      <span className="skill-card__beam" aria-hidden="true" />
      <span className="skill-card__node" aria-hidden="true">
        node_{String(index + 1).padStart(2, '0')}
      </span>
      <div className="skill-card__header">
        <span className="skill-card__icon" aria-hidden="true">
          {skill.icon}
        </span>
        <div>
          <h2>{skill.title}</h2>
          <p className="skill-card__level">{skill.level}</p>
        </div>
      </div>
      <p className="skill-card__description">{skill.description}</p>
      <ul className="skill-card__list">
        {skill.bullets.map((bullet) => (
          <li key={bullet}>
            <span aria-hidden="true">➤</span>
            {bullet}
          </li>
        ))}
      </ul>
      <div className="skill-card__signal" aria-hidden="true">
        <span />
        <span />
        <span />
        <span />
      </div>
    </article>
  )
}

export function SkillsPage({ onReturnDashboard }: SkillsPageProps) {
  return (
    <main className="portfolio-shell skills-shell">
      <CyberBackground />
      <AsciiRainBackground variant="internal" />
      <div className="skills-layout">
        <header className="skills-hero">
          <button className="dashboard-back" type="button" onClick={onReturnDashboard}>
            Retour au dashboard
          </button>
          <div className="skills-hero__grid">
            <div className="skills-hero__content">
              <p className="skills-kicker">Présentation</p>
              <h1>Compétences Techniques</h1>
              <p className="skills-hero__subtitle">
                Compétences techniques - BTS SIO SISR 2e année
              </p>
              <p className="skills-hero__intro">
                Étudiant en BTS SIO option SISR en 2e année, je développe des compétences
                solides dans l’administration systèmes et réseaux, la virtualisation, la
                cybersécurité et l’automatisation. Mon parcours en alternance chez Bravestar me
                permet de mettre en pratique ces connaissances dans un environnement professionnel
                réel, en complément des projets réalisés en formation.
              </p>
            </div>
            <pre className="skills-ascii" aria-hidden="true">{`   [ SKILLS MAP ]
    ┌──────────────┐
    │ SISR CORE 02 │
    └──────┬───────┘
  NET ─── SYS ─── SEC
   │       │       │
  CISCO  LINUX   EDR
   │       │       │
   AD   SCRIPT   MCO`}</pre>
          </div>
        </header>

        <section className="skills-marquee" aria-label="Flux des compétences techniques">
          <div className="skills-marquee__track" aria-hidden="true">
            {[...SKILL_TICKER_ITEMS, ...SKILL_TICKER_ITEMS].map((item, index) => (
              <span key={`${item}-${index}`}>{item}</span>
            ))}
          </div>
        </section>

        <section className="skills-grid" aria-label="Compétences techniques">
          {SKILLS.map((skill, index) => (
            <SkillPanel key={skill.title} skill={skill} index={index} />
          ))}
        </section>

        <section className="skills-certification" aria-labelledby="certification-title">
          <div className="skills-section-title">
            <span aria-hidden="true">[cert]</span>
            <h2 id="certification-title">Certification</h2>
          </div>
          <article className="cert-card">
            <span className="cert-card__icon" aria-hidden="true">
              📜
            </span>
            <div className="cert-card__body">
              <h3>Cisco Introduction to Cybersecurity</h3>
              <p>Organisme : Cisco Networking Academy</p>
              <p>Janvier 2025</p>
              <p>
                Cette certification valide les bases essentielles de la cybersécurité : types de
                menaces, sécurité des réseaux, protection des données, bonnes pratiques
                utilisateurs et enjeux de sécurité pour les organisations.
              </p>
              <ul>
                <li>✓ Certification obtenue dans le cadre de ma montée en compétences en cybersécurité</li>
                <li>✓ Connaissances utiles pour comprendre les risques informatiques en environnement professionnel</li>
                <li>✓ Première étape vers des certifications plus avancées comme le CCNA ou des certifications orientées sécurité</li>
              </ul>
            </div>
          </article>
        </section>

        <section className="skills-progression" aria-labelledby="progression-title">
          <div className="skills-section-title">
            <span aria-hidden="true">[roadmap]</span>
            <h2 id="progression-title">Progression et objectifs</h2>
          </div>
          <div className="progression-grid">
            {PROGRESSION_ITEMS.map((item, index) => (
              <article
                className="progression-card"
                key={item.title}
                style={{ '--skill-delay': `${220 + index * 90}ms` } as SkillStyle}
              >
                <h3>{item.title}</h3>
                <p>{item.text}</p>
              </article>
            ))}
          </div>
        </section>

        <section className="skills-terminal" aria-label="Statut des compétences">
          <span className="skills-terminal__indicator" aria-hidden="true" />
          <div>
            {TERMINAL_LINES.map((line, index) => (
              <p
                key={line}
                style={{ '--skill-delay': `${index * 90}ms` } as SkillStyle}
                className={index === 0 ? 'skills-terminal__command' : undefined}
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
