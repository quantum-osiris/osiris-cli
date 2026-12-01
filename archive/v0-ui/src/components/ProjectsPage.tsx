import type { CSSProperties } from 'react'
import { lazy, Suspense } from 'react'
import { AsciiRainBackground } from './AsciiRainBackground'
import { CyberBackground } from './CyberBackground'

type ProjectsPageProps = {
  onReturnDashboard: () => void
}

type ProjectDownload = {
  label: string
  url: string
}

type ProjectVisual = {
  src: string
  alt: string
}

type ProjectDetailSection = {
  title: string
  paragraphs?: string[]
  items?: string[]
}

type TechnicalProject = {
  title: string
  objective: string
  tasks: string[]
  technologies: string[]
  downloads: ProjectDownload[]
  period?: string
  location?: string
  eyebrow?: string
  note?: string
  visual?: ProjectVisual
  detailSections?: ProjectDetailSection[]
}

type ProjectStyle = CSSProperties & {
  '--project-delay': string
}

const Squirellanimation = lazy(() => import('./Squirellanimation'))

const PROJECTS: TechnicalProject[] = [
  {
    title: "Installation et configuration d'un Windows Server 2022",
    objective: "Mettre en œuvre un serveur Windows Server pour l'annuaire d'entreprise.",
    tasks: ['Installation', 'Configuration IP', 'Rôle Active Directory', 'DNS'],
    technologies: ['Windows Server 2022', '☁️ VMware'],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: 'https://drive.google.com/drive/u/4/folders/1yoFsv1NmLy-v9_aes30wHJzWHTZBzXxK',
      },
    ],
  },
  {
    title: 'Installation et configuration des clients Windows et Linux',
    objective: 'Déployer des postes client Windows et Linux et les intégrer au domaine.',
    tasks: ['Installation', 'Configuration IP', 'Test réseau', 'Intégration AD'],
    technologies: ['Windows 11', 'Debian', 'Ubuntu', '☁️ VMware'],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: 'https://testipformation.sharepoint.com/sites/MLVBTSSIO26.1-GROUPE1/Supports%20de%20cours/Forms/AllItems.aspx?csf=1&web=1&e=jdK4CG&CID=aed1ef61%2D34f8%2D4594%2D907b%2D882bd6de09d8&FolderCTID=0x0120004168D725A915874CB83B26C74CCB1891&id=%2Fsites%2FMLVBTSSIO26%2E1%2DGROUPE1%2FSupports%20de%20cours%2FSISR%2FWindows%20Client',
      },
    ],
  },
  {
    title: "Installation et configuration d'un outil d'inventaire et ticketing — GLPI",
    objective: 'Installer GLPI avec FusionInventory sur Debian.',
    tasks: ['Mise en place serveur LAMP', 'LDAP', 'Gestion du parc informatique'],
    technologies: ['GLPI', 'Apache', 'MariaDB', '⚙️ FusionInventory'],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: 'https://drive.usercontent.google.com/u/0/uc?id=1RIds-08EFAQ5p75DNhze4VL0eGo5KUAS&export=download',
      },
    ],
  },
  {
    title: 'Mise en place de VLAN',
    objective: 'Séparer logiquement les réseaux pour sécuriser les services.',
    tasks: ['Création de VLANs', 'Configuration des ports', 'Routage inter-VLAN'],
    technologies: ['Cisco Packet Tracer'],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: 'https://drive.usercontent.google.com/u/0/uc?id=1kQIhIZ6sfZhGuey6Wm_gco-ulu1_k2s6&export=download',
      },
    ],
  },
  {
    title: 'Cas GSB : AP1 Proposition Commerciale GSB',
    objective: "Répondre à une demande commerciale d'infrastructure réseau.",
    tasks: ['Choix de matériel', 'Topologie réseau', 'Proposition chiffrée'],
    technologies: ['⚙️ Analyse commerciale', '⚙️ Infrastructure réseau'],
    downloads: [
      {
        label: 'Télécharger la documentation 1',
        url: 'https://drive.usercontent.google.com/u/0/uc?id=1KA66g2YNynuFSDIYGeWSf_R-YhAYEDjs&export=download',
      },
      {
        label: 'Télécharger la documentation 2',
        url: 'https://drive.usercontent.google.com/u/0/uc?id=1q8BW3njOzmnpjhVCsCuD8tsuxG42OuTf&export=download',
      },
    ],
  },
  {
    title: "Cas GSB : AP2 Plan d'infrastructure réseau",
    objective: 'Concevoir un plan IP et une architecture réseau complète.',
    tasks: ["Plan d'adressage", 'Schéma réseau — YED', 'Analyse des besoins'],
    technologies: ["YED", "Plan d'adressage IP", '⚙️ Architecture réseau'],
    downloads: [
      {
        label: 'Télécharger la documentation 1',
        url: 'https://drive.usercontent.google.com/u/0/uc?id=1doEXY-uRvhSr624wBXlaohyRzs2-yTvj&export=download',
      },
      {
        label: 'Télécharger la documentation 2',
        url: 'https://drive.usercontent.google.com/u/0/uc?id=1zxUw-952IQyxPy9Mwc3dw2h5iVPY0rBV&export=download',
      },
    ],
  },
]

const PROFESSIONAL_REALIZATIONS: TechnicalProject[] = [
  {
    title: 'Assistance aux utilisateurs : résolution des problèmes (incidents) et des questions (demandes).',
    period: '02/09/25 au 31/08/26',
    eyebrow: 'Réalisation professionnelle 1',
    objective:
      'Participation au support informatique auprès des utilisateurs afin de traiter les incidents, répondre aux demandes et assurer le bon fonctionnement des postes, périphériques et services informatiques.',
    tasks: [
      'Analyse et qualification des demandes utilisateurs',
      'Diagnostic des symptômes et vérification des accès',
      'Tests de connectivité, d’impression et de fonctionnement poste',
      'Validation de l’intervention avec l’utilisateur',
    ],
    technologies: ['Support IT', 'Diagnostic', 'Postes utilisateurs', 'Réseau', 'MCO'],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: '/docs/realisations-professionnelles/assistance-utilisateurs.html',
      },
    ],
  },
  {
    title: 'Mise en place d’une stratégie de sauvegarde automatisée des données sur un serveur',
    period: '02/09/25 au 31/08/26',
    eyebrow: 'Réalisation professionnelle 2',
    objective:
      'Mise en place d’une sauvegarde automatisée avec une solution Microsoft afin de protéger les données importantes stockées sur un serveur et de faciliter leur restauration en cas d’incident.',
    tasks: [
      'Identification des données importantes à protéger',
      'Configuration d’une sauvegarde planifiée',
      'Contrôle des journaux et rapports d’exécution',
      'Vérification de l’espace disponible et test de restauration ciblé',
    ],
    technologies: ['Microsoft', 'Sauvegarde', 'Automatisation', 'Continuité de service'],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: '/docs/realisations-professionnelles/sauvegarde-automatisee-serveur.html',
      },
    ],
  },
  {
    title: 'Configuration d’un serveur DNS',
    period: '02/09/25 au 31/08/26',
    eyebrow: 'Réalisation professionnelle 3',
    objective:
      'Configuration des enregistrements DNS d’un nom de domaine afin de rendre un site web accessible en ligne via une adresse personnalisée.',
    tasks: [
      'Analyse des informations fournies par l’hébergeur',
      'Configuration des enregistrements A et CNAME',
      'Attente et suivi de la propagation DNS',
      'Vérification avec navigateur, nslookup et ping',
    ],
    technologies: ['DNS', 'Nom de domaine', 'Service web', 'Diagnostic réseau'],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: '/docs/realisations-professionnelles/configuration-serveur-dns.html',
      },
    ],
  },
  {
    title: "Gestion baie informatique : remplacement d'équipement, rebrassage.",
    period: '02/09/25 au 31/08/26',
    eyebrow: 'Réalisation professionnelle 4',
    objective:
      'Intervention dans un bâtiment de l’entreprise afin de corriger des problèmes de connectivité réseau, notamment liés aux imprimantes, par un diagnostic physique, un remplacement d’équipement et un rebrassage en baie informatique.',
    tasks: [
      'Contrôle des branchements dans la baie informatique',
      'Identification des câbles, ports de switch et prises réseau',
      'Remplacement d’éléments défectueux et rebrassage',
      'Tests de connectivité, ping et impression',
    ],
    technologies: ['Baie informatique', 'Switch', 'Câblage', 'Imprimantes réseau', 'Ping'],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: '/docs/realisations-professionnelles/gestion-baie-informatique.html',
      },
    ],
  },
  {
    title:
      'Mise en place d’un système de journalisation et de supervision sur une base de données pour le suivi des accès et des performances.',
    period: '02/09/25 au 31/08/26',
    eyebrow: 'Réalisation professionnelle 5',
    objective:
      'Mise en place chez Bravestar d’un environnement Microsoft 365 basé sur Teams et SharePoint, avec structuration des espaces, gestion des droits, création d’une base de suivi SharePoint, journalisation des actions et supervision de l’activité.',
    tasks: [
      'Configuration d’espaces Teams et SharePoint',
      'Création d’une liste SharePoint structurée pour le suivi',
      'Paramétrage et vérification des droits utilisateurs',
      'Exploitation des journaux et rapports Microsoft 365',
    ],
    technologies: ['Microsoft 365', 'Teams', 'SharePoint', 'Journalisation', 'Supervision'],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: '/docs/realisations-professionnelles/journalisation-supervision-sharepoint.html',
      },
    ],
  },
]

const E6_REALIZATIONS: TechnicalProject[] = [
  {
    title:
      'Déploiement et configuration d’un pare-feu virtuel OPNsense pour le routage inter-VLAN et la sécurisation des flux réseau',
    period: '01/09/2025 au 30/04/2026',
    location: 'IPSSI Marne-la-Vallée',
    eyebrow: 'Réalisation E6 - Infrastructure réseau',
    objective:
      'Cette réalisation consiste à déployer une machine virtuelle OPNsense sur Proxmox VE afin d’assurer le routage inter-VLAN, le filtrage des flux et l’accès Internet contrôlé pour plusieurs réseaux séparés en VLAN.',
    visual: {
      src: '/schema-e6-opnsense-vlans.png',
      alt: 'Schéma OPNsense pour le routage inter-VLAN et la sécurisation des flux réseau',
    },
    tasks: [
      'Déploiement d’une machine virtuelle OPNsense dans un environnement Proxmox VE',
      'Configuration d’une interface WAN reliée au réseau de l’établissement',
      'Configuration d’une interface LAN transportant les VLAN en 802.1Q',
      'Mise en place du routage inter-VLAN',
      'Mise en place de règles de filtrage entre les réseaux',
      'Configuration du NAT sortant pour permettre l’accès Internet aux VLAN autorisés',
      'Isolement du VLAN Invités afin qu’il puisse accéder à Internet sans accéder au réseau interne',
    ],
    technologies: [
      'Concevoir une solution d’infrastructure réseau',
      'Installer, tester et déployer une solution d’infrastructure réseau',
      'Exploiter, dépanner et superviser une solution d’infrastructure réseau',
      'Sécuriser les flux entre plusieurs zones réseau',
      'Mettre en œuvre une segmentation réseau avec des VLAN',
    ],
    detailSections: [
      {
        title: 'Contexte',
        paragraphs: [
          'La Maison des Ligues de Lorraine souhaite améliorer la segmentation réseau et renforcer la sécurité des échanges entre différentes zones logiques. L’objectif est de mettre en place un pare-feu virtualisé centralisé permettant d’assurer le routage inter-VLAN, le filtrage des flux réseau et l’accès Internet contrôlé pour les différents services.',
        ],
      },
      {
        title: 'VLAN configurés',
        items: [
          'VLAN 710 - Admin : 10.74.10.0/24',
          'VLAN 720 - Utilisateurs : 10.74.20.0/24',
          'VLAN 730 - WiFi : 10.74.30.0/24',
          'VLAN 740 - Invités : 10.74.40.0/24',
        ],
      },
      {
        title: 'Tests de validation',
        items: [
          'Vérification des interfaces VLAN',
          'Validation du routage inter-VLAN',
          'Test d’accès Internet depuis les VLAN autorisés',
          'Contrôle du filtrage entre les réseaux',
          'Validation de l’isolement du VLAN Invités',
        ],
      },
    ],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: '/fiche-e6-opnsense.pdf',
      },
    ],
  },
  {
    title: 'Installation et configuration d’une infrastructure avec un serveur DHCP',
    period: '01/09/2025 au 30/04/2026',
    location: 'IPSSI Marne-la-Vallée',
    eyebrow: 'Réalisation E6 - Service réseau',
    objective:
      'Cette réalisation consiste à déployer un serveur DHCP Windows Server dans une infrastructure virtualisée sous Proxmox VE afin d’automatiser l’attribution des paramètres réseau sur plusieurs VLAN.',
    visual: {
      src: '/schema-e6-dhcp-vlans.png',
      alt: 'Schéma DHCP multi-VLAN avec Windows Server, OPNsense et switchs Cisco Catalyst',
    },
    tasks: [
      'Déploiement d’une machine virtuelle Windows Server sous Proxmox VE',
      'Installation et configuration du rôle DHCP sur Windows Server',
      'Création des étendues DHCP pour les différents VLAN',
      'Configuration des plages d’adresses IP selon le plan d’adressage',
      'Distribution automatique des paramètres réseau aux clients',
      'Transmission de la passerelle par défaut, du masque et des serveurs DNS',
      'Intégration avec OPNsense pour le routage inter-VLAN et les switchs Cisco Catalyst',
      'Validation du fonctionnement sur plusieurs VLAN',
    ],
    technologies: [
      'Concevoir une solution d’infrastructure réseau',
      'Installer, tester et déployer une solution d’infrastructure réseau',
      'Exploiter, dépanner et superviser une solution d’infrastructure réseau',
      'Mettre en place un service DHCP',
      'Administrer un service réseau dans une infrastructure multi-VLAN',
      'Vérifier et diagnostiquer l’attribution des paramètres IP',
    ],
    detailSections: [
      {
        title: 'Contexte',
        paragraphs: [
          'La Maison des Ligues de Lorraine souhaite automatiser l’attribution des paramètres IP aux équipements utilisateurs selon leur VLAN d’appartenance. L’objectif est de mettre en place un serveur DHCP capable de distribuer automatiquement les adresses IP sur plusieurs réseaux logiques de l’infrastructure.',
        ],
      },
      {
        title: 'Plan d’adressage DHCP',
        items: [
          'VLAN 710 - Admin : 10.74.10.0/24 - Plage DHCP : 10.74.10.100 à 10.74.10.150 - Passerelle : 10.74.10.254',
          'VLAN 720 - Utilisateurs : 10.74.20.0/24 - Plage DHCP : 10.74.20.100 à 10.74.20.200 - Passerelle : 10.74.20.254',
          'VLAN 730 - WiFi : 10.74.30.0/24 - Plage DHCP : 10.74.30.100 à 10.74.30.220 - Passerelle : 10.74.30.254',
          'VLAN 740 - Invités : 10.74.40.0/24 - Plage DHCP : 10.74.40.100 à 10.74.40.220 - Passerelle : 10.74.40.254',
        ],
      },
      {
        title: 'Tests de validation',
        items: [
          'Vérification de l’attribution automatique d’une adresse IP sur chaque VLAN',
          'Contrôle de la cohérence de l’adresse reçue avec la plage DHCP du VLAN concerné',
          'Vérification de la passerelle par défaut transmise au client',
          'Vérification des serveurs DNS transmis au client',
          'Test de renouvellement du bail DHCP',
          'Validation de la connectivité réseau après obtention de l’adresse IP',
        ],
      },
    ],
    downloads: [
      {
        label: 'Télécharger la documentation',
        url: '/fiche-e6-dhcp.pdf',
      },
    ],
  },
]

const PROJECT_TERMINAL_LINES = [
  'lotfi@portfolio:~$ projects --count --status',
  '[✓] 6 projets de formation documentés',
  '[✓] 5 réalisations professionnelles ajoutées',
  '[✓] 2 réalisations E6 infrastructure réseau ajoutées',
  '[✓] Technologies: Windows Server, Linux, GLPI, Cisco, VLAN, Microsoft 365, OPNsense',
  '[✓] Documentation disponible pour téléchargement',
  'Portfolio BTS SIO SISR - Lotfi Elias',
]

function ProjectCard({
  project,
  index,
  numberLabel,
}: {
  project: TechnicalProject
  index: number
  numberLabel?: string
}) {
  const projectNumber = numberLabel ?? String(index + 1).padStart(2, '0')

  return (
    <article
      className="project-card"
      style={{ '--project-delay': `${160 + index * 80}ms` } as ProjectStyle}
    >
      <span className="project-card__scanner" aria-hidden="true" />
      <header className="project-card__header">
        <span className="project-card__number" aria-hidden="true">
          {projectNumber}
        </span>
        <div>
          <p className="project-card__eyebrow">{project.eyebrow ?? `Projet ${index + 1}`}</p>
          <h2>{project.title}</h2>
          {project.period ? <p className="project-card__period">Période : {project.period}</p> : null}
          {project.location ? <p className="project-card__period">Lieu : {project.location}</p> : null}
        </div>
      </header>

      <section className="project-card__section">
        <h3>Objectif :</h3>
        <p>{project.objective}</p>
      </section>

      {project.visual ? (
        <figure className="project-card__visual">
          <img src={project.visual.src} alt={project.visual.alt} loading="lazy" />
        </figure>
      ) : null}

      <div className="project-card__columns">
        <section className="project-card__section">
          <h3>{project.eyebrow ? 'Actions principales :' : 'Tâches réalisées :'}</h3>
          <ul>
            {project.tasks.map((task) => (
              <li key={task}>
                <span aria-hidden="true">➤</span>
                {task}
              </li>
            ))}
          </ul>
        </section>

        <section className="project-card__section">
          <h3>{project.eyebrow ? 'Axes SISR mobilisés :' : 'Technologies utilisées :'}</h3>
          <ul className="project-card__chips">
            {project.technologies.map((technology) => (
              <li key={technology}>{technology}</li>
            ))}
          </ul>
        </section>
      </div>

      {project.detailSections?.length ? (
        <div className="project-card__details">
          {project.detailSections.map((section) => (
            <section className="project-card__detail" key={section.title}>
              <h3>{section.title}</h3>
              {section.paragraphs?.map((paragraph) => (
                <p key={paragraph}>{paragraph}</p>
              ))}
              {section.items?.length ? (
                <ul>
                  {section.items.map((item) => (
                    <li key={item}>
                      <span aria-hidden="true">➤</span>
                      {item}
                    </li>
                  ))}
                </ul>
              ) : null}
            </section>
          ))}
        </div>
      ) : null}

      <section className="project-card__downloads">
        <h3>{project.downloads.length > 1 ? 'Téléchargements :' : 'Téléchargement :'}</h3>
        <div className="project-card__links">
          {project.downloads.map((download) => (
            <a key={download.url} href={download.url} target="_blank" rel="noopener noreferrer">
              {download.label}
            </a>
          ))}
        </div>
        {project.note ? <p className="project-card__note">{project.note}</p> : null}
      </section>
    </article>
  )
}

export function ProjectsPage({ onReturnDashboard }: ProjectsPageProps) {
  return (
    <main className="portfolio-shell projects-shell">
      <CyberBackground />
      <AsciiRainBackground variant="internal" />
      <div className="projects-squirrel-backdrop" aria-hidden="true">
        <div className="projects-squirrel-backdrop__runner">
          <Suspense fallback={null}>
            <Squirellanimation showControls={false} autoPlay playbackRate={0.42} />
          </Suspense>
        </div>
      </div>
      <div className="projects-layout">
        <header className="projects-hero">
          <button className="dashboard-back" type="button" onClick={onReturnDashboard}>
            Retour au dashboard
          </button>
          <div className="projects-hero__panel">
            <div>
              <p className="projects-kicker">Réalisations dans le cadre de la formation BTS SIO SISR</p>
              <h1>Projets Techniques</h1>
            </div>
            <pre className="projects-ascii" aria-hidden="true">{`[ PROJECTS NODE ]
01 ─ WIN-SRV ─ AD/DNS
02 ─ CLIENTS ─ DOMAIN
03 ─ GLPI ─ INVENTORY
04 ─ VLAN ─ SEGMENT
05 ─ GSB/AP1 ─ PROPOSAL
06 ─ GSB/AP2 ─ NETWORK PLAN
07 ─ E6/OPNSENSE ─ FW/VLAN
08 ─ E6/DHCP ─ SCOPES`}</pre>
          </div>
        </header>

        <section className="projects-stream" aria-label="Flux des projets">
          <div className="projects-stream__track" aria-hidden="true">
            {[...PROJECTS, ...PROJECTS].map((project, index) => (
              <span key={`${project.title}-${index}`}>{project.title}</span>
            ))}
          </div>
        </section>

        <section className="projects-grid" aria-label="Liste des projets techniques">
          {PROJECTS.map((project, index) => (
            <ProjectCard key={project.title} project={project} index={index} />
          ))}
        </section>

        <section className="projects-section-heading" aria-labelledby="professional-title">
          <p className="projects-kicker">Expérience en entreprise - Bravestar</p>
          <h2 id="professional-title">Réalisations professionnelles</h2>
          <p>
            Ces réalisations reprennent les intitulés exacts de mon tableau de synthèse E5. Les
            documentations associées précisent le contexte, mes actions, les vérifications
            effectuées et les compétences SISR mobilisées.
          </p>
        </section>

        <section
          className="projects-grid"
          aria-label="Liste des réalisations professionnelles"
        >
          {PROFESSIONAL_REALIZATIONS.map((project, index) => (
            <ProjectCard
              key={project.title}
              project={project}
              index={PROJECTS.length + index}
              numberLabel={`RP${String(index + 1).padStart(2, '0')}`}
            />
          ))}
        </section>

        <section className="projects-section-heading" aria-labelledby="e6-title">
          <p className="projects-kicker">Épreuve E6 - Infrastructure réseau</p>
          <h2 id="e6-title">Réalisations E6</h2>
          <p>
            Cette section distingue les réalisations orientées infrastructure réseau : pare-feu,
            segmentation VLAN, routage inter-VLAN, services réseau et validation technique. Les
            documentations associées s’ouvrent directement en PDF dans un nouvel onglet.
          </p>
        </section>

        <section className="projects-grid" aria-label="Liste des réalisations E6">
          {E6_REALIZATIONS.map((project, index) => (
            <ProjectCard
              key={project.title}
              project={project}
              index={PROJECTS.length + PROFESSIONAL_REALIZATIONS.length + index}
              numberLabel={`E6${String(index + 1).padStart(2, '0')}`}
            />
          ))}
        </section>

        <section className="projects-terminal" aria-label="Statut des projets">
          <span className="projects-terminal__indicator" aria-hidden="true" />
          <div>
            {PROJECT_TERMINAL_LINES.map((line, index) => (
              <p
                key={line}
                style={{ '--project-delay': `${index * 90}ms` } as ProjectStyle}
                className={index === 0 ? 'projects-terminal__command' : undefined}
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
