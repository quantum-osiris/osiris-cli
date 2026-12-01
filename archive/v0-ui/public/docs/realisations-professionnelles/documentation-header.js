const topbar = document.querySelector('.doc-topbar')
const downloadButton = document.querySelector('[data-download-document]')

let lastScrollY = window.scrollY

window.addEventListener(
  'scroll',
  () => {
    if (!topbar) {
      return
    }

    const currentScrollY = window.scrollY
    const scrollingDown = currentScrollY > lastScrollY

    if (scrollingDown && currentScrollY > 80) {
      topbar.classList.add('is-hidden')
    } else {
      topbar.classList.remove('is-hidden')
    }

    lastScrollY = Math.max(currentScrollY, 0)
  },
  { passive: true },
)

downloadButton?.addEventListener('click', () => {
  window.print()
})
