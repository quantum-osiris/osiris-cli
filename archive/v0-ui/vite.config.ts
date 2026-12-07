import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { fetchArticlePreview, fetchRealtimeNews } from './api/_newsCore.js'

const sendJson = (response: import('node:http').ServerResponse, statusCode: number, data: unknown) => {
  response.statusCode = statusCode
  response.setHeader('Content-Type', 'application/json; charset=utf-8')
  response.setHeader('Cache-Control', 'no-store')
  response.end(JSON.stringify(data))
}

const localNewsApi = () => ({
  name: 'local-news-api',
  configureServer(server: import('vite').ViteDevServer) {
    server.middlewares.use('/api/news', async (_request, response) => {
      try {
        sendJson(response, 200, await fetchRealtimeNews())
      } catch (error) {
        sendJson(response, 500, {
          error: error instanceof Error ? error.message : 'Impossible de récupérer les actualités',
        })
      }
    })

    server.middlewares.use('/api/article', async (request, response) => {
      try {
        const requestUrl = new URL(request.url ?? '', 'http://localhost')
        sendJson(response, 200, await fetchArticlePreview(requestUrl.searchParams.get('url') ?? ''))
      } catch (error) {
        sendJson(response, 500, {
          error: error instanceof Error ? error.message : 'Impossible de récupérer l’article',
        })
      }
    })
  },
})

// Leading dot matches any subdomain, so every Vercel Sandbox preview host is accepted.
const allowedHosts = ['.vercel.run']

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), localNewsApi()],
  server: { allowedHosts },
  preview: { allowedHosts },
})
