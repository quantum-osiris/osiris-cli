import { fetchRealtimeNews } from './_newsCore.js'

export default async function handler(_request, response) {
  response.setHeader('Cache-Control', 'no-store')

  try {
    response.status(200).json(await fetchRealtimeNews())
  } catch (error) {
    response.status(500).json({
      error: error instanceof Error ? error.message : 'Impossible de récupérer les actualités',
    })
  }
}
