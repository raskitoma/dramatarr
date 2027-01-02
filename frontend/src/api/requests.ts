/** The wishlist — `/api/requests` for members, `/api/admin/requests` for the admin.
 *
 * One module for both halves even though the API splits them, because they are two views of
 * one table and the cache has to know that: an admin answering a request must invalidate the
 * member-facing list too, or the person who asked keeps seeing "pending" until they reload.
 * Splitting this file would put those two facts in two places.
 *
 * Creating a request asks the admin. Approval queues automatic provider/language discovery;
 * reviewed source acceptance (or an exact-id automatic match) queues acquisition.
 */

import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from '@tanstack/react-query'

import { api } from '@/api/client'
import type { Page } from '@/api/types'

// --- Wire shapes ------------------------------------------------------------------------------

export const REQUEST_STATUSES = ['pending', 'approved', 'fulfilled', 'declined'] as const
export type RequestStatus = (typeof REQUEST_STATUSES)[number]

/** The statuses that still want the admin's attention. Drives the default filter. */
export const OPEN_REQUEST_STATUSES: readonly RequestStatus[] = ['pending', 'approved']

export function isRequestStatus(value: string | null | undefined): value is RequestStatus {
  return value != null && (REQUEST_STATUSES as readonly string[]).includes(value)
}

/**
 * Every identifier a candidate's URL carried.
 *
 * All optional, and a card with none of them is still a card — it is a link to a page the
 * admin will read. The two that matter downstream are `tmdbId`, which makes the admin's later
 * match one click, and `dramaboxdbId`/`mydramalistId`, which are frequently the only address a
 * short-form drama has anywhere.
 */
export interface RequestIds {
  tmdbId?: number | null
  tmdbKind?: 'tv' | 'movie' | null
  imdbId?: string | null
  mydramalistId?: string | null
  dramaboxdbId?: string | null
  dramaboxdbSlug?: string | null
  wikipediaLang?: string | null
  wikipediaTitle?: string | null
  wikidataId?: string | null
  /** The DramaDex title a card was built from; echoed back so acquisition reads that title. */
  dramadexId?: string | null
}

export interface RequestCandidate {
  /** Stable identity, matching the row the request will become. Used as the React key. */
  key: string
  title: string
  year: number | null
  /** Always TMDB's CDN or null — the server allowlists the host. */
  posterUrl: string | null
  sourceUrl: string | null
  /** The host the card came from, always shown: it is how a member judges between two hits. */
  provider: string
  /** The engine's extract. Display only; never stored on the request. */
  snippet: string
  /** The actor's real name, when the query resolved to exactly one person. Empty when several
   *  matched — the indexer's `?person=` never says which one a title was, so naming one would
   *  be a guess. */
  matchedPerson: string
  /** True whenever the cast search reached this card, named or not. */
  matchedByCast: boolean
  ids: RequestIds
  inLibrary: boolean
  inLibrarySlug: string | null
  requested: boolean
  requestStatus: RequestStatus | null
}

export interface RequestSearchResults {
  query: string
  /** Which sources answered. `dramadex` or nothing — it is the only one left. */
  providers: string[]
  /**
   * False when neither provider is configured. Not an error and not a dead end — asking by
   * name works with no provider at all, so the page offers that instead of an empty screen.
   */
  configured: boolean
  results: RequestCandidate[]
  /** Whether another page follows. Ask for it at `offset + limit`, with the same `limit`: the
   *  server builds its merged order page by page, so a different size reshuffles it. */
  hasMore: boolean
  offset: number
  limit: number
  /** The id of the ranked list this page was cut from, present when `hasMore`. Sent back with
   *  every later page so the server slices that same list; once it has expired the server
   *  answers 409 `REQUEST_SEARCH_EXPIRED` instead of a page from a re-ranked one. */
  snapshot?: string | null
}

/** The error code for a "load more" whose first page the server no longer holds. */
export const REQUEST_SEARCH_EXPIRED = 'REQUEST_SEARCH_EXPIRED'

export interface RequestSeriesRef {
  id: string
  slug: string
  title: string
}

export interface SeriesRequest {
  id: string
  title: string
  year: number | null
  posterUrl: string | null
  sourceUrl: string | null
  provider: string
  ids: RequestIds
  note: string | null
  status: RequestStatus
  adminNote: string | null
  series: RequestSeriesRef | null
  createdAt: string
  updatedAt: string
  resolvedAt: string | null
  /** True when the POST reached a row that already existed rather than writing a new one. */
  alreadyExisted: boolean
  /** True while this member has not seen a terminal answer to their own request. What the
   *  alert counts; `approved` does not qualify, because "not yet" is not news. */
  unseen: boolean
}

export interface RequestRequester {
  id: string
  displayName: string
  email: string
  avatarUrl: string | null
}

export interface AdminSeriesRequest extends SeriesRequest {
  requester: RequestRequester
  resolvedByName: string | null
  /** How many *other* members asked for the same thing — the queue's priority signal. */
  alsoRequestedBy: number
}

export interface RequestCounts {
  pending: number
  approved: number
  fulfilled: number
  declined: number
  total: number
}

export interface RequestInput {
  title: string
  year?: number | null
  posterUrl?: string | null
  sourceUrl?: string | null
  ids?: RequestIds
  note?: string | null
}

export interface RequestPatch {
  status?: RequestStatus
  adminNote?: string | null
  reviewBeforeDownload?: boolean
  languages?: string[]
  /** `''` clears the link; an unknown id is refused with `SERIES_NOT_FOUND`. */
  seriesId?: string | null
}

// --- Cache keys -------------------------------------------------------------------------------

export const requestKeys = {
  all: ['requests'] as const,
  search: (q: string, shortDrama = false) =>
    [...requestKeys.all, 'search', q, shortDrama] as const,
  mine: () => [...requestKeys.all, 'mine'] as const,
  admin: () => [...requestKeys.all, 'admin'] as const,
  adminList: (status: RequestStatus | '', page: number) =>
    [...requestKeys.admin(), 'list', status, page] as const,
  counts: () => [...requestKeys.admin(), 'counts'] as const,
}

/**
 * Everything a write to this table can invalidate.
 *
 * Deliberately broad, and cheap: these are four small queries in a household of six people.
 * Being precise here would buy nothing and would eventually leave one of the four stale — the
 * admin's count badge is the one that would go unnoticed longest.
 *
 * Exported because the table is also written by the queue worker: a finished `download_series`
 * job fulfils the request it came from and every open duplicate of it, so the screens watching
 * that job call this too instead of repeating the key strings.
 *
 * A query on its first load needs a second pass. query-core cancels an in-flight fetch only
 * when the query already holds data; with none, an invalidation is handed the promise that is
 * already running, and its answer may predate the write being announced. So those queries are
 * invalidated once more after that fetch settles. Queries that hold data are untouched by
 * this: their in-flight fetch is cancelled and restarted as before.
 *
 * That covers the dashboard's stats too: its tile reads the pending count out of
 * `/admin/stats`, which lives under the admin key space rather than this one.
 */
export async function invalidateRequests(client: QueryClient): Promise<void> {
  const cache = client.getQueryCache()
  const firstLoads = INVALIDATED_KEYS.flatMap((queryKey) =>
    cache.findAll({ queryKey, fetchStatus: 'fetching' }),
  ).filter((query) => query.state.data === undefined && !awaitingFollowUp.has(query))
  for (const query of firstLoads) awaitingFollowUp.add(query)

  await Promise.all(INVALIDATED_KEYS.map((queryKey) => client.invalidateQueries({ queryKey })))
    .finally(() => {
      for (const query of firstLoads) awaitingFollowUp.delete(query)
    })
    .then(() => {
      // Only where the first load actually delivered something stale. One that failed or is
      // paused has nothing wrong on screen, and by now holds data or is idle, so this pass
      // cannot find itself waiting on a first load again.
      const stale = firstLoads.filter((query) => query.state.data !== undefined)
      if (stale.length === 0) return
      return client.invalidateQueries({ predicate: (query) => stale.includes(query) })
    })
}

/** The request queries, and the admin stats that count them (`adminKeys.stats()`, spelled out
 *  because `@/api/admin` is not imported here). */
const INVALIDATED_KEYS: readonly (readonly string[])[] = [requestKeys.all, ['admin', 'stats']]

/** First loads that already have a follow-up queued: a second event landing during the same
 *  fetch is covered by it, and must not add a refetch of its own. */
const awaitingFollowUp = new WeakSet<object>()

// --- Member --------------------------------------------------------------------------------

const MIN_QUERY_LENGTH = 2

/** Ten cards a page, in the server's relevance order; "load more" asks for the next ten. */
export const REQUEST_SEARCH_PAGE_SIZE = 10

/**
 * The wishlist search, one page at a time.
 *
 * Infinite rather than numbered, because the order is relevance: what a member wants is
 * nearly always on the first page, and the rest is "show me more like this", not a place to
 * jump to. The query text is in the key, so a new search starts again from the first page
 * instead of appending to the old one; the page size is in it too, because the server's order
 * depends on it (see `RequestSearchResults.hasMore`).
 */
/** Where the next page starts, and which ranked list it is cut from. */
interface RequestSearchPageParam {
  offset: number
  snapshot?: string
}

function requestSearchKey(trimmed: string, shortDrama: boolean) {
  return [...requestKeys.search(trimmed, shortDrama), REQUEST_SEARCH_PAGE_SIZE] as const
}

export function useRequestSearch(query: string, shortDrama = false) {
  const trimmed = query.trim()
  return useInfiniteQuery({
    queryKey: requestSearchKey(trimmed, shortDrama),
    queryFn: ({ pageParam }) =>
      api.get<RequestSearchResults>('/requests/search', {
        q: trimmed,
        limit: REQUEST_SEARCH_PAGE_SIZE,
        offset: pageParam.offset,
        // Only on continuations: page one always asks for a fresh ranking.
        snapshot: pageParam.offset > 0 ? pageParam.snapshot : undefined,
        // Omitted rather than sent false, so the default mode keeps its existing cache key
        // and its existing URL.
        shortDrama: shortDrama || undefined,
      }),
    initialPageParam: { offset: 0 } as RequestSearchPageParam,
    // Driven by the server's `hasMore`, never by "the page came back full": a full last page
    // would otherwise offer a button that loads nothing. The snapshot is carried forward from
    // the page that offered the next one, so every page is cut from page one's list. (A
    // refetch recomputes these from the refetched pages, so it picks up a fresh snapshot.)
    getNextPageParam: (last, _pages, lastParam): RequestSearchPageParam | undefined =>
      last.hasMore
        ? {
            offset: lastParam.offset + REQUEST_SEARCH_PAGE_SIZE,
            snapshot: last.snapshot ?? lastParam.snapshot,
          }
        : undefined,
    enabled: trimmed.length >= MIN_QUERY_LENGTH,
    // The indexer answers this over the network; re-running it because a component remounted
    // would cost a member a second wait for an answer that has not changed.
    staleTime: 60_000,
  })
}

/** Throw away every loaded page of this search and ask for page one again — what "load more"
 *  falls back to when the server no longer holds the list page one was cut from. */
export function useRestartRequestSearch(query: string, shortDrama = false) {
  const client = useQueryClient()
  const trimmed = query.trim()
  return () => client.resetQueries({ queryKey: requestSearchKey(trimmed, shortDrama) })
}

/** How many answered requests this member has not seen yet.
 *
 * Read from the member's own list rather than a counting endpoint: it is a handful of rows for
 * a household, the wishlist page needs it anyway, and one query answers both — a second route
 * would be a second thing to keep in step with the first.
 */
export function useUnseenRequests(): number {
  const mine = useMyRequests()
  return (mine.data ?? []).filter((row) => row.unseen).length
}

/** Mark the answers as read. The wishlist page *is* the notification, so it calls this on
 *  opening rather than offering a dismiss button for something already read. */
export function useAcknowledgeRequests() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: () => api.post<{ ok: boolean }>('/requests/acknowledge', {}),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: requestKeys.mine() })
    },
  })
}

export function useMyRequests() {
  return useQuery({
    queryKey: requestKeys.mine(),
    queryFn: () => api.get<SeriesRequest[]>('/requests'),
  })
}

export function useCreateRequest() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: RequestInput) => api.post<SeriesRequest>('/requests', body),
    onSuccess: () => invalidateRequests(client),
  })
}

export function useCancelRequest() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/requests/${encodeURIComponent(id)}`),
    onSuccess: () => invalidateRequests(client),
  })
}

/** Turns a chosen card into the body the create endpoint takes. */
export function requestFromCandidate(
  candidate: RequestCandidate,
  note?: string | null,
): RequestInput {
  return {
    title: candidate.title,
    year: candidate.year,
    posterUrl: candidate.posterUrl,
    sourceUrl: candidate.sourceUrl,
    ids: candidate.ids,
    note: note?.trim() || null,
  }
}

// --- Admin ---------------------------------------------------------------------------------

export interface AdminRequestQuery {
  status?: RequestStatus | ''
  page?: number
  pageSize?: number
}

export function useAdminRequests(params: AdminRequestQuery = {}) {
  const status = params.status ?? ''
  const page = params.page ?? 1
  return useQuery({
    queryKey: requestKeys.adminList(status, page),
    queryFn: () =>
      api.get<Page<AdminSeriesRequest>>('/admin/requests', {
        status: status || undefined,
        page,
        pageSize: params.pageSize ?? 25,
      }),
  })
}

/** Admin-only: the route is under `/admin`. `enabled` exists so the header can call this
 *  unconditionally without firing a 403 for every member on every page load. */
export function useRequestCounts(enabled = true) {
  return useQuery({
    queryKey: requestKeys.counts(),
    queryFn: () => api.get<RequestCounts>('/admin/requests/counts'),
    enabled,
  })
}

export function usePatchRequest() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: RequestPatch }) =>
      api.patch<AdminSeriesRequest>(`/admin/requests/${encodeURIComponent(id)}`, patch),
    onSuccess: () => invalidateRequests(client),
  })
}

export function useDeleteRequest() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/admin/requests/${encodeURIComponent(id)}`),
    onSuccess: () => invalidateRequests(client),
  })
}

// --- Display helpers -------------------------------------------------------------------------

/** i18n key for a status chip. One place, so the member's and the admin's screens agree. */
export function requestStatusKey(status: RequestStatus): string {
  return `requests.status.${status}`
}

/**
 * The external links a request or candidate carries, as label + href pairs.
 *
 * These are leads for the admin to open, never anything this app fetches. `mydramalist` and
 * `dramaboxdb` are included precisely because dramatarr cannot resolve them: for a lot of this
 * library they are the only page that describes the show at all.
 */
export function externalLinks(ids: RequestIds): { label: string; href: string }[] {
  const out: { label: string; href: string }[] = []
  if (ids.tmdbId) {
    const kind = ids.tmdbKind === 'movie' ? 'movie' : 'tv'
    out.push({ label: 'TMDB', href: `https://www.themoviedb.org/${kind}/${ids.tmdbId}` })
  }
  if (ids.imdbId) {
    out.push({ label: 'IMDb', href: `https://www.imdb.com/title/${ids.imdbId}/` })
  }
  if (ids.mydramalistId) {
    out.push({ label: 'MyDramaList', href: `https://mydramalist.com/${ids.mydramalistId}` })
  }
  if (ids.dramaboxdbId) {
    const slug = ids.dramaboxdbSlug ? `/${ids.dramaboxdbSlug}` : ''
    out.push({ label: 'DramaBoxDB', href: `https://www.dramaboxdb.com/movie/${ids.dramaboxdbId}${slug}` })
  }
  if (ids.wikipediaTitle) {
    const lang = ids.wikipediaLang || 'en'
    const page = encodeURIComponent(ids.wikipediaTitle.replace(/ /g, '_'))
    out.push({ label: 'Wikipedia', href: `https://${lang}.wikipedia.org/wiki/${page}` })
  }
  return out
}
