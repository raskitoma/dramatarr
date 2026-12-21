// @vitest-environment jsdom
/**
 * What the request screen promises, and the three answers it must not garble.
 *
 * The screen's contract with a member is that asking is *only* asking. So the first test is
 * about a sentence: the page has to say, in words, that an admin resolves this by hand. That
 * assertion is why the real translations are loaded here instead of a `t: key => key` stub —
 * stubbing would turn a claim about what the page says into a claim about a lookup table.
 *
 * The other three cover the branches whose failure modes all look like "the button is broken":
 *
 * * A card whose show is **already in the library** must become a link to it rather than an
 *   ask button. Getting this wrong sends a member to wait a week for something they could
 *   have watched immediately.
 * * A card this member has **already asked for** shows its status, not a second button. The
 *   server is idempotent so a double ask is harmless, but a button that appears to do nothing
 *   reads as breakage.
 * * When search finds nothing, the **ask-by-name** path has to be there. It is the only path
 *   that works on a household with no providers configured, and it is the one most easily
 *   lost in a refactor because nothing else depends on it.
 */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { ReactElement } from 'react'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import type { RequestCandidate, RequestSearchResults, SeriesRequest } from '@/api/requests'
import { ToastProvider } from '@/components/Toast'
import { setupI18n } from '@/i18n'

const get = vi.fn()
const post = vi.fn()
const del = vi.fn()

vi.mock('@/api/client', async () => {
  const actual = await vi.importActual<typeof import('@/api/client')>('@/api/client')
  return {
    ...actual,
    api: {
      get: (path: string, query?: unknown) => get(path, query),
      post: (path: string, body?: unknown) => post(path, body),
      delete: (path: string) => del(path),
      put: vi.fn(),
      patch: vi.fn(),
      upload: vi.fn(),
    },
  }
})

const { RequestsPage } = await import('./RequestsPage')
const { ApiRequestError } = await import('@/api/client')

function candidate(overrides: Partial<RequestCandidate> = {}): RequestCandidate {
  return {
    key: 'tmdb:tv:1396',
    title: 'Ruta de Cristal',
    year: 2024,
    posterUrl: null,
    sourceUrl: 'https://www.themoviedb.org/tv/1396',
    provider: 'themoviedb.org',
    snippet: 'Un drama corto',
    matchedPerson: '',
    matchedByCast: false,
    ids: { tmdbId: 1396, tmdbKind: 'tv' },
    inLibrary: false,
    inLibrarySlug: null,
    requested: false,
    requestStatus: null,
    ...overrides,
  }
}

function results(
  rows: RequestCandidate[],
  page: Partial<RequestSearchResults> = {},
): RequestSearchResults {
  return {
    query: 'ruta',
    providers: ['dramadex'],
    configured: true,
    results: rows,
    hasMore: false,
    offset: 0,
    limit: 10,
    ...page,
  }
}

/** `count` distinct cards, numbered from `from`. */
function cards(from: number, count: number): RequestCandidate[] {
  return Array.from({ length: count }, (_, i) =>
    candidate({
      key: `dramadex:${from + i}`,
      title: `Serie ${from + i}`,
      ids: {},
      sourceUrl: null,
    }),
  )
}

/** Answers the search by `offset`, the way the server pages it. */
function servePages(
  answer: (offset: number) => RequestSearchResults | Promise<RequestSearchResults>,
): void {
  get.mockImplementation((path: string, query?: Record<string, unknown>) => {
    if (path === '/requests/search') return Promise.resolve(answer(Number(query?.offset ?? 0)))
    if (path === '/requests') return Promise.resolve([])
    return Promise.reject(new Error(`unexpected GET ${path}`))
  })
}

function searchCalls(): Record<string, unknown>[] {
  return get.mock.calls
    .filter(([path]) => path === '/requests/search')
    .map(([, query]) => query as Record<string, unknown>)
}

const MY_REQUEST: SeriesRequest = {
  unseen: false,
  id: 'r1',
  title: 'Otra Serie',
  year: null,
  posterUrl: null,
  sourceUrl: null,
  provider: '',
  ids: {},
  note: null,
  status: 'pending',
  adminNote: null,
  series: null,
  createdAt: '2026-08-01T10:00:00Z',
  updatedAt: '2026-08-01T10:00:00Z',
  resolvedAt: null,
  alreadyExisted: false,
}

/** Routes the GETs the page makes to whatever this test wants them to answer. */
function serve(search: RequestSearchResults, mine: SeriesRequest[] = []): void {
  get.mockImplementation((path: string) => {
    if (path === '/requests/search') return Promise.resolve(search)
    if (path === '/requests') return Promise.resolve(mine)
    // Anything else is a bug rather than a missing stub: the page makes exactly these two
    // calls now that every hit arrives from the indexer with its own poster address.
    return Promise.reject(new Error(`unexpected GET ${path}`))
  })
}

function renderPage(ui: ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <ToastProvider>{ui}</ToastProvider>
    </QueryClientProvider>,
  )
}

/**
 * The card's own heading.
 *
 * A bare `getByText` matches twice: `Poster` repeats the title in a visually-hidden span so
 * the artwork still has an accessible name when there is no image, which is correct and is
 * exactly why these queries go through the heading role instead.
 */
async function cardHeading(title: string): Promise<HTMLElement> {
  return waitFor(() => screen.getByRole('heading', { name: title, level: 3 }))
}

/** Types into the search box and lets the page's debounce elapse. */
async function search(text: string): Promise<void> {
  const box = screen.getByRole('searchbox')
  fireEvent.change(box, { target: { value: text } })
  await vi.advanceTimersByTimeAsync(400)
}

beforeAll(async () => {
  await setupI18n('es')
})

beforeEach(() => {
  vi.clearAllMocks()
  vi.useFakeTimers({ shouldAdvanceTime: true })
  serve(results([]))
  post.mockResolvedValue({ ...MY_REQUEST, id: 'new' })
})

afterEach(() => {
  vi.useRealTimers()
  cleanup()
})

describe('RequestsPage', () => {
  it('says in words that an admin resolves this by hand and nothing is downloaded', async () => {
    renderPage(<RequestsPage />)
    // The promise the whole feature rests on. If this sentence goes, the screen starts
    // looking like a download button to the person using it.
    expect(screen.getByText(/no se descarga nada/i)).toBeTruthy()
    expect(screen.getByText(/a mano/i)).toBeTruthy()
  })

  it('offers a link to the series instead of an ask button when the library has it', async () => {
    serve(results([candidate({ inLibrary: true, inLibrarySlug: 'ruta-de-cristal' })]))
    renderPage(<RequestsPage />)
    await search('ruta')

    await cardHeading('Ruta de Cristal')

    const link = screen.getByRole('link', { name: /en la biblioteca/i })
    expect(link.getAttribute('href')).toBe('/series/ruta-de-cristal')
    expect(screen.queryByRole('button', { name: /^pedir$/i })).toBeNull()
    expect(post).not.toHaveBeenCalled()
  })

  it('shows the status of something this member already asked for', async () => {
    serve(results([candidate({ requested: true, requestStatus: 'approved' })]))
    renderPage(<RequestsPage />)
    await search('ruta')

    await cardHeading('Ruta de Cristal')
    expect(screen.getByText('En curso')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /^pedir$/i })).toBeNull()
  })

  it('illustrates a card from the hit itself, and asks with that poster', async () => {
    // There used to be a second request per illustrationless card, because results were web
    // pages. They are records now: the poster address comes back with the hit, so a card that
    // renders blank means the indexer has no art — never that a lookup is still in flight.
    serve(results([candidate({ posterUrl: '/api/library/dramadex/titles/77/poster' })]))
    renderPage(<RequestsPage />)
    await search('ruta')

    await cardHeading('Ruta de Cristal')
    await waitFor(() => {
      const image = screen.getByRole('img', { name: 'Ruta de Cristal' }) as HTMLImageElement
      expect(image.src).toContain('/api/library/dramadex/titles/77/poster')
    })

    fireEvent.click(screen.getByRole('button', { name: /^pedir$/i }))
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    const [, body] = post.mock.calls[0] as [string, Record<string, unknown>]
    // The poster the card actually resolved travels with the request, so the admin's queue
    // shows the same picture the member was looking at when they chose.
    expect(body.posterUrl).toBe('/api/library/dramadex/titles/77/poster')
  })

  it('sends the whole card — ids and all — when one is chosen', async () => {
    serve(results([candidate()]))
    renderPage(<RequestsPage />)
    await search('ruta')

    await cardHeading('Ruta de Cristal')
    fireEvent.click(screen.getByRole('button', { name: /^pedir$/i }))

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    const [path, body] = post.mock.calls[0] as [string, Record<string, unknown>]
    expect(path).toBe('/requests')
    expect(body.title).toBe('Ruta de Cristal')
    expect(body.year).toBe(2024)
    // The ids are what make the admin's next step one click rather than another search.
    expect(body.ids).toEqual({ tmdbId: 1396, tmdbKind: 'tv' })
    expect(body.sourceUrl).toBe('https://www.themoviedb.org/tv/1396')
  })

  it('still lets a member ask by name when the search finds nothing', async () => {
    serve({ ...results([]), query: 'nada', providers: [], configured: false })
    renderPage(<RequestsPage />)
    await search('una serie que nadie tiene')

    await waitFor(() =>
      expect(screen.getByRole('button', { name: /pedir por título/i })).toBeTruthy(),
    )
    fireEvent.click(screen.getByRole('button', { name: /pedir por título/i }))

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    const [, body] = post.mock.calls[0] as [string, Record<string, unknown>]
    expect(body.title).toBe('una serie que nadie tiene')
  })

  describe('load more', () => {
    const PAGE_ONE = cards(1, 10)
    const PAGE_TWO = cards(11, 4)

    it('shows ten results and appends the next page under them', async () => {
      servePages((offset) =>
        offset === 0
          ? results(PAGE_ONE, { hasMore: true })
          : results(PAGE_TWO, { offset, hasMore: false }),
      )
      renderPage(<RequestsPage />)
      await search('serie')

      await cardHeading('Serie 1')
      expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(10)
      expect(searchCalls()[0]).toMatchObject({ q: 'serie', limit: 10, offset: 0 })

      fireEvent.click(screen.getByRole('button', { name: 'Cargar más' }))

      await cardHeading('Serie 14')
      const titles = screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent)
      // Appended in the server's order, after the first page, nothing repeated.
      expect(titles).toEqual([...PAGE_ONE, ...PAGE_TWO].map((c) => c.title))
      expect(searchCalls()[1]).toMatchObject({ q: 'serie', limit: 10, offset: 10 })
      // The last page said there is nothing after it.
      expect(screen.queryByRole('button', { name: 'Cargar más' })).toBeNull()
    })

    it('offers no button when the first page is the only one', async () => {
      servePages(() => results(PAGE_ONE, { hasMore: false }))
      renderPage(<RequestsPage />)
      await search('serie')

      await cardHeading('Serie 1')
      expect(screen.queryByRole('button', { name: 'Cargar más' })).toBeNull()
    })

    it('says it is loading while the next page is on its way', async () => {
      let release: (page: RequestSearchResults) => void = () => {}
      servePages((offset) =>
        offset === 0
          ? results(PAGE_ONE, { hasMore: true })
          : new Promise<RequestSearchResults>((resolve) => {
              release = resolve
            }),
      )
      renderPage(<RequestsPage />)
      await search('serie')
      await cardHeading('Serie 1')

      fireEvent.click(screen.getByRole('button', { name: 'Cargar más' }))
      const busy = await waitFor(() => screen.getByRole('button', { name: 'Cargando…' }))
      expect(busy.getAttribute('aria-busy')).toBe('true')
      // The first page stays where it was while the second loads.
      expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(10)

      release(results(PAGE_TWO, { offset: 10 }))
      await cardHeading('Serie 11')
    })

    it('keeps the first page on screen when the second fails, and retries it', async () => {
      let failNext = true
      servePages((offset) => {
        if (offset === 0) return results(PAGE_ONE, { hasMore: true })
        if (failNext) return Promise.reject(new Error('boom'))
        return results(PAGE_TWO, { offset })
      })
      renderPage(<RequestsPage />)
      await search('serie')
      await cardHeading('Serie 1')

      fireEvent.click(screen.getByRole('button', { name: 'Cargar más' }))

      const alert = await waitFor(() => screen.getByRole('alert'))
      expect(alert.textContent).toMatch(/no pudimos cargar más resultados/i)
      // Everything already loaded is still there, and the page did not swap for an error state.
      expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(10)

      failNext = false
      fireEvent.click(screen.getByRole('button', { name: 'Reintentar' }))

      await cardHeading('Serie 14')
      expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(14)
      expect(screen.queryByRole('alert')).toBeNull()
    })

    it('sends page one\'s snapshot back with every later page', async () => {
      servePages((offset) =>
        offset === 0
          ? results(PAGE_ONE, { hasMore: true, snapshot: 'snap-1' })
          : offset === 10
            ? results(cards(11, 10), { offset, hasMore: true, snapshot: 'snap-1' })
            : results(cards(21, 2), { offset }),
      )
      renderPage(<RequestsPage />)
      await search('serie')
      await cardHeading('Serie 1')
      expect(searchCalls()[0]?.snapshot).toBeUndefined()

      fireEvent.click(screen.getByRole('button', { name: 'Cargar más' }))
      await cardHeading('Serie 20')
      fireEvent.click(screen.getByRole('button', { name: 'Cargar más' }))
      await cardHeading('Serie 22')
      expect(searchCalls()[1]).toMatchObject({ offset: 10, snapshot: 'snap-1' })
      expect(searchCalls()[2]).toMatchObject({ offset: 20, snapshot: 'snap-1' })
    })

    it('starts over from page one when the snapshot has expired', async () => {
      let generation = 1
      servePages((offset) => {
        if (offset === 0) {
          return results(cards(generation === 1 ? 1 : 101, 10), {
            hasMore: true,
            snapshot: `snap-${generation}`,
          })
        }
        if (generation === 1) {
          return Promise.reject(
            new ApiRequestError(409, {
              code: 'REQUEST_SEARCH_EXPIRED',
              message: 'expired',
              details: {},
            }),
          )
        }
        return results(cards(111, 3), { offset })
      })
      renderPage(<RequestsPage />)
      await search('serie')
      await cardHeading('Serie 1')

      fireEvent.click(screen.getByRole('button', { name: 'Cargar más' }))
      const alert = await waitFor(() => screen.getByRole('alert'))
      expect(alert.textContent).toMatch(/estos resultados ya vencieron/i)
      // Not the plain retry: asking again for that page would fail the same way.
      expect(screen.queryByRole('button', { name: 'Reintentar' })).toBeNull()
      expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(10)

      generation = 2
      const before = searchCalls().length
      fireEvent.click(screen.getByRole('button', { name: 'Buscar de nuevo' }))

      // Back to one fresh page — not page one plus a page cut from another ranking.
      await cardHeading('Serie 101')
      expect(searchCalls().slice(before)).toEqual([
        expect.objectContaining({ q: 'serie', offset: 0, snapshot: undefined }),
      ])
      expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(10)
      expect(screen.queryByRole('alert')).toBeNull()

      fireEvent.click(screen.getByRole('button', { name: 'Cargar más' }))
      await cardHeading('Serie 113')
      expect(searchCalls().at(-1)).toMatchObject({ offset: 10, snapshot: 'snap-2' })
    })

    it('starts again from the first page when the query changes', async () => {
      servePages((offset) =>
        offset === 0
          ? results(PAGE_ONE, { hasMore: true })
          : results(PAGE_TWO, { offset }),
      )
      renderPage(<RequestsPage />)
      await search('serie')
      await cardHeading('Serie 1')
      fireEvent.click(screen.getByRole('button', { name: 'Cargar más' }))
      await cardHeading('Serie 14')

      await search('otra serie')
      await waitFor(() =>
        expect(searchCalls().at(-1)).toMatchObject({ q: 'otra serie', offset: 0 }),
      )
      await waitFor(() => expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(10))
    })

    it('keeps asking by name available while results are paged', async () => {
      servePages(() => results(PAGE_ONE, { hasMore: true }))
      renderPage(<RequestsPage />)
      await search('serie')
      await cardHeading('Serie 1')
      expect(screen.getByRole('button', { name: /pedir por título/i })).toBeTruthy()
    })
  })

  it('shows the admin reply on a declined request rather than just a colour', async () => {
    serve(results([]), [
      { ...MY_REQUEST, status: 'declined', adminNote: 'No la encontré en ningún lado' },
    ])
    renderPage(<RequestsPage />)

    // Anchored on the status chip rather than the title: the title is deliberately rendered
    // twice (see `cardHeading`), the chip is not.
    await waitFor(() => expect(screen.getByText('Rechazado')).toBeTruthy())
    expect(screen.getAllByText('Otra Serie').length).toBeGreaterThan(0)
    // A verdict with no reason is the outcome this screen most needs to avoid.
    expect(screen.getByText(/no la encontré en ningún lado/i)).toBeTruthy()
  })
})
