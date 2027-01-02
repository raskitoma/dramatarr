// @vitest-environment jsdom
/** What a finished job is allowed to refetch.
 *
 * A `download_series` job fulfils requests from the worker, so the wishlist must hear about it
 * on whichever admin screen is listening. Every other job type — scans run on a schedule —
 * must leave the wishlist alone.
 */
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeAll, beforeEach, expect, it, vi } from 'vitest'

import { setupI18n } from '@/i18n'

const get = vi.fn()
vi.mock('@/api/client', () => ({
  api: {
    get: (...args: unknown[]) => get(...args),
    post: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}))

class FakeEventSource extends EventTarget {
  static opened: FakeEventSource[] = []
  closed = false
  constructor(public url: string) {
    super()
    FakeEventSource.opened.push(this)
  }
  close(): void {
    this.closed = true
  }
  emit(type: string, data: unknown): void {
    this.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(data) }))
  }
}

const { useQueueEvents } = await import('./useQueueEvents')
const { useAdminRequests, useRequestCounts } = await import('@/api/requests')
const { adminKeys, getStats } = await import('@/api/admin')
const { AdminRequestsPage } = await import('@/pages/admin/AdminRequestsPage')

function Probe() {
  useQueueEvents()
  const listing = useAdminRequests({ status: 'pending' })
  const counts = useRequestCounts()
  return <p data-testid="probe">{listing.data && counts.data ? 'ready' : '…'}</p>
}

function wrap(node: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}>{node}</QueryClientProvider>)
}

const calls = (path: string) => get.mock.calls.filter(([called]) => called === path).length
const finished = (type: string, status = 'succeeded') => ({ id: 'a'.repeat(32), type, status, payload: {} })

beforeAll(async () => {
  await setupI18n('es')
})
beforeEach(() => {
  vi.clearAllMocks()
  FakeEventSource.opened = []
  vi.stubGlobal('EventSource', FakeEventSource)
  get.mockImplementation((path: string) => {
    if (path === '/admin/requests') return Promise.resolve({ items: [], total: 0, page: 1, pageSize: 25 })
    if (path === '/admin/requests/counts')
      return Promise.resolve({ pending: 0, approved: 0, fulfilled: 0, declined: 0, total: 0 })
    return Promise.resolve({})
  })
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it('refetches the requests list and counts when a download_series job finishes', async () => {
  wrap(<Probe />)
  await waitFor(() => expect(screen.getByTestId('probe').textContent).toBe('ready'))
  expect(calls('/admin/requests')).toBe(1)
  expect(calls('/admin/requests/counts')).toBe(1)

  act(() => FakeEventSource.opened[0]!.emit('job.finished', finished('download_series')))

  await waitFor(() => expect(calls('/admin/requests')).toBe(2))
  await waitFor(() => expect(calls('/admin/requests/counts')).toBe(2))
})

it('does not refetch requests when another kind of job finishes, or on progress', async () => {
  wrap(<Probe />)
  await waitFor(() => expect(screen.getByTestId('probe').textContent).toBe('ready'))
  const stream = FakeEventSource.opened[0]!

  act(() => {
    stream.emit('job.finished', finished('scan_library'))
    stream.emit('job.finished', finished('find_source'))
    stream.emit('job.progress', finished('download_series', 'running'))
    stream.emit('job.started', finished('download_series', 'running'))
  })
  // Give any wrongly scheduled refetch the chance to happen before asserting it did not.
  await new Promise((resolve) => setTimeout(resolve, 50))

  expect(calls('/admin/requests')).toBe(1)
  expect(calls('/admin/requests/counts')).toBe(1)
})

it('refetches requests when the stream reconnects, but not on its first open', async () => {
  // No jitter, so the first retry is exactly the one-second base delay.
  vi.spyOn(Math, 'random').mockReturnValue(0)
  wrap(<Probe />)
  await waitFor(() => expect(screen.getByTestId('probe').textContent).toBe('ready'))

  act(() => FakeEventSource.opened[0]!.dispatchEvent(new Event('open')))
  await new Promise((resolve) => setTimeout(resolve, 50))
  expect(calls('/admin/requests')).toBe(1)
  expect(calls('/admin/requests/counts')).toBe(1)

  // The stream drops; a download finishes unheard; the hook opens a second stream.
  act(() => FakeEventSource.opened[0]!.dispatchEvent(new Event('error')))
  expect(FakeEventSource.opened[0]!.closed).toBe(true)
  await waitFor(() => expect(FakeEventSource.opened).toHaveLength(2), { timeout: 3_000 })
  expect(calls('/admin/requests')).toBe(1)

  act(() => FakeEventSource.opened[1]!.dispatchEvent(new Event('open')))

  await waitFor(() => expect(calls('/admin/requests')).toBe(2))
  await waitFor(() => expect(calls('/admin/requests/counts')).toBe(2))
})

it('is listened to from the requests page itself', async () => {
  wrap(<AdminRequestsPage />)
  await waitFor(() => expect(calls('/admin/requests')).toBe(1))
  expect(FakeEventSource.opened).toHaveLength(1)

  act(() => FakeEventSource.opened[0]!.emit('job.finished', finished('download_series')))

  await waitFor(() => expect(calls('/admin/requests')).toBe(2))
})

it('refetches requests on the first stream open from the requests page only', async () => {
  wrap(<AdminRequestsPage />)
  await waitFor(() => expect(calls('/admin/requests')).toBe(1))
  await waitFor(() => expect(calls('/admin/requests/counts')).toBe(1))

  // A download may have finished between that fetch and this subscription.
  act(() => FakeEventSource.opened[0]!.dispatchEvent(new Event('open')))

  await waitFor(() => expect(calls('/admin/requests')).toBe(2))
  await waitFor(() => expect(calls('/admin/requests/counts')).toBe(2))
})

/** A first load has no data yet, and query-core only cancels an in-flight fetch that has some:
 *  an invalidation during it is answered by that same, already stale, response. */
function holdFirstRequestsFetch(): (page: unknown) => void {
  let release: (page: unknown) => void = () => {}
  const first = new Promise((resolve) => {
    release = resolve
  })
  let held = false
  get.mockImplementation((path: string) => {
    if (path === '/admin/requests') {
      if (!held) {
        held = true
        return first
      }
      return Promise.resolve({ items: [], total: 0, page: 1, pageSize: 25 })
    }
    if (path === '/admin/requests/counts')
      return Promise.resolve({ pending: 0, approved: 0, fulfilled: 0, declined: 0, total: 0 })
    return Promise.resolve({})
  })
  return release
}

it('refetches after the initial load when a download finishes while it is still in flight', async () => {
  const release = holdFirstRequestsFetch()
  wrap(<Probe />)
  await waitFor(() => expect(calls('/admin/requests')).toBe(1))
  await waitFor(() => expect(calls('/admin/requests/counts')).toBe(1))
  const stream = FakeEventSource.opened[0]!

  // Twice, as two downloads ending back to back would: still one follow-up fetch, not two.
  act(() => stream.emit('job.finished', finished('download_series')))
  act(() => stream.emit('job.finished', finished('download_series')))
  await new Promise((resolve) => setTimeout(resolve, 50))
  expect(calls('/admin/requests')).toBe(1)

  // The held response was computed before the download landed.
  await act(async () => release({ items: [], total: 0, page: 1, pageSize: 25 }))

  await waitFor(() => expect(calls('/admin/requests')).toBe(2))
  await new Promise((resolve) => setTimeout(resolve, 50))
  expect(calls('/admin/requests')).toBe(2)
  expect(screen.getByTestId('probe').textContent).toBe('ready')
})

it('refetches after the initial load when the stream opens while it is still in flight', async () => {
  const release = holdFirstRequestsFetch()
  wrap(<AdminRequestsPage />)
  await waitFor(() => expect(calls('/admin/requests')).toBe(1))

  act(() => FakeEventSource.opened[0]!.dispatchEvent(new Event('open')))
  await new Promise((resolve) => setTimeout(resolve, 50))
  expect(calls('/admin/requests')).toBe(1)

  await act(async () => release({ items: [], total: 0, page: 1, pageSize: 25 }))

  await waitFor(() => expect(calls('/admin/requests')).toBe(2))
})

/** The dashboard: it lists no requests, but its pending tile is counted by `/admin/stats`. */
function StatsProbe() {
  useQueueEvents()
  const stats = useQuery({ queryKey: adminKeys.stats(), queryFn: getStats })
  return <p data-testid="stats">{stats.data ? 'ready' : '…'}</p>
}

it('refetches the stats after their first load when a download finishes during it', async () => {
  let release: (stats: unknown) => void = () => {}
  const first = new Promise((resolve) => {
    release = resolve
  })
  let held = false
  get.mockImplementation((path: string) => {
    if (path === '/admin/stats' && !held) {
      held = true
      return first
    }
    return Promise.resolve({})
  })
  wrap(<StatsProbe />)
  await waitFor(() => expect(calls('/admin/stats')).toBe(1))
  const stream = FakeEventSource.opened[0]!

  // Twice, back to back: still a single follow-up fetch.
  act(() => stream.emit('job.finished', finished('download_series')))
  act(() => stream.emit('job.finished', finished('download_series')))
  await new Promise((resolve) => setTimeout(resolve, 50))
  expect(calls('/admin/stats')).toBe(1)

  // The held response counted the request as still pending.
  await act(async () => release({ pendingRequests: 1 }))

  await waitFor(() => expect(calls('/admin/stats')).toBe(2))
  await new Promise((resolve) => setTimeout(resolve, 50))
  expect(calls('/admin/stats')).toBe(2)
  expect(screen.getByTestId('stats').textContent).toBe('ready')
})

it('updates a parallel active job in QueueState.active on job.progress', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>)
  const job1 = { ...finished('find_source'), id: 'job-1', status: 'running' as const, progressPercent: 10 }
  const job2 = { ...finished('find_source'), id: 'job-2', status: 'running' as const, progressPercent: 20 }
  client.setQueryData(adminKeys.queue(), {
    paused: false,
    running: true,
    queuedCount: 1,
    current: job1,
    active: [job1, job2],
    maxConcurrency: 2,
  })
  const stream = FakeEventSource.opened[0]!
  act(() => stream.emit('job.progress', { ...job2, progressPercent: 80 }))
  const state = client.getQueryData<{ current: { progressPercent: number } | null; active?: Array<{ id: string; progressPercent: number }> }>(adminKeys.queue())
  expect(state?.current?.progressPercent).toBe(10)
  expect(state?.active?.find((j) => j.id === 'job-2')?.progressPercent).toBe(80)
})
