import { useEffect, useState } from 'react'
import { ContactPage } from './components/ContactPage'
import { DashboardPage } from './components/DashboardPage'
import { LandingPage } from './components/LandingPage'
import { ProjectsPage } from './components/ProjectsPage'
import { RealtimeNewsPage } from './components/RealtimeNewsPage'
import { SkillsPage } from './components/SkillsPage'
import { SynthesisTableFullscreenPage, SynthesisTablePage } from './components/SynthesisTablePage'
import { TechnologyWatchPage } from './components/TechnologyWatchPage'
import './App.css'
import './dashboard-motion.css'

const DASHBOARD_HASH = '#dashboard'
const CONTACT_HASH = '#contact'
const PROJECTS_HASH = '#projets'
const REALTIME_NEWS_HASH = '#actualites-edr'
const SKILLS_HASH = '#competences'
const SYNTHESIS_TABLE_FULLSCREEN_HASH = '#tableau-synthese-plein-ecran'
const SYNTHESIS_TABLE_HASH = '#tableau-synthese'
const WATCH_HASH = '#veille-technologique'
type PortfolioView =
  | 'terminal'
  | 'contact'
  | 'dashboard'
  | 'projects'
  | 'realtime-news'
  | 'skills'
  | 'synthesis-fullscreen'
  | 'synthesis-table'
  | 'watch'

const getViewFromHash = (): PortfolioView => {
  if (window.location.hash === DASHBOARD_HASH) {
    return 'dashboard'
  }

  if (window.location.hash === CONTACT_HASH) {
    return 'contact'
  }

  if (window.location.hash === SYNTHESIS_TABLE_HASH) {
    return 'synthesis-table'
  }

  if (window.location.hash === SYNTHESIS_TABLE_FULLSCREEN_HASH) {
    return 'synthesis-fullscreen'
  }

  if (window.location.hash === SKILLS_HASH) {
    return 'skills'
  }

  if (window.location.hash === PROJECTS_HASH) {
    return 'projects'
  }

  if (window.location.hash === WATCH_HASH) {
    return 'watch'
  }

  if (window.location.hash === REALTIME_NEWS_HASH) {
    return 'realtime-news'
  }

  return 'terminal'
}

function App() {
  const [currentView, setCurrentView] = useState<PortfolioView>(() => getViewFromHash())

  useEffect(() => {
    const syncViewWithHash = () => {
      setCurrentView(getViewFromHash())
    }

    window.addEventListener('hashchange', syncViewWithHash)
    return () => window.removeEventListener('hashchange', syncViewWithHash)
  }, [])

  const openDashboard = () => {
    window.location.hash = DASHBOARD_HASH
    setCurrentView('dashboard')
    window.scrollTo({ top: 0, behavior: 'auto' })
  }

  const openContact = () => {
    window.location.hash = CONTACT_HASH
    setCurrentView('contact')
    window.scrollTo({ top: 0, behavior: 'auto' })
  }

  const openSynthesisTable = () => {
    window.location.hash = SYNTHESIS_TABLE_HASH
    setCurrentView('synthesis-table')
    window.scrollTo({ top: 0, behavior: 'auto' })
  }

  const openSkills = () => {
    window.location.hash = SKILLS_HASH
    setCurrentView('skills')
    window.scrollTo({ top: 0, behavior: 'auto' })
  }

  const openProjects = () => {
    window.location.hash = PROJECTS_HASH
    setCurrentView('projects')
    window.scrollTo({ top: 0, behavior: 'auto' })
  }

  const openTechnologyWatch = () => {
    window.location.hash = WATCH_HASH
    setCurrentView('watch')
    window.scrollTo({ top: 0, behavior: 'auto' })
  }

  const openRealtimeNews = () => {
    window.location.hash = REALTIME_NEWS_HASH
    setCurrentView('realtime-news')
    window.scrollTo({ top: 0, behavior: 'auto' })
  }

  const returnToTechnologyWatch = () => {
    window.location.hash = WATCH_HASH
    setCurrentView('watch')
    window.scrollTo({ top: 0, behavior: 'auto' })
  }

  const returnToDashboard = () => {
    window.location.hash = DASHBOARD_HASH
    setCurrentView('dashboard')
    window.scrollTo({ top: 0, behavior: 'auto' })
  }

  const returnToTerminal = () => {
    history.pushState('', document.title, window.location.pathname + window.location.search)
    setCurrentView('terminal')
    window.scrollTo({ top: 0, behavior: 'auto' })
  }

  if (currentView === 'dashboard') {
    return (
      <DashboardPage
        onReturnTerminal={returnToTerminal}
        onOpenProjects={openProjects}
        onOpenSkills={openSkills}
        onOpenContact={openContact}
        onOpenSynthesisTable={openSynthesisTable}
        onOpenTechnologyWatch={openTechnologyWatch}
      />
    )
  }

  if (currentView === 'projects') {
    return <ProjectsPage onReturnDashboard={returnToDashboard} />
  }

  if (currentView === 'contact') {
    return <ContactPage onReturnDashboard={returnToDashboard} />
  }

  if (currentView === 'skills') {
    return <SkillsPage onReturnDashboard={returnToDashboard} />
  }

  if (currentView === 'watch') {
    return (
      <TechnologyWatchPage
        onOpenRealtimeNews={openRealtimeNews}
        onReturnDashboard={returnToDashboard}
      />
    )
  }

  if (currentView === 'realtime-news') {
    return <RealtimeNewsPage onReturnWatch={returnToTechnologyWatch} />
  }

  if (currentView === 'synthesis-table') {
    return <SynthesisTablePage onReturnDashboard={returnToDashboard} />
  }

  if (currentView === 'synthesis-fullscreen') {
    return <SynthesisTableFullscreenPage onReturnSynthesisTable={openSynthesisTable} />
  }

  return <LandingPage onOpenDashboard={openDashboard} />
}

export default App
