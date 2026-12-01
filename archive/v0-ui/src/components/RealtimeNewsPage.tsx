import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { AsciiRainBackground } from './AsciiRainBackground'
import { CyberBackground } from './CyberBackground'

type RealtimeNewsPageProps = {
  onReturnWatch: () => void
}

type CveInfo = {
  id: string
  cvssScore: number | null
  cvssSeverity: string | null
  inKev: boolean
  affectedProduct: string
  action: string
}

type LiveNewsArticle = {
  id: string
  title: string
  url: string
  source: string
  sourceType: 'Officiel' | 'Presse cyber' | 'Éditeur' | 'Blog technique'
  excerpt: string
  summary: string
  publishedAt: string | null
  tags: string[]
  relevanceScore: number
  relevanceLabel: 'Élevée' | 'Bonne' | 'Ciblée'
  impactLabel: string
  impactPmeLevel: 'Faible' | 'Moyen' | 'Élevé'
  impactPme: string
  severityLabel: 'Critique' | 'Élevé' | 'Moyen' | 'Faible'
  actionRecommended: string
  cves: CveInfo[]
  mitreTactics: string[]
}

type NewsResponse = {
  articles: LiveNewsArticle[]
  fetchedAt: string
  query: string
}

type NewsItemStyle = CSSProperties & {
  '--news-delay': string
  '--accent-x': string
}

type SortMode = 'recent' | 'critical' | 'pme'
type ViewMode = 'articles' | 'summary'

const AUTO_REFRESH_INTERVAL_MS = 10 * 60 * 1000

const FILTERS = [
  'Tous',
  'EDR',
  'Ransomware',
  'Phishing',
  'Microsoft Defender',
  'SentinelOne',
  'CrowdStrike',
  'Bitdefender',
  'TEHTRIS',
  'Vulnérabilités critiques',
  'PME',
  'CVE',
  'NIS2',
] as const

const SORT_OPTIONS: Array<{ label: string; value: SortMode }> = [
  { label: 'Plus récent', value: 'recent' },
  { label: 'Plus critique', value: 'critical' },
  { label: 'Plus pertinent PME', value: 'pme' },
]

const SOURCE_CATEGORIES = [
  {
    label: 'Sources officielles',
    type: 'Officiel',
    sources: ['CERT-FR / ANSSI', 'CISA KEV', 'NVD', 'MITRE ATT&CK'],
  },
  {
    label: 'Sources éditeurs',
    type: 'Éditeur',
    sources: ['Microsoft', 'CrowdStrike', 'SentinelOne', 'Bitdefender', 'TEHTRIS'],
  },
  {
    label: 'Presse cyber',
    type: 'Presse cyber',
    sources: ['The Hacker News', 'Help Net Security', 'BleepingComputer', 'LeMagIT'],
  },
  {
    label: 'Blogs techniques',
    type: 'Blog technique',
    sources: ['Microsoft Security Blog', 'CrowdStrike Blog', 'SentinelOne Blog'],
  },
]

const severityRank: Record<LiveNewsArticle['severityLabel'], number> = {
  Critique: 4,
  Élevé: 3,
  Moyen: 2,
  Faible: 1,
}

const formatDate = (value: string | null) => {
  if (!value) {
    return 'Date non précisée'
  }

  const date = new Date(value)
  if (Number.isNaN(date.getTime())) {
    return 'Date non précisée'
  }

  return new Intl.DateTimeFormat('fr-FR', {
    dateStyle: 'medium',
    timeStyle: 'short',
  }).format(date)
}

const normalizeSearch = (value: string) =>
  value
    .normalize('NFD')
    .replace(/\p{Diacritic}/gu, '')
    .toLowerCase()

const getArticleDate = (article: LiveNewsArticle) =>
  article.publishedAt ? Date.parse(article.publishedAt) || 0 : 0

const matchesFilter = (article: LiveNewsArticle, filter: (typeof FILTERS)[number]) => {
  if (filter === 'Tous') {
    return true
  }

  if (filter === 'Vulnérabilités critiques') {
    return (
      article.severityLabel === 'Critique' ||
      article.tags.includes('CVE') ||
      article.tags.includes('Vulnérabilité') ||
      article.cves.some((cve) => cve.inKev || (cve.cvssScore ?? 0) >= 9)
    )
  }

  if (filter === 'EDR') {
    return [
      'EDR',
      'XDR',
      'Microsoft Defender',
      'SentinelOne',
      'CrowdStrike',
      'Bitdefender',
      'TEHTRIS',
    ].some((tag) => article.tags.includes(tag))
  }

  if (filter === 'PME') {
    return article.tags.includes('PME') || article.impactLabel.includes('PME')
  }

  if (filter === 'CVE') {
    return article.tags.includes('CVE') || article.cves.length > 0
  }

  return article.tags.includes(filter)
}

const getPmeSortScore = (article: LiveNewsArticle) =>
  article.relevanceScore +
  (article.tags.includes('PME') ? 10 : 0) +
  (article.impactLabel.includes('PME') ? 6 : 0) +
  severityRank[article.severityLabel]

export function RealtimeNewsPage({ onReturnWatch }: RealtimeNewsPageProps) {
  const [articles, setArticles] = useState<LiveNewsArticle[]>([])
  const [fetchedAt, setFetchedAt] = useState<string | null>(null)
  const [query, setQuery] = useState('EDR / cybersécurité PME')
  const [isLoadingNews, setIsLoadingNews] = useState(false)
  const [newsError, setNewsError] = useState<string | null>(null)
  const [activeFilter, setActiveFilter] = useState<(typeof FILTERS)[number]>('Tous')
  const [sortMode, setSortMode] = useState<SortMode>('recent')
  const [searchTerm, setSearchTerm] = useState('')
  const [viewMode, setViewMode] = useState<ViewMode>('articles')
  const newsRequestRef = useRef(0)

  const loadNews = useCallback(async () => {
    const requestId = newsRequestRef.current + 1
    newsRequestRef.current = requestId
    setIsLoadingNews(true)
    setNewsError(null)

    try {
      const response = await fetch('/api/news', { cache: 'no-store' })

      if (!response.ok) {
        throw new Error('Flux de veille indisponible pour le moment.')
      }

      const data = (await response.json()) as NewsResponse
      if (newsRequestRef.current !== requestId) {
        return
      }

      setArticles(data.articles)
      setFetchedAt(data.fetchedAt)
      setQuery(data.query)
    } catch (error) {
      if (newsRequestRef.current === requestId) {
        setNewsError(
          error instanceof Error ? error.message : 'Impossible de mettre à jour le flux.',
        )
      }
    } finally {
      if (newsRequestRef.current === requestId) {
        setIsLoadingNews(false)
      }
    }
  }, [])

  useEffect(() => {
    const initialLoadId = window.setTimeout(() => {
      void loadNews()
    }, 0)

    const intervalId = window.setInterval(() => {
      void loadNews()
    }, AUTO_REFRESH_INTERVAL_MS)

    return () => {
      window.clearTimeout(initialLoadId)
      window.clearInterval(intervalId)
    }
  }, [loadNews])

  const stats = useMemo(() => {
    const sourceCount = new Set(articles.map((article) => article.source)).size
    const criticalCount = articles.filter((article) => article.severityLabel === 'Critique').length
    const cveCount = articles.reduce((count, article) => count + article.cves.length, 0)

    return [
      { label: 'Articles récents', value: articles.length.toString() },
      { label: 'Sources surveillées', value: sourceCount.toString() },
      { label: 'Alertes critiques', value: criticalCount.toString() },
      { label: 'CVE détectées', value: cveCount.toString() },
      { label: 'Dernière mise à jour', value: fetchedAt ? formatDate(fetchedAt) : 'chargement' },
    ]
  }, [articles, fetchedAt])

  const threatOverview = useMemo(
    () => [
      {
        label: 'Ransomware',
        level: 'Élevé',
        count: articles.filter((article) => article.tags.includes('Ransomware')).length,
      },
      {
        label: 'Phishing',
        level: 'Très élevé',
        count: articles.filter((article) => article.tags.includes('Phishing')).length,
      },
      {
        label: 'Compromission M365',
        level: 'Élevé',
        count: articles.filter(
          (article) =>
            article.tags.includes('Microsoft 365') || article.tags.includes('Microsoft Defender'),
        ).length,
      },
      {
        label: 'Vulnérabilités CVE',
        level: 'Moyen',
        count: articles.filter(
          (article) => article.tags.includes('CVE') || article.tags.includes('Vulnérabilité'),
        ).length,
      },
      {
        label: 'EDR bypass',
        level: 'Moyen',
        count: articles.filter((article) =>
          normalizeSearch(`${article.title} ${article.summary}`).includes('edr bypass'),
        ).length,
      },
      {
        label: 'Exfiltration de données',
        level: 'Élevé',
        count: articles.filter((article) =>
          normalizeSearch(`${article.title} ${article.summary}`).includes('exfiltration'),
        ).length,
      },
    ],
    [articles],
  )

  const sourceGroups = useMemo(
    () =>
      SOURCE_CATEGORIES.map((category) => ({
        ...category,
        detected: [
          ...new Set(
            articles
              .filter((article) => article.sourceType === category.type)
              .map((article) => article.source),
          ),
        ].slice(0, 5),
      })),
    [articles],
  )

  const visibleArticles = useMemo(() => {
    const search = normalizeSearch(searchTerm.trim())

    return articles
      .filter((article) => matchesFilter(article, activeFilter))
      .filter((article) => {
        if (!search) {
          return true
        }

        return normalizeSearch(
          `${article.source} ${article.title} ${article.summary} ${article.tags.join(' ')}`,
        ).includes(search)
      })
      .sort((first, second) => {
        if (sortMode === 'critical') {
          const criticalDifference =
            severityRank[second.severityLabel] - severityRank[first.severityLabel]

          if (criticalDifference !== 0) {
            return criticalDifference
          }
        }

        if (sortMode === 'pme') {
          const pmeDifference = getPmeSortScore(second) - getPmeSortScore(first)

          if (pmeDifference !== 0) {
            return pmeDifference
          }
        }

        return getArticleDate(second) - getArticleDate(first)
      })
  }, [activeFilter, articles, searchTerm, sortMode])

  const topTags = useMemo(() => {
    const counts = articles.reduce<Map<string, number>>((accumulator, article) => {
      article.tags.forEach((tag) => accumulator.set(tag, (accumulator.get(tag) ?? 0) + 1))
      return accumulator
    }, new Map())

    return [...counts.entries()]
      .sort((first, second) => second[1] - first[1])
      .slice(0, 5)
      .map(([tag, count]) => `${tag} (${count})`)
  }, [articles])

  return (
    <main className="portfolio-shell news-shell news-shell--simple">
      <CyberBackground />
      <AsciiRainBackground variant="internal" />
      <div className="news-intel-layout">
        <header className="news-intel-header">
          <button className="dashboard-back" type="button" onClick={onReturnWatch}>
            Retour à la veille
          </button>

          <div className="news-intel-header__content">
            <p className="news-simple-kicker">TABLEAU DE BORD EDR / PME</p>
            <h1>Flux de veille automatisé</h1>
            <p>
              Outil d’aide à la veille cybersécurité pour repérer des articles récents, des CVE et
              des tendances liées aux EDR, aux ransomwares, au phishing et à Microsoft 365.
            </p>
          </div>

          <div className="news-simple-actions">
            <button
              className="news-refresh-button"
              type="button"
              onClick={() => void loadNews()}
              disabled={isLoadingNews}
            >
              {isLoadingNews ? 'Mise à jour...' : 'Mettre à jour le flux'}
            </button>
            <span className="news-live-badge" aria-live="polite">
              {isLoadingNews ? 'SCAN EN COURS' : 'PÉRIODIQUE'}
            </span>
            <span className="news-scan-time">
              Dernière mise à jour : {fetchedAt ? formatDate(fetchedAt) : 'chargement'}
            </span>
          </div>
        </header>

        <section className="news-method-note" aria-label="Rôle du flux de veille automatisé">
          <strong>Outil d’aide à la veille</strong>
          <p>
            Ce tableau de bord ne remplace pas ma veille personnelle. Il m’aide à repérer des
            tendances, des CVE et des actualités, mais les informations importantes sont ensuite
            vérifiées, sélectionnées et synthétisées dans mon journal de veille.
          </p>
        </section>

        <section className="news-kpi-grid" aria-label="Résumé du flux">
          {stats.map((stat, index) => (
            <div
              className="news-kpi-card"
              key={stat.label}
              style={{ '--news-delay': `${120 + index * 55}ms`, '--accent-x': '35%' } as NewsItemStyle}
            >
              <span>{stat.label}</span>
              <strong>{stat.value}</strong>
            </div>
          ))}
        </section>

        <section className="news-control-panel" aria-label="Filtres de veille">
          <div className="news-view-toggle" aria-label="Mode d’affichage">
            <button
              className={viewMode === 'articles' ? 'is-active' : ''}
              type="button"
              onClick={() => setViewMode('articles')}
            >
              Vue articles
            </button>
            <button
              className={viewMode === 'summary' ? 'is-active' : ''}
              type="button"
              onClick={() => setViewMode('summary')}
            >
              Vue synthèse
            </button>
          </div>

          <label className="news-search-field">
            <span>Recherche</span>
            <input
              type="search"
              value={searchTerm}
              onChange={(event) => setSearchTerm(event.target.value)}
              placeholder="Source, tag, menace, mot-clé"
            />
          </label>

          <label className="news-sort-field">
            <span>Trier par :</span>
            <select
              value={sortMode}
              onChange={(event) => setSortMode(event.target.value as SortMode)}
            >
              {SORT_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>

          <div className="news-filter-bar" aria-label="Filtres par catégorie">
            {FILTERS.map((filter) => (
              <button
                className={activeFilter === filter ? 'is-active' : ''}
                key={filter}
                type="button"
                onClick={() => setActiveFilter(filter)}
              >
                {filter}
              </button>
            ))}
          </div>
        </section>

        <section className="news-meta-strip" aria-live="polite">
          <span>{visibleArticles.length} articles affichés</span>
          <span>{query}</span>
        </section>

        {newsError ? <p className="news-simple-error">[!] {newsError}</p> : null}

        <div className="news-intel-grid">
          <aside className="news-intel-sidebar" aria-label="Panneaux de veille">
            <section className="news-side-panel">
              <h2>Menaces surveillées</h2>
              <div className="news-threat-list">
                {threatOverview.map((threat) => (
                  <div className="news-threat-row" key={threat.label}>
                    <span>{threat.label}</span>
                    <strong>{threat.level}</strong>
                    <em>{threat.count}</em>
                  </div>
                ))}
              </div>
            </section>

            <section className="news-side-panel">
              <h2>Sources surveillées</h2>
              <div className="news-source-groups">
                {sourceGroups.map((group) => (
                  <div key={group.label}>
                    <strong>{group.label}</strong>
                    <p>{group.sources.join(' · ')}</p>
                    {group.detected.length > 0 ? <span>Détectées : {group.detected.join(' · ')}</span> : null}
                  </div>
                ))}
              </div>
            </section>
          </aside>

          {viewMode === 'summary' ? (
            <section className="news-synthesis-panel">
              <p className="news-simple-kicker">Synthèse du flux de veille</p>
              <h2>Résumé des tendances récentes</h2>
              <p>
                Tendances principales détectées :{' '}
                {topTags.length > 0 ? topTags.join(' · ') : 'chargement en cours'}.
              </p>
              <p>
                Menaces les plus présentes : ransomware, phishing, compromission Microsoft 365,
                vulnérabilités critiques et contournement EDR selon les signaux du flux.
              </p>
              <p>
                Solutions EDR mentionnées : Microsoft Defender, SentinelOne, CrowdStrike,
                Bitdefender, TEHTRIS et HarfangLab lorsque les sources les citent.
              </p>
              <p>
                Risques pour une PME : arrêt d’activité, compromission de comptes, retard de
                correctifs, exfiltration de données et manque de supervision des postes.
              </p>
              <div className="news-synthesis-actions">
                <span>
                  Recommandation personnelle pour Bravestar : renforcer Microsoft 365, imposer la
                  MFA, maintenir les postes à jour, superviser les endpoints et formaliser une
                  procédure de réponse à incident.
                </span>
                <span>Priorité : traiter les alertes critiques et les CVE exploitées.</span>
              </div>
            </section>
          ) : (
            <section className="news-article-list" aria-label="Articles de veille analysés">
              {visibleArticles.length === 0 && !isLoadingNews ? (
                <p className="news-simple-empty">
                  Aucun article récent ne correspond au filtre ou à la recherche actuelle.
                </p>
              ) : null}

              {visibleArticles.map((article, index) => (
                <article
                  className={`news-analysis-card news-analysis-card--${article.severityLabel.toLowerCase()}`}
                  key={article.id}
                  style={
                    {
                      '--news-delay': `${120 + index * 38}ms`,
                      '--accent-x': `${12 + (index % 6) * 14}%`,
                    } as NewsItemStyle
                  }
                >
                  <div className="news-card-head">
                    <span className="news-simple-item__source">{article.source}</span>
                    <span className="news-source-type">Type de source : {article.sourceType}</span>
                  </div>

                  <h2>{article.title}</h2>
                  <p className="news-card-summary">{article.summary}</p>

                  <div className="news-score-row">
                    <span>Pertinence : {article.relevanceLabel}</span>
                    <span>Criticité : {article.severityLabel}</span>
                    <span>Impact PME : {article.impactPmeLevel}</span>
                  </div>

                  <div className="news-impact-box">
                    <strong>Impact PME :</strong>
                    <p>{article.impactPme}</p>
                  </div>

                  <div className="news-action-box">
                    <strong>Action recommandée :</strong>
                    <p>{article.actionRecommended}</p>
                  </div>

                  <div className="news-tag-row">
                    <span>Tags :</span>
                    {article.tags.map((tag) => (
                      <em key={tag}>{tag}</em>
                    ))}
                  </div>

                  {article.cves.length > 0 ? (
                    <div className="news-cve-panel">
                      {article.cves.map((cve) => (
                        <div key={cve.id}>
                          <strong>{cve.id}</strong>
                          <span>CVSS : {cve.cvssScore ?? 'Non disponible'}</span>
                          <span>CISA KEV : {cve.inKev ? 'Oui' : 'Non'}</span>
                          <span>Produit concerné : {cve.affectedProduct}</span>
                          <p>{cve.action}</p>
                        </div>
                      ))}
                    </div>
                  ) : null}

                  {article.mitreTactics.length > 0 ? (
                    <div className="news-mitre-row">
                      <span>MITRE ATT&CK :</span>
                      {article.mitreTactics.map((tactic) => (
                        <em key={tactic}>{tactic}</em>
                      ))}
                    </div>
                  ) : null}

                  <footer className="news-card-footer">
                    <time dateTime={article.publishedAt ?? undefined}>
                      {formatDate(article.publishedAt)}
                    </time>
                    <a href={article.url} target="_blank" rel="noreferrer">
                      Lire l’article →
                    </a>
                  </footer>
                </article>
              ))}
            </section>
          )}
        </div>
      </div>
    </main>
  )
}
