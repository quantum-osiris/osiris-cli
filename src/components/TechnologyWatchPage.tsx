import type { CSSProperties, ReactNode } from 'react'
import { AsciiRainBackground } from './AsciiRainBackground'
import { CyberBackground } from './CyberBackground'

type TechnologyWatchPageProps = {
  onOpenRealtimeNews: () => void
  onReturnDashboard: () => void
}

type WatchStyle = CSSProperties & {
  '--watch-delay': string
}

const KEY_FIGURES = [
  {
    icon: '🧨',
    title: 'Les PME sont très exposées aux ransomwares',
    figure: '88 %',
    detail: 'des violations SMB/PME impliquent du ransomware selon le Verizon DBIR 2025.',
    text: 'Cela montre que les PME sont des cibles prioritaires et que l’EDR est essentiel pour détecter rapidement les comportements suspects sur les postes.',
  },
  {
    icon: '🎣',
    title: 'Le phishing reste une menace majeure',
    figure: '≈ 70 %',
    detail: 'des entreprises s’attendent à subir une attaque phishing réussie.',
    text: 'Le phishing peut être le point d’entrée d’une compromission, ce qui renforce l’intérêt d’un EDR couplé à de la sensibilisation utilisateur.',
  },
  {
    icon: '⏱️',
    title: 'Les incidents provoquent de l’arrêt d’activité',
    figure: '40 %',
    detail: 'des entreprises ont perdu au moins une journée après un incident de sécurité.',
    text: 'Pour une PME, une interruption peut avoir un impact important ; l’EDR aide à réagir plus vite et à limiter les dégâts.',
  },
  {
    icon: '🎓',
    title: 'Les PME manquent encore de formation cybersécurité',
    figure: '42 %',
    detail: 'des PME forment régulièrement leurs employés à la sécurité.',
    text: 'L’EDR ne suffit pas seul : il doit être accompagné de bonnes pratiques et de formations utilisateurs.',
  },
  {
    icon: '🧠',
    title: 'L’IA et les outils avancés restent peu utilisés par les PME',
    figure: '11 %',
    detail: 'des PME utilisent des outils de sécurité alimentés par l’IA.',
    text: 'Les solutions EDR modernes deviennent plus accessibles et peuvent aider les PME à mieux détecter les menaces avancées.',
  },
  {
    icon: '🛡️',
    title: 'Le Managed EDR / MDR devient une tendance forte',
    figure: '24/7',
    detail: 'surveillance via des prestataires ou SOC externalisés.',
    text: 'Beaucoup de PME n’ont pas d’équipe cybersécurité interne ; les solutions managées permettent de bénéficier d’une détection et d’une réponse continues.',
  },
]

const KEY_FIGURE_SOURCES = [
  'Verizon DBIR 2025',
  'Kaseya Cybersecurity Outlook 2026',
  'CrowdStrike / NordLayer SMB cybersecurity update',
  'Huntress Managed EDR / MDR pour petites structures',
]

const EDR_WORKFLOW = [
  {
    icon: '📊',
    title: 'Collecte en continu',
    text: 'Surveillance permanente des endpoints : postes utilisateurs, serveurs, machines virtuelles, terminaux mobiles et environnements cloud.',
  },
  {
    icon: '🧠',
    title: 'Détection comportementale',
    text: 'Analyse des comportements suspects grâce à des règles de détection, de l’intelligence artificielle, du machine learning et de la corrélation d’événements.',
  },
  {
    icon: '⚡',
    title: 'Réponse automatique',
    text: 'Isolement d’un poste compromis, mise en quarantaine d’un fichier, blocage d’un processus malveillant, rollback ou déclenchement d’une alerte.',
  },
  {
    icon: '🔍',
    title: 'Investigation forensic',
    text: 'Analyse détaillée après incident : origine de l’attaque, chronologie, machine concernée, utilisateur impacté, fichiers modifiés et mouvements latéraux.',
  },
  {
    icon: '🖥️',
    title: 'Console centralisée',
    text: 'Tableau de bord unique pour visualiser les alertes, prioriser les risques et suivre l’état de sécurité du parc informatique.',
  },
]

const SME_BENEFITS = [
  {
    title: 'Protection avancée sans SOC interne',
    text: 'Un EDR permet à une PME de renforcer sa sécurité même avec une petite équipe informatique.',
  },
  {
    title: 'Détection des menaces inconnues et zero-day',
    text: 'Les comportements anormaux peuvent être détectés même lorsqu’aucune signature antivirus classique n’existe.',
  },
  {
    title: 'Meilleure conformité RGPD et préparation NIS2',
    text: 'Depuis le 17 mars 2026, l’ANSSI met à disposition le Référentiel Cyber France pour accompagner les objectifs de sécurité liés à NIS2.',
  },
  {
    title: 'Réduction du temps de réponse',
    text: 'Les alertes sont centralisées, priorisées et peuvent déclencher des actions automatiques.',
  },
  {
    title: 'Intégration avec des offres managées',
    text: 'Pour les PME sans RSSI ou SOC interne, l’EDR peut être exploité par un prestataire MSSP ou un SOC externalisé.',
  },
]

const RECENT_UPDATES = [
  {
    date: 'Mars 2026',
    title: 'L’ANSSI confirme un niveau de menace élevé en France',
    text: 'Le Panorama de la cybermenace 2025 indique que les frontières entre acteurs étatiques et cybercriminels s’érodent, avec des attaquants plus difficiles à suivre.',
  },
  {
    date: 'Mars 2026',
    title: 'L’ANSSI publie le Référentiel Cyber France pour préparer NIS2',
    text: 'Ce référentiel liste les mesures recommandées pour atteindre les objectifs de sécurité liés à NIS2.',
  },
  {
    date: 'Avril 2026',
    title: 'Le marché mondial de l’EDR continue sa forte croissance',
    text: 'Le marché est estimé à 7,23 milliards USD en 2026 et pourrait atteindre 45,95 milliards USD en 2034.',
  },
  {
    date: 'Décembre 2025',
    title: 'AWS Security Hub devient généralement disponible avec analyse des risques en quasi temps réel',
    text: 'AWS Security Hub permet de corréler les signaux de sécurité issus de plusieurs services, afin de mieux prioriser les risques et les actions de remédiation.',
  },
  {
    date: 'Juin 2025',
    title: 'Microsoft prépare une architecture Windows plus résiliente pour les solutions EDR/antivirus',
    text: 'Microsoft travaille à faire fonctionner certains composants de sécurité hors du noyau Windows afin d’améliorer la stabilité et limiter les risques liés aux pilotes de sécurité.',
  },
]

const WATCH_TOOLS = [
  {
    icon: '🔔',
    title: 'Google Alerts',
    type: 'Gratuit',
    text: 'Surveillance de mots-clés : EDR, ransomware, Microsoft Defender, SentinelOne, CrowdStrike, NIS2.',
  },
  {
    icon: '📰',
    title: 'Feedly',
    type: 'Freemium',
    text: 'Agrégation de flux RSS spécialisés en cybersécurité.',
  },
  {
    icon: '📖',
    title: 'Inoreader',
    type: 'Freemium',
    text: 'Veille avancée avec filtres, tags et suivi de sources techniques.',
  },
  {
    icon: '🤖',
    title: 'IFTTT / Zapier',
    type: 'Automatisation',
    text: 'Automatisation d’alertes vers mail, Discord, Slack ou tableau de bord.',
  },
  {
    icon: '🌍',
    title: 'Talkwalker Alerts',
    type: 'Gratuit',
    text: 'Suivi de mentions web et d’actualités cybersécurité.',
  },
  {
    icon: '🛡️',
    title: 'CERT-FR / ANSSI',
    type: 'Institutionnel',
    text: 'Suivi des alertes de vulnérabilités, bulletins de sécurité et rapports officiels.',
  },
]

const EDR_SOLUTIONS = [
  {
    title: 'Microsoft Defender for Endpoint',
    tag: 'Recommandé pour PME Microsoft 365',
    text: 'Solution native cloud, intégrée à l’écosystème Microsoft, compatible Windows, macOS, Linux, Android, iOS et IoT. Microsoft Defender for Endpoint propose une console centralisée, de l’EDR, de la gestion des vulnérabilités et des fonctions de réponse automatisée selon les licences.',
  },
  {
    title: 'SentinelOne Singularity Endpoint',
    tag: 'Réponse autonome et rollback',
    text: 'Solution orientée automatisation, avec actions de remédiation automatiques ou en un clic, rollback et corrélation des événements via Storyline.',
  },
  {
    title: 'CrowdStrike Falcon',
    tag: 'Premium / grandes PME / ETI',
    text: 'Plateforme reconnue pour la protection endpoint, la détection basée sur l’IA et la threat intelligence. CrowdStrike indique que 82 % des détections en 2025 étaient sans malware, ce qui montre l’importance de détecter les comportements plutôt que seulement les fichiers malveillants.',
  },
  {
    title: 'Bitdefender GravityZone EDR / XDR',
    tag: 'Bon équilibre protection, coût et simplicité',
    text: 'Solution orientée prévention, détection et réponse, avec corrélation automatique entre endpoints et fonctionnalités XDR.',
  },
  {
    title: 'TEHTRIS EDR OPTIMUS',
    tag: 'Solution française / souveraine',
    text: 'Solution EDR française permettant une surveillance 24/7, une détection des menaces inconnues, de l’hyperautomatisation et une visibilité globale du parc.',
  },
]

type EdrRating = 'Très bon' | 'Bon' | 'Moyen' | 'Limité'

const EDR_RATING_CLASS: Record<EdrRating, string> = {
  'Très bon': 'excellent',
  Bon: 'good',
  Moyen: 'medium',
  Limité: 'limited',
}

const EDR_COMPARISON_CRITERIA = [
  'Adaptation PME',
  'Déploiement',
  'Microsoft 365',
  'Détection',
  'Réponse auto.',
  'Rollback',
  'Supervision',
  'Coût / complexité',
  'Souveraineté UE',
  'Limites',
]

const EDR_COMPARISON_SOLUTIONS: Array<{
  solution: string
  summary: string
  ratings: EdrRating[]
}> = [
  {
    solution: 'Microsoft Defender for Endpoint',
    summary: 'Cohérent pour une PME déjà équipée en Windows et Microsoft 365.',
    ratings: ['Très bon', 'Bon', 'Très bon', 'Bon', 'Bon', 'Moyen', 'Très bon', 'Bon', 'Moyen', 'Moyen'],
  },
  {
    solution: 'SentinelOne',
    summary: 'Fort sur l’automatisation, la remédiation et le rollback.',
    ratings: ['Bon', 'Bon', 'Moyen', 'Très bon', 'Très bon', 'Très bon', 'Bon', 'Moyen', 'Moyen', 'Moyen'],
  },
  {
    solution: 'CrowdStrike Falcon',
    summary: 'Solution avancée, plutôt adaptée aux structures avec budget et pilotage sécurité.',
    ratings: ['Moyen', 'Bon', 'Moyen', 'Très bon', 'Bon', 'Moyen', 'Très bon', 'Limité', 'Moyen', 'Moyen'],
  },
  {
    solution: 'Bitdefender GravityZone',
    summary: 'Bon compromis entre protection, coût et console spécialisée.',
    ratings: ['Très bon', 'Bon', 'Moyen', 'Bon', 'Bon', 'Bon', 'Bon', 'Bon', 'Moyen', 'Moyen'],
  },
  {
    solution: 'TEHTRIS',
    summary: 'Option française intéressante quand la souveraineté est un critère important.',
    ratings: ['Bon', 'Moyen', 'Limité', 'Bon', 'Très bon', 'Bon', 'Bon', 'Moyen', 'Très bon', 'Moyen'],
  },
]

const CONCLUSION_ITEMS = [
  'une politique MFA obligatoire ;',
  'une stratégie de sauvegarde 3-2-1 ;',
  'une supervision des comptes Microsoft 365 ;',
  'une sensibilisation régulière des utilisateurs ;',
  'une procédure claire de réponse à incident ;',
  'un prestataire MSSP ou SOC externalisé si l’entreprise ne dispose pas d’équipe sécurité interne.',
]

const WATCH_LEARNINGS = [
  'meilleure compréhension du rôle d’un EDR dans la protection des postes et serveurs ;',
  'lien plus clair entre supervision, alertes et réponse à incident ;',
  'importance du patch management pour réduire l’exposition aux CVE connues ;',
  'intérêt du MFA et des sauvegardes 3-2-1 face aux risques de compromission et de ransomware ;',
  'capacité à comparer une solution technique selon le contexte réel d’une PME.',
]

const ANALYSIS_TERMINAL_LINES = [
  'lotfi@portfolio:~$ analyse --edr --date 11-05-2026',
  '[✓] Sujet analysé : EDR pour les PME',
  '[✓] Menaces identifiées : phishing, ransomware, compromission de comptes, exfiltration de données',
  '[✓] Solutions étudiées : Microsoft Defender, SentinelOne, CrowdStrike, Bitdefender, TEHTRIS',
  '[✓] Contexte réglementaire : RGPD, NIS2, Référentiel Cyber France',
  '[i] Recommandation : Pour une PME comme Bravestar, Microsoft Defender for Endpoint est un choix cohérent grâce à sa simplicité, son coût maîtrisé et son intégration native à l’environnement Windows / Microsoft 365.',
  'Portfolio BTS SIO SISR - Lotfi Elias',
]

const SOURCES = [
  {
    label: 'ANSSI — Panorama de la cybermenace 2025',
    url: 'https://www.cert.ssi.gouv.fr/uploads/CERTFR-2026-CTI-002.pdf',
  },
  {
    label: 'Cybermalveillance.gouv.fr — Rapport d’activité 2025',
    url: 'https://www.cybermalveillance.gouv.fr/medias/2026/03/RA_2025_Cybermalveillance_gouv_fr.pdf',
  },
  {
    label: 'Microsoft Learn — Microsoft Defender for Endpoint',
    url: 'https://learn.microsoft.com/en-us/defender-endpoint/overview-endpoint-detection-response',
  },
  {
    label: 'Microsoft Windows Blog — Windows Resiliency Initiative',
    url: 'https://blogs.windows.com/windowsexperience/2025/06/26/the-windows-resiliency-initiative-building-resilience-for-a-future-ready-enterprise/',
  },
  {
    label: 'AWS News Blog — AWS Security Hub',
    url: 'https://aws.amazon.com/blogs/aws/aws-security-hub-now-generally-available-with-near-real-time-analytics-and-risk-prioritization/',
  },
  {
    label: 'Fortune Business Insights — EDR Market 2026',
    url: 'https://www.fortunebusinessinsights.com/endpoint-detection-and-response-market-107235',
  },
  {
    label: 'CrowdStrike — Endpoint Security / Global Threat Report 2026',
    url: 'https://www.crowdstrike.com/en-us/global-threat-report/',
  },
  {
    label: 'SentinelOne — Singularity Endpoint Security',
    url: 'https://www.sentinelone.com/platform/singularity-endpoint/',
  },
  {
    label: 'Bitdefender — GravityZone EDR',
    url: 'https://www.bitdefender.com/business/products/endpoint-detection-response.html',
  },
  {
    label: 'TEHTRIS — EDR OPTIMUS',
    url: 'https://tehtris.com/',
  },
]

const WATCH_TICKER_ITEMS = [
  'EDR',
  'XDR',
  'Ransomware',
  'Phishing',
  'Microsoft 365',
  'MFA',
  'NIS2',
  'SOC externalisé',
  'Defender',
  'SentinelOne',
  'CrowdStrike',
  'Bitdefender',
  'TEHTRIS',
  'CERT-FR',
]

function WatchCard({
  children,
  className,
  index,
}: {
  children: ReactNode
  className: string
  index: number
}) {
  return (
    <article
      className={className}
      style={{ '--watch-delay': `${140 + index * 75}ms` } as WatchStyle}
    >
      {children}
    </article>
  )
}

export function TechnologyWatchPage({
  onOpenRealtimeNews,
  onReturnDashboard,
}: TechnologyWatchPageProps) {
  return (
    <main className="portfolio-shell watch-shell">
      <CyberBackground />
      <AsciiRainBackground variant="internal" />
      <div className="watch-layout">
        <header className="watch-hero">
          <button className="dashboard-back" type="button" onClick={onReturnDashboard}>
            Retour au dashboard
          </button>
          <div className="watch-hero__panel">
            <div>
              <p className="watch-kicker">Endpoint Detection and Response</p>
              <h1>Veille Technologique</h1>
              <p className="watch-hero__subtitle">L’essor des solutions EDR pour les PME</p>
              <p className="watch-hero__meta">
                Endpoint Detection and Response — Cybersécurité, supervision et réponse aux incidents
              </p>
              <p className="watch-hero__theme">
                Thème : EDR en PME / protection des postes, serveurs et environnements cloud
              </p>
              <button className="watch-live-button" type="button" onClick={onOpenRealtimeNews}>
                Flux de veille automatisé
              </button>
            </div>
            <pre className="watch-ascii" aria-hidden="true">{`[ EDR WATCH ]
  endpoints ── telemetry
      │            │
  behavior ── correlation
      │            │
  alert ── isolate ── respond
      │
  SME SECURITY NODE`}</pre>
          </div>
        </header>

        <section className="watch-orbit" aria-label="Flux de veille EDR">
          <div className="watch-orbit__track" aria-hidden="true">
            {[...WATCH_TICKER_ITEMS, ...WATCH_TICKER_ITEMS].map((item, index) => (
              <span key={`${item}-${index}`}>{item}</span>
            ))}
          </div>
        </section>

        <section className="watch-panel watch-intro">
          <p>
            La cybersécurité reste un enjeu majeur pour les entreprises, y compris les PME. En
            2025, l’ANSSI a recensé 2 209 signalements et 1 366 incidents portés à sa
            connaissance, avec un niveau de menace toujours élevé. Les secteurs les plus touchés
            sont notamment l’éducation et la recherche, les ministères et collectivités
            territoriales, la santé et les télécommunications.
          </p>
          <p>
            Les attaques évoluent : phishing plus personnalisé, compromission de comptes Microsoft
            365, exfiltration de données, rançongiciels et attaques sans malware deviennent des
            menaces concrètes pour les PME. Cybermalveillance.gouv.fr indique que l’hameçonnage
            reste une menace massive, avec 108 000 demandes d’assistance en 2025, et que les
            rançongiciels restent à un niveau élevé chez les professionnels.
          </p>
        </section>

        <section className="watch-panel">
          <div className="watch-section-title">
            <span>[intro]</span>
            <h2>Introduction</h2>
          </div>
          <p>
            Face à la montée des cyberattaques, les PME ne peuvent plus se contenter d’un
            antivirus classique. Les solutions EDR permettent de surveiller les postes de travail,
            serveurs et terminaux en continu afin de détecter les comportements suspects, analyser
            les incidents et déclencher des actions de réponse.
          </p>
          <p>
            Un EDR agit comme un antivirus nouvelle génération : il ne se limite pas à bloquer les
            menaces connues, mais analyse le comportement des processus, les connexions réseau, les
            modifications système, les fichiers suspects et les tentatives de compromission.
            Microsoft décrit par exemple les fonctionnalités EDR comme des détections avancées,
            quasiment en temps réel et exploitables par les analystes sécurité.
          </p>
        </section>

        <section className="watch-section">
          <div className="watch-section-title">
            <span>[metrics]</span>
            <h2>Points importants</h2>
          </div>
          <div className="watch-grid watch-grid--four">
            {KEY_FIGURES.map((figure, index) => (
              <WatchCard key={figure.title} className="watch-stat" index={index}>
                <span className="watch-card__icon" aria-hidden="true">
                  {figure.icon}
                </span>
                <h3>{figure.title}</h3>
                <p className="watch-stat__figure">{figure.figure}</p>
                <p className="watch-stat__detail">{figure.detail}</p>
                <p>{figure.text}</p>
              </WatchCard>
            ))}
          </div>
          <p className="watch-stat__synthesis">
            <strong>Synthèse :</strong> Les actualités récentes montrent que les PME sont fortement
            exposées aux ransomwares, au phishing et aux interruptions d’activité. L’EDR devient donc
            une solution importante pour surveiller les postes, détecter les attaques, isoler
            rapidement les machines compromises et améliorer la réponse aux incidents.
          </p>
          <p className="watch-stat__sources">
            Sources : {KEY_FIGURE_SOURCES.join(' · ')}
          </p>
        </section>

        <section className="watch-section">
          <div className="watch-section-title">
            <span>[pipeline]</span>
            <h2>Fonctionnement des EDR</h2>
          </div>
          <div className="watch-grid watch-grid--workflow">
            {EDR_WORKFLOW.map((step, index) => (
              <WatchCard key={step.title} className="watch-feature" index={index}>
                <span className="watch-card__icon" aria-hidden="true">
                  {step.icon}
                </span>
                <h3>{step.title}</h3>
                <p>{step.text}</p>
              </WatchCard>
            ))}
          </div>
        </section>

        <section className="watch-section">
          <div className="watch-section-title">
            <span>[sme]</span>
            <h2>Avantages pour les PME</h2>
          </div>
          <div className="watch-grid watch-grid--benefits">
            {SME_BENEFITS.map((benefit, index) => (
              <WatchCard key={benefit.title} className="watch-benefit" index={index}>
                <h3>{benefit.title}</h3>
                <p>{benefit.text}</p>
              </WatchCard>
            ))}
          </div>
        </section>

        <section className="watch-section">
          <div className="watch-section-title">
            <span>[timeline]</span>
            <h2>Nouveautés récentes</h2>
          </div>
          <div className="watch-timeline">
            {RECENT_UPDATES.map((update, index) => (
              <WatchCard key={`${update.date}-${update.title}`} className="watch-update" index={index}>
                <span className="watch-update__date">{update.date}</span>
                <h3>{update.title}</h3>
                <p>{update.text}</p>
              </WatchCard>
            ))}
          </div>
        </section>

        <section className="watch-section">
          <div className="watch-section-title">
            <span>[tools]</span>
            <h2>Outils de veille technologique</h2>
          </div>
          <div className="watch-grid watch-grid--tools">
            {WATCH_TOOLS.map((tool, index) => (
              <WatchCard key={tool.title} className="watch-tool" index={index}>
                <span className="watch-card__icon" aria-hidden="true">
                  {tool.icon}
                </span>
                <h3>{tool.title}</h3>
                <p className="watch-tool__type">{tool.type}</p>
                <p>{tool.text}</p>
              </WatchCard>
            ))}
          </div>
        </section>

        <section className="watch-section">
          <div className="watch-section-title">
            <span>[market]</span>
            <h2>Marché & solutions adaptées aux PME</h2>
          </div>
          <div className="watch-solutions">
            {EDR_SOLUTIONS.map((solution, index) => (
              <WatchCard key={solution.title} className="watch-solution" index={index}>
                <h3>{solution.title}</h3>
                <p className="watch-solution__tag">{solution.tag}</p>
                <p>{solution.text}</p>
              </WatchCard>
            ))}
          </div>
        </section>

        <section className="watch-section">
          <div className="watch-section-title">
            <span>[compare]</span>
            <h2>Comparaison des solutions EDR pour une PME</h2>
          </div>
          <div className="watch-comparison-wrap">
            <table className="watch-comparison-table">
              <thead>
                <tr>
                  <th scope="col">Solution</th>
                  {EDR_COMPARISON_CRITERIA.map((criterion) => (
                    <th scope="col" key={criterion}>
                      {criterion}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {EDR_COMPARISON_SOLUTIONS.map((solution) => (
                  <tr key={solution.solution}>
                    <th scope="row">
                      <strong>{solution.solution}</strong>
                      <span>{solution.summary}</span>
                    </th>
                    {solution.ratings.map((rating, index) => (
                      <td key={`${solution.solution}-${EDR_COMPARISON_CRITERIA[index]}`}>
                        <span className={`watch-rating watch-rating--${EDR_RATING_CLASS[rating]}`}>
                          {rating}
                        </span>
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>

        <section className="watch-panel">
          <div className="watch-section-title">
            <span>[conclusion]</span>
            <h2>Conclusion personnelle</h2>
          </div>
          <p>
            Les solutions EDR deviennent indispensables pour les PME, car les menaces actuelles ne
            se limitent plus aux virus classiques. Les attaques modernes passent souvent par le
            phishing, la compromission de comptes, l’exploitation de services exposés, les
            ransomwares ou l’exfiltration de données.
          </p>
          <p>
            Après comparaison, Microsoft Defender for Endpoint me semble être une solution
            cohérente pour une PME déjà équipée en environnement Microsoft, car elle limite la
            complexité de déploiement et s’intègre naturellement à Windows et Microsoft 365. Ce
            choix reste à confirmer selon les licences disponibles, le budget, le niveau
            d’administration interne et les besoins de supervision. SentinelOne ou Bitdefender
            peuvent être plus pertinents si l’entreprise recherche davantage d’automatisation ou une
            console plus spécialisée.
          </p>
          <p>À moyen terme, l’idéal serait de compléter l’EDR avec :</p>
          <ul className="watch-list">
            {CONCLUSION_ITEMS.map((item) => (
              <li key={item}>
                <span aria-hidden="true">➤</span>
                {item}
              </li>
            ))}
          </ul>
          <div className="watch-section-title watch-section-title--compact">
            <span>[bilan]</span>
            <h2>Ce que cette veille m’a apporté</h2>
          </div>
          <ul className="watch-list watch-list--learning">
            {WATCH_LEARNINGS.map((item) => (
              <li key={item}>
                <span aria-hidden="true">➤</span>
                {item}
              </li>
            ))}
          </ul>
        </section>

        <section className="watch-terminal" aria-label="Terminal d’analyse EDR">
          <span className="watch-terminal__indicator" aria-hidden="true" />
          <div>
            {ANALYSIS_TERMINAL_LINES.map((line, index) => (
              <p
                key={line}
                style={{ '--watch-delay': `${index * 90}ms` } as WatchStyle}
                className={index === 0 ? 'watch-terminal__command' : undefined}
              >
                {line}
              </p>
            ))}
          </div>
        </section>

        <section className="watch-section">
          <div className="watch-section-title">
            <span>[sources]</span>
            <h2>Sources et références</h2>
          </div>
          <div className="watch-sources">
            {SOURCES.map((source) => (
              <a key={source.label} href={source.url} target="_blank" rel="noreferrer">
                {source.label}
              </a>
            ))}
          </div>
        </section>
      </div>
    </main>
  )
}
