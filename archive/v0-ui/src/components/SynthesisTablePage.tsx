import { useCallback, useRef } from 'react'
import { AsciiRainBackground } from './AsciiRainBackground'
import { CyberBackground } from './CyberBackground'
import { SynthesisFishBackdrop } from './SynthesisFishBackdrop'

type SynthesisTablePageProps = {
  onReturnDashboard: () => void
}

const SYNTHESIS_TABLE_FILE = 'Elias Lotfi- Tableau de synthèse Épreuve E5.pdf'
const SYNTHESIS_TABLE_URL = encodeURI(`/${SYNTHESIS_TABLE_FILE}`)
const SYNTHESIS_TABLE_VIEWER_URL = `${SYNTHESIS_TABLE_URL}#toolbar=1&navpanes=0&scrollbar=1`
const SYNTHESIS_TABLE_FULLSCREEN_HASH = '#tableau-synthese-plein-ecran'

export function SynthesisTablePage({ onReturnDashboard }: SynthesisTablePageProps) {
  const viewerRef = useRef<HTMLElement | null>(null)

  const handleFullscreen = useCallback(() => {
    const viewer = viewerRef.current

    if (!viewer?.requestFullscreen) {
      window.open(SYNTHESIS_TABLE_URL, '_blank', 'noopener,noreferrer')
      return
    }

    void viewer.requestFullscreen()
  }, [])

  return (
    <main className="portfolio-shell synthesis-shell">
      <CyberBackground />
      <AsciiRainBackground variant="compact" />
      <div className="synthesis-layout">
        <header className="synthesis-header">
          <button className="dashboard-back" type="button" onClick={onReturnDashboard}>
            Retour au dashboard
          </button>
          <div className="synthesis-header__title-group">
            <h1>Tableau de synthèse</h1>
            <p>Compétences BTS SIO</p>
          </div>
        </header>

        <div className="synthesis-stage">
          <SynthesisFishBackdrop />
          <section ref={viewerRef} className="synthesis-viewer" aria-label="Tableau de synthèse">
            <a
              className="synthesis-viewer__open"
              href={SYNTHESIS_TABLE_FULLSCREEN_HASH}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="Ouvrir le tableau de synthèse en plein écran dans une nouvelle page"
            >
              Ouvrir en plein écran
            </a>
            <iframe
              className="synthesis-viewer__pdf"
              src={SYNTHESIS_TABLE_VIEWER_URL}
              title="Visionneuse PDF du tableau de synthèse"
            />
          </section>
        </div>

        <div className="synthesis-actions">
          <button className="synthesis-fullscreen" type="button" onClick={handleFullscreen}>
            Plein écran
          </button>
          <a
            className="synthesis-download"
            href={SYNTHESIS_TABLE_URL}
            download={SYNTHESIS_TABLE_FILE}
          >
            Télécharger le tableau de synthèse
          </a>
        </div>
      </div>
    </main>
  )
}

type SynthesisTableFullscreenPageProps = {
  onReturnSynthesisTable: () => void
}

export function SynthesisTableFullscreenPage({
  onReturnSynthesisTable,
}: SynthesisTableFullscreenPageProps) {
  return (
    <main className="synthesis-fullpage" aria-label="Tableau de synthèse en plein écran">
      <div className="synthesis-fullpage__bar">
        <button className="synthesis-fullpage__back" type="button" onClick={onReturnSynthesisTable}>
          Retour au tableau
        </button>
        <a
          className="synthesis-fullpage__download"
          href={SYNTHESIS_TABLE_URL}
          download={SYNTHESIS_TABLE_FILE}
        >
          Télécharger
        </a>
      </div>
      <iframe
        className="synthesis-fullpage__pdf"
        src={SYNTHESIS_TABLE_VIEWER_URL}
        title="Visionneuse plein écran du tableau de synthèse"
      />
    </main>
  )
}
