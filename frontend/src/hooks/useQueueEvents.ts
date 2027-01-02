/** Live queue feed over Server-Sent Events.
 *
 * A running scan emits a progress tick several times a second. Refetching the job list on each
 * one would put the API under more load than the scan itself, so progress events are written
 * straight into the TanStack Query cache with `setQueryData`; the bound progress bar re-renders
 * from cache and never issues a request. Only the events that change list *membership*
 * (created / started / finished) invalidate anything.
 *
 * `EventSource` retries on its own, but with a fixed one-second interval and no ceiling, which
 * hammers the server while it is restarting. So every error closes the socket and we schedule
 * our own reconnect with exponential backoff plus jitter, resetting the delay once a connection
 * opens successfully.
 */

import { useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'

import { ADMIN_EVENTS_URL, adminKeys } from '@/api/admin'
import { invalidateRequests } from '@/api/requests'
import type { Job, JobDetail, Page, QueueState } from '@/api/types'

const BASE_DELAY_MS = 1_000
const MAX_DELAY_MS = 30_000

export interface QueueEventsResult {
  /** False while the stream is down, so the UI can surface `admin.queue.disconnected`. */
  connected: boolean
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

/** The payload is server-controlled JSON, so it is validated rather than cast blindly. */
function parseJob(raw: string): Job | null {
  let data: unknown
  try {
    data = JSON.parse(raw)
  } catch {
    return null
  }
  if (!isRecord(data)) return null
  if (typeof data.id !== 'string' || typeof data.status !== 'string') return null
  if (typeof data.type !== 'string') return null
  return data as unknown as Job
}

function parseQueueState(raw: string): QueueState | null {
  let data: unknown
  try {
    data = JSON.parse(raw)
  } catch {
    return null
  }
  if (!isRecord(data)) return null
  if (typeof data.paused !== 'boolean' || typeof data.running !== 'boolean') return null
  return data as unknown as QueueState
}

function eventPayload(event: Event): string | null {
  if (!(event instanceof MessageEvent)) return null
  const data: unknown = event.data
  return typeof data === 'string' ? data : null
}

/**
 * Write a job into every cache that already holds it. Nothing is inserted where the job is
 * absent: a job that does not belong to a cached page must not appear out of order, so
 * membership changes are left to the invalidation path.
 */
function applyJob(client: QueryClient, job: Job): void {
  client.setQueriesData<Page<Job>>({ queryKey: adminKeys.jobLists() }, (page) => {
    if (!page) return page
    let changed = false
    const items = page.items.map((item) => {
      if (item.id !== job.id) return item
      changed = true
      return job
    })
    return changed ? { ...page, items } : page
  })

  // Keep the already-loaded log lines; the event payload carries the job only.
  client.setQueryData<JobDetail>(adminKeys.job(job.id), (detail) =>
    detail ? { ...detail, ...job } : detail,
  )

  client.setQueryData<QueueState>(adminKeys.queue(), (state) => {
    if (!state) return state
    const hasCurrent = state.current !== null && state.current.id === job.id
    const activeList = state.active
    const hasActive = Array.isArray(activeList) && activeList.some((item) => item.id === job.id)
    if (!hasCurrent && !hasActive) return state
    return {
      ...state,
      current: hasCurrent ? job : state.current,
      ...(hasActive
        ? { active: activeList.map((item) => (item.id === job.id ? job : item)) }
        : {}),
    }
  })
}

export interface QueueEventsOptions {
  /**
   * Refetch the request queries when the stream opens for the first time too. A download that
   * finishes between a page's initial list fetch and the subscription is otherwise never heard.
   * Only a screen that shows requests should ask for this.
   */
  refreshRequestsOnOpen?: boolean
}

export function useQueueEvents(
  enabled = true,
  { refreshRequestsOnOpen = false }: QueueEventsOptions = {},
): QueueEventsResult {
  const client = useQueryClient()
  const [connected, setConnected] = useState(false)

  useEffect(() => {
    if (!enabled) {
      setConnected(false)
      return
    }
    if (typeof EventSource === 'undefined') return

    let disposed = false
    let source: EventSource | null = null
    let timer: ReturnType<typeof setTimeout> | null = null
    let attempt = 0
    let openedBefore = false

    function refreshLists(): void {
      void client.invalidateQueries({ queryKey: adminKeys.jobLists() })
      void client.invalidateQueries({ queryKey: adminKeys.queue() })
    }

    function scheduleReconnect(): void {
      if (disposed) return
      const delay = Math.min(MAX_DELAY_MS, BASE_DELAY_MS * 2 ** attempt)
      attempt += 1
      // Jitter keeps several open tabs from reconnecting in lockstep.
      timer = setTimeout(connect, delay + Math.random() * delay * 0.25)
    }

    function connect(): void {
      if (disposed) return
      const stream = new EventSource(ADMIN_EVENTS_URL, { withCredentials: true })
      source = stream

      stream.addEventListener('open', () => {
        attempt = 0
        setConnected(true)
        // Events are not replayed. Whatever was created or finished while the stream was down
        // is simply missing, so a reconnect refetches everything an event would have. The
        // first open skips this: the queries mounting alongside it are fetching already —
        // unless the caller shows requests, whose first fetch can predate the subscription.
        if (openedBefore) {
          refreshLists()
          void client.invalidateQueries({ queryKey: adminKeys.stats() })
          void invalidateRequests(client)
        } else if (refreshRequestsOnOpen) {
          void invalidateRequests(client)
        }
        openedBefore = true
      })

      stream.addEventListener('error', () => {
        setConnected(false)
        stream.close()
        if (source === stream) source = null
        scheduleReconnect()
      })

      const onJob = (invalidate: boolean) => (event: Event) => {
        const raw = eventPayload(event)
        if (raw === null) return
        const job = parseJob(raw)
        if (!job) return
        applyJob(client, job)
        if (invalidate) refreshLists()
      }

      // A job appearing, starting or ending moves it between the three regions of the page,
      // so those three refresh the lists. Progress ticks only ever patch in place.
      stream.addEventListener('job.created', onJob(true))
      stream.addEventListener('job.started', onJob(true))
      stream.addEventListener('job.progress', onJob(false))
      stream.addEventListener('job.finished', (event) => {
        onJob(true)(event)
        void client.invalidateQueries({ queryKey: adminKeys.stats() })
        // An imported download fulfils its request and every open duplicate of it, so the
        // wishlist is stale the moment this arrives. Only that job type writes to requests;
        // a scan finishing several times an hour must not refetch them.
        const raw = eventPayload(event)
        const job = raw === null ? null : parseJob(raw)
        if (job?.type === 'download_series') void invalidateRequests(client)
      })

      stream.addEventListener('queue.state', (event) => {
        const raw = eventPayload(event)
        if (raw === null) return
        const state = parseQueueState(raw)
        if (!state) return
        client.setQueryData<QueueState>(adminKeys.queue(), state)
      })
    }

    connect()

    return () => {
      // Without this the browser keeps the socket open and every navigation leaks one more.
      disposed = true
      if (timer !== null) clearTimeout(timer)
      source?.close()
      source = null
    }
  }, [client, enabled, refreshRequestsOnOpen])

  return { connected }
}
