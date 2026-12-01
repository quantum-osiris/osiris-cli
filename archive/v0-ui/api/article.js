import { fetchArticlePreview } from './_newsCore.js'

export default async function handler(request, response) {
  response.setHeader('Cache-Control', 'no-store')

  try {
    const url = typeof request.query?.url === 'string' ? request.query.url : ''
    response.status(200).json(await fetchArticlePreview(url))
  } catch (error) {
    response.status(500).json({
      error: error instanceof Error ? error.message : 'Impossible de récupérer l’article',
    })
  }
}
