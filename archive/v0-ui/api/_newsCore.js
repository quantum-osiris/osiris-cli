const BING_NEWS_QUERIES = [
  'EDR endpoint detection response ransomware cybersecurity SMB',
  '"endpoint detection and response" EDR XDR ransomware cybersecurity',
  '"Microsoft Defender for Endpoint" SentinelOne CrowdStrike Bitdefender TEHTRIS EDR',
  'EDR endpoint security SMB MSSP',
  'cybersécurité PME EDR rançongiciel hameçonnage',
  'Microsoft 365 phishing ransomware PME cybersécurité',
  'HarfangLab TEHTRIS EDR PME cybersécurité',
  'CrowdStrike Falcon SentinelOne Singularity EDR ransomware',
  '"Endpoint Detection and Response" PME cybersécurité',
  '"EDR" "PME" cybersécurité',
  '"EDR" "MSSP" cybersécurité',
  '"managed detection and response" EDR PME',
  '"MDR" "EDR" ransomware cybersecurity',
  '"EDR bypass" ransomware endpoint',
  '"Microsoft Defender for Endpoint" ransomware phishing',
  '"SentinelOne" ransomware endpoint detection',
  '"CrowdStrike Falcon" ransomware endpoint security',
  '"Bitdefender GravityZone" EDR ransomware',
  '"TEHTRIS" "EDR" cybersécurité',
  '"HarfangLab" "EDR" cybersécurité',
  'cyberattaque PME ransomware phishing Microsoft 365',
]

const GOOGLE_NEWS_QUERIES = [
  'EDR endpoint detection response ransomware PME',
  'EDR cybersécurité PME rançongiciel MSSP',
  'Microsoft Defender for Endpoint SentinelOne CrowdStrike EDR',
  'Bitdefender GravityZone EDR XDR TEHTRIS HarfangLab',
  'NIS2 PME EDR cybersécurité',
  'phishing Microsoft 365 PME ransomware',
  '"Endpoint Detection and Response" PME cybersécurité',
  '"EDR" "PME" cybersécurité',
  '"EDR" "MSSP" cybersécurité',
  '"MDR" "EDR" ransomware cybersecurity',
  '"EDR bypass" ransomware endpoint',
  '"Microsoft Defender for Endpoint" ransomware phishing',
  '"SentinelOne" ransomware endpoint detection',
  '"CrowdStrike Falcon" ransomware endpoint security',
  '"Bitdefender GravityZone" EDR ransomware',
  '"TEHTRIS" "EDR" cybersécurité',
  '"HarfangLab" "EDR" cybersécurité',
  'cyberattaque PME ransomware phishing Microsoft 365',
]

const DIRECT_RSS_FEEDS = [
  'https://www.bleepingcomputer.com/feed/',
  'https://feeds.feedburner.com/TheHackersNews',
  'https://www.helpnetsecurity.com/feed/',
  'https://www.securityweek.com/feed/',
  'https://www.cybersecuritydive.com/feeds/news/',
  'https://www.cert.ssi.gouv.fr/feed/',
  'https://www.microsoft.com/en-us/security/blog/feed/',
  'https://www.crowdstrike.com/en-us/blog/feed/',
  'https://www.sentinelone.com/blog/rss/',
  'https://businessinsights.bitdefender.com/rss.xml',
]

const CISA_KEV_URL =
  'https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json'

const MAX_ARTICLE_AGE_DAYS = 90
const MAX_ARTICLES = 48

const PRIMARY_RELEVANCE_KEYWORDS = [
  'edr',
  'xdr',
  'endpoint',
  'endpoint security',
  'endpoint detection',
  'endpoint response',
  'microsoft defender',
  'defender for endpoint',
  'sentinelone',
  'crowdstrike',
  'falcon',
  'bitdefender',
  'gravityzone',
  'tehtris',
  'harfanglab',
  'ransomware',
  'rançongiciel',
  'phishing',
  'hameçonnage',
  'malware',
  'microsoft 365',
  'incident response',
  'threat detection',
  'mdr',
  'managed detection',
  'mssp',
  'nis2',
  'cve',
  'vulnerability',
  'vulnérabilité',
]

const CYBER_CONTEXT_KEYWORDS = ['cybersecurity', 'cybersécurité', 'security', 'sécurité']

const SMALL_ORGANIZATION_KEYWORDS = ['pme', 'smb', 'sme', 'msp', 'mssp', 'nis2']

const TAG_RULES = [
  { label: 'EDR', keywords: ['edr', 'endpoint detection', 'endpoint response'] },
  { label: 'XDR', keywords: ['xdr', 'extended detection'] },
  { label: 'Ransomware', keywords: ['ransomware', 'rançongiciel', 'ransom'] },
  { label: 'Phishing', keywords: ['phishing', 'hameçonnage', 'social engineering'] },
  { label: 'Microsoft Defender', keywords: ['microsoft defender', 'defender for endpoint'] },
  { label: 'Microsoft 365', keywords: ['microsoft 365', 'office 365', 'm365'] },
  { label: 'SentinelOne', keywords: ['sentinelone', 'singularity'] },
  { label: 'CrowdStrike', keywords: ['crowdstrike', 'falcon'] },
  { label: 'Bitdefender', keywords: ['bitdefender', 'gravityzone'] },
  { label: 'TEHTRIS', keywords: ['tehtris'] },
  { label: 'HarfangLab', keywords: ['harfanglab'] },
  { label: 'PME', keywords: ['pme', 'smb', 'sme', 'msp', 'mssp'] },
  { label: 'CVE', keywords: ['cve-'] },
  { label: 'Vulnérabilité', keywords: ['vulnerability', 'vulnérabilité', 'vulnerabilities', 'exploit'] },
  { label: 'NIS2', keywords: ['nis2'] },
]

const OFFICIAL_SOURCE_KEYWORDS = ['cert.ssi.gouv.fr', 'anssi', 'cisa', 'nvd', 'microsoft security']
const VENDOR_SOURCE_KEYWORDS = [
  'microsoft',
  'crowdstrike',
  'sentinelone',
  'bitdefender',
  'tehtris',
  'harfanglab',
  'acronis',
  'kaspersky',
  'eset',
  'sophos',
  'fortinet',
]

const PRESS_SOURCE_KEYWORDS = [
  'bleepingcomputer',
  'the hacker news',
  'help net security',
  'securityweek',
  'cybersecuritydive',
  'lemagit',
  'zataz',
]

const BLOG_SOURCE_KEYWORDS = [
  'blog',
  'techrepublic',
  'clubic',
  'silicon',
  'it social',
  'itforbusiness',
  'solutions-numeriques',
  'le monde informatique',
  'informatique',
]

const decodeEntities = (value = '') =>
  value
    .replace(/<!\[CDATA\[([\s\S]*?)]]>/g, '$1')
    .replace(/&amp;/g, '&')
    .replace(/&nbsp;/g, ' ')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&apos;/g, "'")
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&#x([a-fA-F0-9]+);/g, (_, code) => String.fromCharCode(Number.parseInt(code, 16)))
    .replace(/&#(\d+);/g, (_, code) => String.fromCharCode(Number(code)))

const stripHtml = (value = '') =>
  value
    .replace(/<script[\s\S]*?<\/script>/gi, ' ')
    .replace(/<style[\s\S]*?<\/style>/gi, ' ')
    .replace(/<[^>]+>/g, ' ')

const stripText = (value = '') =>
  decodeEntities(stripHtml(value))
    .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '$1')
    .replace(/!\[([^\]]*)\]\(([^)]+)\)/g, '')
    .replace(/[#*_`>]/g, '')
    .replace(/\]\]\s*$/g, '')
    .replace(/\sMore\s*→[\s\S]*$/i, '')
    .replace(/\s+/g, ' ')
    .trim()

const stripMarkdown = stripText

const stripTitleSource = (title) => title.replace(/\s[-–—]\s[^-–—]{2,70}$/u, '').trim()

const normalizeText = (value = '') =>
  stripText(value)
    .normalize('NFD')
    .replace(/\p{Diacritic}/gu, '')
    .toLowerCase()

const escapeRegex = (value) => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')

const containsKeyword = (content, keyword) => {
  const normalizedKeyword = normalizeText(keyword)

  if (normalizedKeyword.length <= 4) {
    return new RegExp(`(^|[^a-z0-9])${escapeRegex(normalizedKeyword)}([^a-z0-9]|$)`).test(
      content,
    )
  }

  return content.includes(normalizedKeyword)
}

const truncateText = (value, maxLength = 210) => {
  const cleanValue = stripText(value)
  if (cleanValue.length <= maxLength) {
    return cleanValue
  }

  const truncated = cleanValue.slice(0, maxLength)
  return `${truncated.slice(0, Math.max(0, truncated.lastIndexOf(' '))).trim()}...`
}

const readerUrlForBingQuery = (query) =>
  `https://r.jina.ai/http://www.bing.com/news/search?q=${encodeURIComponent(
    query,
  )}&format=rss&setlang=fr-FR&mkt=fr-FR`

const googleNewsUrlForQuery = (query) =>
  `https://news.google.com/rss/search?q=${encodeURIComponent(query)}&hl=fr&gl=FR&ceid=FR:fr`

const readerUrlForArticle = (url) => `https://r.jina.ai/http://${url.replace(/^https?:\/\//, '')}`

const decodeBingUrl = (url) => {
  try {
    const parsed = new URL(url)
    const originalUrl = parsed.searchParams.get('url')
    return originalUrl ? decodeURIComponent(originalUrl) : url
  } catch {
    return url
  }
}

const getDomain = (url) => {
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return 'source externe'
  }
}

const parseDate = (value) => {
  if (!value) {
    return null
  }

  const parsedDate = new Date(stripText(value))
  return Number.isNaN(parsedDate.getTime()) ? null : parsedDate.toISOString()
}

const isFreshEnough = (article) => {
  if (!article.publishedAt) {
    return true
  }

  const publishedAt = Date.parse(article.publishedAt)
  if (Number.isNaN(publishedAt)) {
    return true
  }

  return Date.now() - publishedAt <= MAX_ARTICLE_AGE_DAYS * 24 * 60 * 60 * 1000
}

const getRelevanceScore = (article) => {
  const content = normalizeText(`${article.title} ${article.excerpt} ${article.source}`)
  const primaryMatches = PRIMARY_RELEVANCE_KEYWORDS.filter((keyword) =>
    containsKeyword(content, keyword),
  ).length
  const cyberContextMatches = CYBER_CONTEXT_KEYWORDS.filter((keyword) =>
    containsKeyword(content, keyword),
  ).length
  const smallOrganizationMatches = SMALL_ORGANIZATION_KEYWORDS.filter((keyword) =>
    containsKeyword(content, keyword),
  ).length

  return primaryMatches * 4 + cyberContextMatches + smallOrganizationMatches * 2
}

const isRelevant = (article) => getRelevanceScore(article) >= 4

const extractTag = (xml, tag) => {
  const escapedTag = tag.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const match = xml.match(new RegExp(`<${escapedTag}(?:\\s[^>]*)?>([\\s\\S]*?)<\\/${escapedTag}>`, 'i'))
  return match?.[1] ?? ''
}

const parseRssFeed = (xml) => {
  const articles = []
  const itemBlocks = xml.match(/<item\b[\s\S]*?<\/item>/gi) ?? []

  for (const item of itemBlocks) {
    const rawLink = decodeEntities(extractTag(item, 'link')).trim()
    const rawTitle = extractTag(item, 'title')
    const rawDescription = extractTag(item, 'description') || extractTag(item, 'content:encoded')
    const source = stripText(extractTag(item, 'source')) || getDomain(rawLink)
    const title = stripTitleSource(stripText(rawTitle))
    const excerpt = stripText(rawDescription)
    const publishedAt = parseDate(
      extractTag(item, 'pubDate') || extractTag(item, 'published') || extractTag(item, 'updated'),
    )

    if (!title || !rawLink || !excerpt) {
      continue
    }

    articles.push({
      id: encodeURIComponent(`${rawLink}-${title}`).slice(0, 140),
      title,
      url: rawLink,
      source,
      excerpt,
      publishedAt,
    })
  }

  return articles
}

const parseBingReaderMarkdown = (markdown) => {
  const articles = []
  const entryPattern = /### \[([^\]]+)]\(([^)]+)\)\s*\n\n([\s\S]*?)(?=\n### \[|$)/g
  const matches = markdown.matchAll(entryPattern)

  for (const match of matches) {
    const [, rawTitle, rawUrl, rawBody] = match
    const url = decodeBingUrl(decodeEntities(rawUrl))
    const lines = rawBody
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean)
      .filter((line) => !line.startsWith('[http'))

    const dateLine = lines.find((line) => /GMT$/.test(line))
    const excerpt = stripMarkdown(lines.filter((line) => line !== dateLine).join(' '))

    if (!rawTitle || !url || !excerpt) {
      continue
    }

    articles.push({
      id: encodeURIComponent(`${url}-${rawTitle}`).slice(0, 140),
      title: stripTitleSource(stripMarkdown(rawTitle)),
      url,
      source: getDomain(url),
      excerpt,
      publishedAt: parseDate(dateLine),
    })
  }

  return articles
}

const fetchText = async (url, accept = 'text/plain', timeoutMs = 12000) => {
  const controller = new AbortController()
  const timeoutId = setTimeout(() => controller.abort(), timeoutMs)

  try {
    const response = await fetch(url, {
      headers: { accept },
      signal: controller.signal,
    })

    if (!response.ok) {
      throw new Error(`Flux indisponible (${response.status})`)
    }

    return response.text()
  } finally {
    clearTimeout(timeoutId)
  }
}

const fetchJson = async (url, timeoutMs = 12000) => {
  const controller = new AbortController()
  const timeoutId = setTimeout(() => controller.abort(), timeoutMs)

  try {
    const response = await fetch(url, {
      headers: { accept: 'application/json' },
      signal: controller.signal,
    })

    if (!response.ok) {
      throw new Error(`JSON indisponible (${response.status})`)
    }

    return response.json()
  } finally {
    clearTimeout(timeoutId)
  }
}

const fetchBingNews = async () =>
  Promise.allSettled(
    BING_NEWS_QUERIES.map(async (query) =>
      parseBingReaderMarkdown(await fetchText(readerUrlForBingQuery(query))),
    ),
  )

const fetchGoogleNews = async () =>
  Promise.allSettled(
    GOOGLE_NEWS_QUERIES.map(async (query) =>
      parseRssFeed(
        await fetchText(
          googleNewsUrlForQuery(query),
          'application/rss+xml, application/xml, text/xml, text/plain',
        ),
      ),
    ),
  )

const fetchDirectFeeds = async () =>
  Promise.allSettled(
    DIRECT_RSS_FEEDS.map(async (feedUrl) =>
      parseRssFeed(
        await fetchText(feedUrl, 'application/rss+xml, application/xml, text/xml, text/plain'),
      ),
    ),
  )

const dedupeArticles = (articles) => {
  const seenUrls = new Set()
  const seenTitles = new Set()

  return articles.filter((article) => {
    const urlKey = article.url.toLowerCase()
    const titleKey = normalizeText(article.title).replace(/\s+/g, ' ')

    if (seenUrls.has(urlKey) || seenTitles.has(titleKey)) {
      return false
    }

    seenUrls.add(urlKey)
    seenTitles.add(titleKey)
    return true
  })
}

const extractCves = (article) => {
  const matches = `${article.title} ${article.excerpt}`.match(/CVE-\d{4}-\d{4,7}/gi) ?? []
  return [...new Set(matches.map((match) => match.toUpperCase()))]
}

const fetchKevCatalog = async () => {
  try {
    const data = await fetchJson(CISA_KEV_URL, 10000)
    const vulnerabilities = Array.isArray(data.vulnerabilities) ? data.vulnerabilities : []
    return new Map(vulnerabilities.map((item) => [item.cveID, item]))
  } catch {
    return new Map()
  }
}

const extractCvssMetric = (cve) => {
  const metricGroups = [
    cve.metrics?.cvssMetricV40,
    cve.metrics?.cvssMetricV31,
    cve.metrics?.cvssMetricV30,
    cve.metrics?.cvssMetricV2,
  ]

  for (const group of metricGroups) {
    const metric = Array.isArray(group) ? group[0] : null
    const score = metric?.cvssData?.baseScore
    if (typeof score === 'number') {
      return {
        score,
        severity: metric.cvssData?.baseSeverity ?? metric.baseSeverity ?? null,
      }
    }
  }

  return { score: null, severity: null }
}

const fetchNvdCve = async (cveId) => {
  try {
    const data = await fetchJson(
      `https://services.nvd.nist.gov/rest/json/cves/2.0?cveId=${encodeURIComponent(cveId)}`,
      10000,
    )
    const cve = data.vulnerabilities?.[0]?.cve
    if (!cve) {
      return null
    }

    const metric = extractCvssMetric(cve)
    return {
      id: cveId,
      cvssScore: metric.score,
      cvssSeverity: metric.severity,
    }
  } catch {
    return null
  }
}

const getCveAction = ({ cvssScore, inKev }) => {
  if (inKev) {
    return 'Patch prioritaire, surveillance renforcée et vérification de l’exposition.'
  }

  if (typeof cvssScore === 'number' && cvssScore >= 9) {
    return 'Mise à jour immédiate, isolation des systèmes exposés et supervision des IOC.'
  }

  if (typeof cvssScore === 'number' && cvssScore >= 7) {
    return 'Correctif rapide, contrôle des actifs exposés et surveillance EDR.'
  }

  return 'Surveillance, suivi éditeur et planification du correctif.'
}

const fetchCveDetails = async (cveIds) => {
  if (cveIds.length === 0) {
    return new Map()
  }

  const kevCatalog = await fetchKevCatalog()
  const nvdResults = await Promise.all(cveIds.slice(0, 10).map((cveId) => fetchNvdCve(cveId)))
  const nvdMap = new Map(nvdResults.filter(Boolean).map((detail) => [detail.id, detail]))

  return new Map(
    cveIds.map((cveId) => {
      const nvdDetail = nvdMap.get(cveId) ?? { id: cveId, cvssScore: null, cvssSeverity: null }
      const inKev = kevCatalog.has(cveId)
      const detail = {
        ...nvdDetail,
        inKev,
        action: getCveAction({ ...nvdDetail, inKev }),
      }

      return [cveId, detail]
    }),
  )
}

const getTags = (article, cves) => {
  const content = normalizeText(`${article.title} ${article.excerpt} ${article.source}`)
  const tags = TAG_RULES.filter((rule) =>
    rule.keywords.some((keyword) => containsKeyword(content, keyword)),
  ).map((rule) => rule.label)

  if (cves.length > 0 && !tags.includes('CVE')) {
    tags.push('CVE')
  }

  if (cves.length > 0 && !tags.includes('Vulnérabilité')) {
    tags.push('Vulnérabilité')
  }

  if (!tags.includes('PME')) {
    tags.push('PME')
  }

  const uniqueTags = [...new Set(tags)]
  return [...uniqueTags.filter((tag) => tag !== 'PME').slice(0, 8), 'PME']
}

const getRelevanceLabel = (score) => {
  if (score >= 18) {
    return 'Élevée'
  }

  if (score >= 10) {
    return 'Bonne'
  }

  return 'Ciblée'
}

const getSeverityLabel = (article, tags, cves) => {
  const maxCvss = Math.max(...cves.map((cve) => cve.cvssScore ?? 0), 0)
  const content = normalizeText(`${article.title} ${article.excerpt}`)

  if (cves.some((cve) => cve.inKev) || maxCvss >= 9 || content.includes('edr bypass')) {
    return 'Critique'
  }

  if (tags.includes('Ransomware') || tags.includes('CVE') || maxCvss >= 7) {
    return 'Élevé'
  }

  if (tags.includes('Phishing') || tags.includes('Microsoft 365') || tags.includes('EDR')) {
    return 'Moyen'
  }

  return 'Faible'
}

const getPmeImpact = (tags, cves) => {
  if (cves.some((cve) => cve.inKev) || tags.includes('CVE') || tags.includes('Vulnérabilité')) {
    return {
      level: cves.some((cve) => cve.inKev || (cve.cvssScore ?? 0) >= 9) ? 'Élevé' : 'Moyen',
      label: 'PME / Patch management',
      text: 'Une PME doit vérifier l’exposition des postes et serveurs, appliquer les correctifs et surveiller les signes d’exploitation.',
    }
  }

  if (tags.includes('Ransomware')) {
    return {
      level: 'Élevé',
      label: 'PME / Continuité d’activité',
      text: 'Le risque principal est l’arrêt d’activité : sauvegardes, segmentation, EDR et procédure de réponse sont prioritaires.',
    }
  }

  if (tags.includes('Phishing') || tags.includes('Microsoft 365')) {
    return {
      level: 'Élevé',
      label: 'PME / Identités Microsoft 365',
      text: 'La priorité est de réduire la compromission de comptes avec MFA, supervision des connexions et sensibilisation utilisateurs.',
    }
  }

  if (tags.includes('EDR') || tags.includes('XDR')) {
    return {
      level: 'Moyen',
      label: 'PME / Sécurité poste client',
      text: 'Cette actualité aide à améliorer la surveillance des endpoints et à choisir une protection adaptée aux ressources d’une PME.',
    }
  }

  return {
    level: 'Faible',
    label: 'PME / Gouvernance sécurité',
    text: 'L’actualité donne un signal utile pour prioriser la veille, les mises à jour et les contrôles de sécurité essentiels.',
  }
}

const getRecommendedAction = (tags, cves) => {
  if (cves.length > 0) {
    return cves[0].action
  }

  if (tags.includes('Ransomware')) {
    return 'Vérifier les sauvegardes, l’EDR, la segmentation réseau et le plan de réponse à incident.'
  }

  if (tags.includes('Phishing') || tags.includes('Microsoft 365')) {
    return 'Renforcer la MFA, contrôler les connexions suspectes et sensibiliser les utilisateurs.'
  }

  if (tags.includes('EDR') || tags.includes('XDR')) {
    return 'Comparer la couverture endpoint, vérifier les alertes EDR et documenter les écarts.'
  }

  if (tags.includes('NIS2')) {
    return 'Mettre à jour les procédures de sécurité et suivre les exigences de conformité.'
  }

  return 'Surveiller la source, qualifier le risque et documenter l’impact potentiel.'
}

const getAffectedProduct = (article, tags) => {
  const sourceAndTitle = normalizeText(`${article.source} ${article.title} ${article.excerpt}`)
  const knownProducts = [
    ['Microsoft Defender', 'Microsoft Defender for Endpoint'],
    ['Microsoft 365', 'Microsoft 365'],
    ['SentinelOne', 'SentinelOne Singularity'],
    ['CrowdStrike', 'CrowdStrike Falcon'],
    ['Bitdefender', 'Bitdefender GravityZone'],
    ['TEHTRIS', 'TEHTRIS EDR'],
    ['HarfangLab', 'HarfangLab EDR'],
  ]

  const product = knownProducts.find(([tag, keyword]) => {
    return tags.includes(tag) || containsKeyword(sourceAndTitle, keyword)
  })

  if (product) {
    return product[1]
  }

  if (tags.includes('EDR')) {
    return 'Endpoint / poste client'
  }

  return 'Produit à confirmer dans la source'
}

const getMitreTactics = (article, tags) => {
  const content = normalizeText(`${article.title} ${article.excerpt}`)
  const tactics = []

  if (tags.includes('Phishing') || content.includes('initial access') || content.includes('social engineering')) {
    tactics.push('Initial Access')
  }

  if (content.includes('credential') || content.includes('identit') || tags.includes('Microsoft 365')) {
    tactics.push('Credential Access')
  }

  if (content.includes('lateral') || content.includes('active directory') || content.includes('network')) {
    tactics.push('Lateral Movement')
  }

  if (content.includes('edr bypass') || content.includes('defense evasion') || content.includes('stealth')) {
    tactics.push('Defense Evasion')
  }

  if (tags.includes('Ransomware')) {
    tactics.push('Impact')
  }

  return [...new Set(tactics)].slice(0, 4)
}

const getSourceType = (article) => {
  const content = normalizeText(`${article.source} ${article.url}`)

  if (OFFICIAL_SOURCE_KEYWORDS.some((keyword) => containsKeyword(content, keyword))) {
    return 'Officiel'
  }

  if (VENDOR_SOURCE_KEYWORDS.some((keyword) => containsKeyword(content, keyword))) {
    return 'Éditeur'
  }

  if (PRESS_SOURCE_KEYWORDS.some((keyword) => containsKeyword(content, keyword))) {
    return 'Presse cyber'
  }

  if (BLOG_SOURCE_KEYWORDS.some((keyword) => containsKeyword(content, keyword))) {
    return 'Blog technique'
  }

  return 'Presse cyber'
}

const enrichArticles = async (articles) => {
  const articleCves = new Map(articles.map((article) => [article.id, extractCves(article)]))
  const uniqueCves = [...new Set([...articleCves.values()].flat())]
  const cveDetails = await fetchCveDetails(uniqueCves)

  return articles.map((article) => {
    const baseCves = (articleCves.get(article.id) ?? [])
      .map((cveId) => cveDetails.get(cveId))
      .filter(Boolean)
    const tags = getTags(article, baseCves)
    const cves = baseCves.map((cve) => ({
      ...cve,
      affectedProduct: getAffectedProduct(article, tags),
    }))
    const relevanceScore = getRelevanceScore(article)
    const pmeImpact = getPmeImpact(tags, cves)

    return {
      ...article,
      summary: truncateText(article.excerpt),
      tags,
      relevanceScore,
      relevanceLabel: getRelevanceLabel(relevanceScore),
      impactLabel: pmeImpact.label,
      impactPmeLevel: pmeImpact.level,
      impactPme: pmeImpact.text,
      severityLabel: getSeverityLabel(article, tags, cves),
      actionRecommended: getRecommendedAction(tags, cves),
      cves,
      mitreTactics: getMitreTactics(article, tags),
      sourceType: getSourceType(article),
    }
  })
}

export const fetchRealtimeNews = async () => {
  const responseGroups = await Promise.all([fetchBingNews(), fetchGoogleNews(), fetchDirectFeeds()])

  const articles = responseGroups
    .flat()
    .flatMap((result) => (result.status === 'fulfilled' ? result.value : []))
    .filter(isRelevant)
    .filter(isFreshEnough)
    .sort((first, second) => {
      const firstDate = first.publishedAt ? Date.parse(first.publishedAt) : 0
      const secondDate = second.publishedAt ? Date.parse(second.publishedAt) : 0
      const dateDifference = secondDate - firstDate

      if (dateDifference !== 0) {
        return dateDifference
      }

      return getRelevanceScore(second) - getRelevanceScore(first)
    })

  const dedupedArticles = dedupeArticles(articles).slice(0, MAX_ARTICLES)
  const enrichedArticles = await enrichArticles(dedupedArticles)

  return {
    articles: enrichedArticles,
    fetchedAt: new Date().toISOString(),
    query:
      'EDR, XDR, ransomware, phishing, Microsoft Defender, SentinelOne, CrowdStrike, Bitdefender, TEHTRIS, HarfangLab, MSSP, PME',
  }
}

export const fetchArticlePreview = async (url) => {
  if (!url || !/^https?:\/\//.test(url)) {
    throw new Error('URL d’article invalide')
  }

  const markdown = await fetchText(readerUrlForArticle(url))
  const title = stripMarkdown(markdown.match(/^Title:\s*(.+)$/m)?.[1] ?? 'Article sélectionné')
  const body = markdown.split('Markdown Content:').at(1) ?? markdown
  const paragraphs = body
    .split('\n')
    .map(stripMarkdown)
    .filter((line) => line.length > 80)
    .slice(0, 6)

  return {
    title,
    url,
    source: getDomain(url),
    fetchedAt: new Date().toISOString(),
    content:
      paragraphs.join('\n\n').slice(0, 2200) ||
      'Aperçu indisponible pour cet article. Utilise le bouton de lecture pour ouvrir la source originale.',
  }
}
