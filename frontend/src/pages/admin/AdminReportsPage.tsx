/** The reports explorer.
 *
 * Every report a member sends lands here. The list is a grid of cards an admin can scan at a
 * glance — the coloured edge is the priority, a closed card steps back — and the full report,
 * with its technical errors and the notes trail, opens in a dialog rather than unfolding in
 * place, so a long stack trace never pushes the rest of the queue off the screen.
 *
 * Deleting is only offered for closed reports, and the server enforces the same rule (409
 * `REPORT_NOT_CLOSED`): closing is the decision, deleting is housekeeping after it. Every
 * destructive action goes through a confirmation dialog, never `window.confirm`.
 */

import { useMemo, useRef, useState, type FormEvent, type MouseEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'

import { adminKeys } from '@/api/admin'
import { api, ApiRequestError } from '@/api/client'
import { Badge, type BadgeTone } from '@/components/Badge'
import { Button } from '@/components/Button'
import { Dialog } from '@/components/Dialog'
import { EmptyState } from '@/components/EmptyState'
import { ErrorState } from '@/components/ErrorState'
import { Input } from '@/components/Input'
import { Select } from '@/components/Select'
import { Spinner } from '@/components/Spinner'
import { Textarea } from '@/components/Textarea'
import { useToast } from '@/components/Toast'
import {
  BanIcon,
  CheckCircleIcon,
  ChevronRightIcon,
  ClockIcon,
  CopyIcon,
  InfoIcon,
  ReplayIcon,
  SearchIcon,
  ShieldIcon,
  TrashIcon,
} from '@/components/icons'

import styles from './AdminReportsPage.module.css'

const PRIORITIES = ['normal', 'high', 'urgent', 'critical'] as const
const CATEGORIES = ['error', 'feature', 'suggestion'] as const
const PAGE_SIZE = 50

type Priority = (typeof PRIORITIES)[number]
type Category = (typeof CATEGORIES)[number]
type StatusFilter = 'all' | 'open' | 'closed'

type Report = {
  id: string
  user_id: string | null
  reporter: string
  category: Category
  section: string
  message: string
  errors: { message: string; section: string; timestamp: string; comment: string }[]
  priority: Priority
  closed: boolean
  notes: { author: string; at: string; message: string }[]
  created_at: string
}
type Block = { id: string; email: string }
type Summary = { total: number; open: number; closed: number }
type ReportPatch = Partial<Pick<Report, 'priority' | 'closed'>> & { note?: string }

type Confirmation =
  | { kind: 'delete'; report: Report }
  | { kind: 'clear'; count: number }
  | { kind: 'block'; userId: string; email: string }
  | { kind: 'unblock'; id: string; email: string }

const PRIORITY_TONE: Record<Priority, BadgeTone> = {
  normal: 'neutral',
  high: 'info',
  urgent: 'warning',
  critical: 'danger',
}

const STATUS_LABEL = {
  total: 'reports.total',
  open: 'reports.filterOpen',
  closed: 'reports.filterClosed',
} as const

const CATEGORY_TONE: Record<Category, BadgeTone> = {
  error: 'danger',
  feature: 'accent',
  suggestion: 'info',
}

const reportKeys = {
  list: (before?: string) => ['reports', before] as const,
  summary: ['report-summary'] as const,
  blocks: ['report-blocks'] as const,
}

function matches(report: Report, needle: string): boolean {
  if (!needle) return true
  const haystack = [
    report.reporter,
    report.section,
    report.message,
    ...report.errors.flatMap((error) => [error.message, error.section, error.comment]),
  ]
  return haystack.some((value) => value.toLowerCase().includes(needle))
}

/** Clicks on a card open its details, except when they land on one of its own controls. */
function isInteractive(target: EventTarget): boolean {
  return target instanceof Element && target.closest('button, a, input, select, textarea, summary') !== null
}

export function AdminReportsPage() {
  const { t, i18n } = useTranslation()
  const toast = useToast()
  const queryClient = useQueryClient()

  const [before, setBefore] = useState<string>()
  const [status, setStatus] = useState<StatusFilter>('all')
  const [category, setCategory] = useState<Category | ''>('')
  const [priority, setPriority] = useState<Priority | ''>('')
  const [search, setSearch] = useState('')
  const [selected, setSelected] = useState<Report | null>(null)
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null)
  // A native modal <dialog> makes everything outside it inert, toasts included, so a failure
  // that happens inside one is reported inside it as well.
  const [detailsError, setDetailsError] = useState<{ reportId: string; message: string } | null>(null)
  const [confirmError, setConfirmError] = useState<string | null>(null)
  // Mutation callbacks are bound when the mutation starts; the ref says what is open *now*.
  const selectedId = useRef<string | null>(null)
  selectedId.current = selected?.id ?? null

  const openDetails = (report: Report) => {
    setDetailsError(null)
    setSelected(report)
  }
  const closeDetails = () => {
    setDetailsError(null)
    setSelected(null)
  }
  const askConfirmation = (next: Confirmation) => {
    setConfirmError(null)
    setConfirmation(next)
  }
  const closeConfirmation = () => {
    setConfirmError(null)
    setConfirmation(null)
  }

  const reports = useQuery({
    queryKey: reportKeys.list(before),
    queryFn: () => api.get<Report[]>('/admin/reports', { before }),
  })
  const summary = useQuery({
    queryKey: reportKeys.summary,
    queryFn: () => api.get<Summary>('/admin/reports/summary'),
  })
  const blocks = useQuery({
    queryKey: reportKeys.blocks,
    queryFn: () => api.get<Block[]>('/admin/reports/blocks'),
  })

  const formatDate = (value: string) => new Date(value).toLocaleString(i18n.language)
  const blockedIds = useMemo(() => new Set(blocks.data?.map((block) => block.id)), [blocks.data])

  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: ['reports'] }),
      queryClient.invalidateQueries({ queryKey: reportKeys.summary }),
      queryClient.invalidateQueries({ queryKey: reportKeys.blocks }),
      queryClient.invalidateQueries({ queryKey: adminKeys.stats() }),
    ])
  /** Backend codes map to `errors.<CODE>` when translated; anything else is the generic line. */
  const describe = (error: unknown) =>
    error instanceof ApiRequestError && i18n.exists(`errors.${error.code}`)
      ? t(`errors.${error.code}`)
      : t('reports.sendFailed')
  const failed = (error: unknown) => toast.show(describe(error), 'error')
  const confirmFailed = (error: unknown) => setConfirmError(describe(error))

  const patch = useMutation({
    mutationFn: ({ id, body }: { id: string; body: ReportPatch }) =>
      api.patch<Report>(`/admin/reports/${id}`, body),
    onSuccess: (updated) => {
      // Write the fresh row straight into the page that holds it, so the open dialog and the
      // card agree before the refetch lands.
      queryClient.setQueryData<Report[]>(reportKeys.list(before), (rows) =>
        rows?.map((row) => (row.id === updated.id ? updated : row)),
      )
      setSelected((current) => (current?.id === updated.id ? updated : current))
      void refresh()
    },
    onError: (error, { id }) => {
      if (selectedId.current === id) setDetailsError({ reportId: id, message: describe(error) })
      else failed(error)
    },
  })

  const remove = useMutation({
    mutationFn: (report: Report) => api.delete<{ ok: boolean }>(`/admin/reports/${report.id}`),
    onSuccess: (_, report) => {
      closeConfirmation()
      if (selectedId.current === report.id) closeDetails()
      // The cursor of an older page is a report id; deleting it would 404 the next fetch.
      if (before === report.id) setBefore(undefined)
      toast.show(t('reports.deleted'), 'success')
      void refresh()
    },
    onError: confirmFailed,
  })

  const clearClosed = useMutation({
    mutationFn: () => api.delete<{ deleted: number }>('/admin/reports/closed'),
    onSuccess: ({ deleted }) => {
      closeConfirmation()
      setSelected((current) => (current?.closed ? null : current))
      setDetailsError(null)
      setBefore(undefined)
      toast.show(t('reports.cleared', { count: deleted }), 'success')
      void refresh()
    },
    onError: confirmFailed,
  })

  const block = useMutation({
    mutationFn: ({ userId }: { userId: string; email: string }) =>
      api.put(`/admin/reports/blocks/${userId}`),
    onSuccess: (_, { email }) => {
      closeConfirmation()
      toast.show(t('reports.blockedToast', { email }), 'success')
      void refresh()
    },
    onError: confirmFailed,
  })

  const unblock = useMutation({
    mutationFn: ({ id }: { id: string; email: string }) => api.delete(`/admin/reports/blocks/${id}`),
    onSuccess: (_, { email }) => {
      closeConfirmation()
      toast.show(t('reports.unblockedToast', { email }), 'success')
      void refresh()
    },
    onError: confirmFailed,
  })

  /** Resolves to whether the change was saved; the failure is reported by `onError`. */
  const update = (report: Report, body: ReportPatch, success?: string): Promise<boolean> => {
    if (selectedId.current === report.id) setDetailsError(null)
    return patch.mutateAsync({ id: report.id, body }).then(
      () => {
        if (success) toast.show(success, 'success')
        return true
      },
      () => false,
    )
  }

  const toggleClosed = (report: Report) =>
    void update(report, { closed: !report.closed }, t(report.closed ? 'reports.reopened' : 'reports.closedToast'))

  /** Only offered from the details dialog, so a failure is shown there. */
  async function copyJson(report: Report) {
    setDetailsError(null)
    try {
      await navigator.clipboard.writeText(JSON.stringify(report, null, 2))
      toast.show(t('reports.copied'), 'success')
    } catch {
      if (selectedId.current === report.id) {
        setDetailsError({ reportId: report.id, message: t('reports.copyFailed') })
      } else {
        toast.show(t('reports.copyFailed'), 'error')
      }
    }
  }

  const needle = search.trim().toLowerCase()
  const rows = reports.data ?? []
  const visible = rows.filter(
    (report) =>
      (status === 'all' || report.closed === (status === 'closed')) &&
      (!category || report.category === category) &&
      (!priority || report.priority === priority) &&
      matches(report, needle),
  )
  const filtered = status !== 'all' || Boolean(category) || Boolean(priority) || Boolean(needle)
  const clearFilters = () => {
    setStatus('all')
    setCategory('')
    setPriority('')
    setSearch('')
  }

  const closedCount = summary.data?.closed ?? 0
  // The dialog follows the cached row, so a refetch after any mutation is what it shows.
  const live = selected ? (rows.find((row) => row.id === selected.id) ?? selected) : null
  const patchingId = patch.isPending ? patch.variables?.id : undefined

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <div className={styles.heading}>
          <h1 className={styles.title}>
            <InfoIcon aria-hidden="true" />
            {t('reports.explorer')}
          </h1>
          <p className={styles.intro}>{t('reports.intro')}</p>
          <div className={styles.headerActions}>
            <Button
              variant="danger"
              size="sm"
              disabled={!summary.data || closedCount === 0}
              onClick={() => askConfirmation({ kind: 'clear', count: closedCount })}
            >
              <TrashIcon size="1em" aria-hidden="true" />
              {t('reports.clearClosed', { count: closedCount })}
            </Button>
          </div>
        </div>

        <dl className={styles.summary} aria-label={t('reports.summaryLabel')}>
          {(['total', 'open', 'closed'] as const).map((key) => (
            <div key={key} className={styles.summaryCell}>
              <dt className={styles.summaryLabel}>
                <span
                  className={[styles.dot, key === 'open' && styles.dotOpen, key === 'closed' && styles.dotClosed]
                    .filter(Boolean)
                    .join(' ')}
                  aria-hidden="true"
                />
                {t(STATUS_LABEL[key])}
              </dt>
              <dd className={styles.summaryValue} data-testid={`summary-${key}`}>
                {summary.data ? summary.data[key] : '—'}
              </dd>
            </div>
          ))}
        </dl>
      </header>

      <div className={styles.toolbar}>
        <div className={styles.filters} role="group" aria-label={t('reports.filterStatus')}>
          {(['all', 'open', 'closed'] as const).map((value) => (
            <button
              key={value}
              type="button"
              className={styles.filter}
              aria-pressed={status === value}
              onClick={() => setStatus(value)}
            >
              {value === 'all' ? t('common.all') : t(STATUS_LABEL[value])}
            </button>
          ))}
        </div>
        <div className={styles.selects}>
          <Select
            aria-label={t('reports.category')}
            value={category}
            onChange={(event) => setCategory(event.target.value as Category | '')}
          >
            <option value="">{t('reports.allCategories')}</option>
            {CATEGORIES.map((value) => (
              <option key={value} value={value}>{t(`reports.${value}`)}</option>
            ))}
          </Select>
          <Select
            aria-label={t('reports.priority')}
            value={priority}
            onChange={(event) => setPriority(event.target.value as Priority | '')}
          >
            <option value="">{t('reports.allPriorities')}</option>
            {PRIORITIES.map((value) => (
              <option key={value} value={value}>{t(`reports.${value}`)}</option>
            ))}
          </Select>
        </div>
        <div className={styles.search}>
          <SearchIcon className={styles.searchIcon} size="1rem" aria-hidden="true" />
          <Input
            type="search"
            className={styles.searchInput}
            aria-label={t('reports.search')}
            placeholder={t('reports.searchPlaceholder')}
            value={search}
            onChange={(event) => setSearch(event.target.value)}
          />
        </div>
        {rows.length === PAGE_SIZE || before ? (
          <p className={styles.scopeHint}>{t('reports.filterScope')}</p>
        ) : null}
      </div>

      <details className={styles.blocked}>
        <summary className={styles.blockedSummary}>
          <ShieldIcon size="1.1em" aria-hidden="true" />
          {t('reports.blockedUsers')}
          {blocks.data ? <Badge tone={blocks.data.length ? 'warning' : 'neutral'}>{blocks.data.length}</Badge> : null}
          <ChevronRightIcon className={styles.chevron} size="1em" aria-hidden="true" />
        </summary>
        <div className={styles.blockedBody}>
          {blocks.isError ? <ErrorState error={blocks.error} onRetry={() => void blocks.refetch()} /> : null}
          {blocks.data?.length === 0 ? <p className={styles.muted}>{t('reports.noBlocked')}</p> : null}
          {blocks.data?.length ? (
            <ul className={styles.blockedList}>
              {blocks.data.map((item) => (
                <li key={item.id} className={styles.blockedRow}>
                  <span>{item.email}</span>
                  <Button
                    size="sm"
                    onClick={() => askConfirmation({ kind: 'unblock', id: item.id, email: item.email })}
                  >
                    {t('reports.unblock')}
                  </Button>
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      </details>

      {reports.isLoading ? <Spinner label={t('common.loading')} /> : null}
      {reports.isError ? (
        <div className={styles.listError}>
          <ErrorState error={reports.error} onRetry={() => void reports.refetch()} />
          {/* An older page is anchored on a report id; if someone else deleted that report the
              page can never load again, so the way back is offered right here. */}
          {before ? (
            <Button size="sm" onClick={() => setBefore(undefined)}>{t('reports.newest')}</Button>
          ) : null}
        </div>
      ) : null}

      {reports.data && rows.length === 0 ? (
        <EmptyState
          icon={<CheckCircleIcon size="2rem" />}
          title={t('reports.emptyTitle')}
          description={t('reports.emptyHint')}
        />
      ) : null}
      {rows.length > 0 && visible.length === 0 ? (
        <EmptyState
          icon={<SearchIcon size="2rem" />}
          title={t('reports.emptyFiltered')}
          action={filtered ? <Button size="sm" onClick={clearFilters}>{t('reports.clearFilters')}</Button> : undefined}
        />
      ) : null}

      {visible.length > 0 ? (
        <ul className={styles.grid} aria-label={t('reports.explorer')}>
          {visible.map((report) => (
            <li key={report.id}>
              <ReportCard
                report={report}
                busy={patchingId === report.id}
                formatDate={formatDate}
                onOpen={() => openDetails(report)}
                onToggle={() => toggleClosed(report)}
                onDelete={() => askConfirmation({ kind: 'delete', report })}
              />
            </li>
          ))}
        </ul>
      ) : null}

      <div className={styles.pager}>
        {before && !reports.isError ? (
          <Button onClick={() => setBefore(undefined)}>{t('reports.newest')}</Button>
        ) : null}
        {rows.length === PAGE_SIZE ? (
          <Button onClick={() => setBefore(rows.at(-1)?.id)}>{t('reports.older')}</Button>
        ) : null}
      </div>

      <ReportDetails
        report={live}
        busy={patchingId !== undefined && patchingId === live?.id}
        blocked={Boolean(live?.user_id && blockedIds.has(live.user_id))}
        error={detailsError && detailsError.reportId === live?.id ? detailsError.message : null}
        formatDate={formatDate}
        onClose={closeDetails}
        onUpdate={(body, success) => (live ? update(live, body, success) : Promise.resolve(false))}
        onToggle={() => live && toggleClosed(live)}
        onCopy={() => live && void copyJson(live)}
        onBlock={() =>
          live?.user_id && askConfirmation({ kind: 'block', userId: live.user_id, email: live.reporter })
        }
        onDelete={() => live && askConfirmation({ kind: 'delete', report: live })}
      />

      <ConfirmDialog
        confirmation={confirmation}
        pending={remove.isPending || clearClosed.isPending || block.isPending || unblock.isPending}
        error={confirmError}
        onCancel={closeConfirmation}
        onConfirm={() => {
          if (!confirmation) return
          setConfirmError(null)
          if (confirmation.kind === 'delete') remove.mutate(confirmation.report)
          else if (confirmation.kind === 'clear') clearClosed.mutate()
          else if (confirmation.kind === 'block') block.mutate(confirmation)
          else unblock.mutate(confirmation)
        }}
      />
    </div>
  )
}

// --- One card -----------------------------------------------------------------------------------

function ReportCard({
  report,
  busy,
  formatDate,
  onOpen,
  onToggle,
  onDelete,
}: {
  report: Report
  busy: boolean
  formatDate: (value: string) => string
  onOpen: () => void
  onToggle: () => void
  onDelete: () => void
}) {
  const { t } = useTranslation()
  const headingId = `report-${report.id}`
  const className = [styles.card, report.closed ? styles.closedCard : styles[report.priority]]
    .filter(Boolean)
    .join(' ')

  return (
    <article
      className={className}
      aria-labelledby={headingId}
      data-testid="report-card"
      onClick={(event: MouseEvent) => {
        if (!isInteractive(event.target)) onOpen()
      }}
    >
      <h2 id={headingId} className="sr-only">
        {t(`reports.${report.category}`)} · {report.reporter}
      </h2>
      <div className={styles.cardTop}>
        <Badge tone={CATEGORY_TONE[report.category]}>{t(`reports.${report.category}`)}</Badge>
        <StatusBadge closed={report.closed} />
        <Badge tone={PRIORITY_TONE[report.priority]}>{t(`reports.${report.priority}`)}</Badge>
        <time className={styles.cardTime} dateTime={report.created_at}>{formatDate(report.created_at)}</time>
      </div>
      <div className={styles.cardMeta}>
        <span className={styles.reporter}>{report.reporter}</span>
        {report.section ? <span className={styles.sectionTag}>{report.section}</span> : null}
      </div>
      <p className={report.message ? styles.preview : `${styles.preview} ${styles.previewEmpty}`}>
        {report.message || t('reports.noMessage')}
      </p>
      <div className={styles.cardFooter}>
        <div className={styles.counts}>
          {report.errors.length > 0 ? (
            <Badge tone="danger">{t('reports.errorsCount', { count: report.errors.length })}</Badge>
          ) : null}
          {report.notes.length > 0 ? (
            <Badge>{t('reports.notesCount', { count: report.notes.length })}</Badge>
          ) : null}
        </div>
        <div className={styles.cardActions}>
          <Button size="sm" variant="ghost" onClick={onOpen}>{t('reports.viewDetails')}</Button>
          <Button size="sm" disabled={busy} onClick={onToggle}>
            {report.closed ? <ReplayIcon size="1em" aria-hidden="true" /> : <CheckCircleIcon size="1em" aria-hidden="true" />}
            {t(report.closed ? 'reports.reopen' : 'reports.close')}
          </Button>
          {report.closed ? (
            <Button size="sm" variant="danger" onClick={onDelete}>
              <TrashIcon size="1em" aria-hidden="true" />
              {t('common.delete')}
            </Button>
          ) : null}
        </div>
      </div>
    </article>
  )
}

function StatusBadge({ closed }: { closed: boolean }) {
  const { t } = useTranslation()
  return (
    <Badge tone={closed ? 'success' : 'warning'}>
      {closed ? <CheckCircleIcon size="1em" aria-hidden="true" /> : <ClockIcon size="1em" aria-hidden="true" />}
      {t(closed ? 'reports.closed' : 'reports.open')}
    </Badge>
  )
}

// --- Details --------------------------------------------------------------------------------

function ReportDetails({
  report,
  busy,
  blocked,
  error,
  formatDate,
  onClose,
  onUpdate,
  onToggle,
  onCopy,
  onBlock,
  onDelete,
}: {
  report: Report | null
  busy: boolean
  blocked: boolean
  error: string | null
  formatDate: (value: string) => string
  onClose: () => void
  onUpdate: (body: ReportPatch, success?: string) => Promise<boolean>
  onToggle: () => void
  onCopy: () => void
  onBlock: () => void
  onDelete: () => void
}) {
  const { t } = useTranslation()
  // Drafts are keyed by report. A save that completes after the admin has moved on to another
  // report can only clear the draft it was submitted from, never the one in front of them.
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const note = report ? (drafts[report.id] ?? '') : ''
  const setNote = (value: string) => {
    if (!report) return
    const id = report.id
    setDrafts((current) => ({ ...current, [id]: value }))
  }

  const submitNote = (event: FormEvent) => {
    event.preventDefault()
    const message = note.trim()
    if (!message || !report) return
    const submittedReportId = report.id
    const submitted = note
    // Keep the draft when the save fails, so nothing typed is lost to a network hiccup — and
    // keep it too if it was edited while the save was in flight.
    void onUpdate({ note: message }, t('reports.noteAdded')).then((saved) => {
      if (!saved) return
      setDrafts((current) => {
        if (current[submittedReportId] !== submitted) return current
        const next = { ...current }
        delete next[submittedReportId]
        return next
      })
    })
  }

  const priorityId = `report-priority-${report?.id ?? 'none'}`
  const noteId = `report-note-${report?.id ?? 'none'}`

  return (
    <Dialog
      open={report !== null}
      onClose={onClose}
      size="lg"
      title={t('reports.details')}
      description={report ? `${t(`reports.${report.category}`)} · ${report.reporter}` : undefined}
      footer={
        report ? (
          <div className={styles.footer}>
            <div className={styles.footerGroup}>
              <Button size="sm" onClick={onCopy}>
                <CopyIcon size="1em" aria-hidden="true" />
                {t('reports.copyJson')}
              </Button>
              {report.user_id && !blocked ? (
                <Button size="sm" onClick={onBlock}>
                  <BanIcon size="1em" aria-hidden="true" />
                  {t('reports.block')}
                </Button>
              ) : null}
            </div>
            <div className={styles.footerGroup}>
              {report.closed ? (
                <Button size="sm" variant="danger" onClick={onDelete}>
                  <TrashIcon size="1em" aria-hidden="true" />
                  {t('common.delete')}
                </Button>
              ) : null}
              <Button size="sm" variant="primary" loading={busy} onClick={onToggle}>
                {t(report.closed ? 'reports.reopen' : 'reports.close')}
              </Button>
            </div>
          </div>
        ) : undefined
      }
    >
      {report ? (
        <div className={styles.details}>
          {error ? <InlineError message={error} /> : null}
          <div className={styles.metaGrid}>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>{t('reports.status')}</span>
              <span className={styles.metaValue}>
                <Badge tone={CATEGORY_TONE[report.category]}>{t(`reports.${report.category}`)}</Badge>
                <StatusBadge closed={report.closed} />
              </span>
            </div>
            <div className={styles.metaItem}>
              <label className={styles.metaLabel} htmlFor={priorityId}>{t('reports.priority')}</label>
              <Select
                id={priorityId}
                value={report.priority}
                disabled={busy}
                onChange={(event) =>
                  void onUpdate({ priority: event.target.value as Priority }, t('reports.updated'))
                }
              >
                {PRIORITIES.map((value) => (
                  <option key={value} value={value}>{t(`reports.${value}`)}</option>
                ))}
              </Select>
            </div>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>{t('reports.reporter')}</span>
              <span className={styles.metaValue}>{report.reporter}</span>
            </div>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>{t('reports.section')}</span>
              <span className={styles.metaValue}>
                <span className={styles.sectionTag}>{report.section || '—'}</span>
              </span>
            </div>
            <div className={styles.metaItem}>
              <span className={styles.metaLabel}>{t('reports.createdAt')}</span>
              <time className={styles.metaValue} dateTime={report.created_at}>{formatDate(report.created_at)}</time>
            </div>
          </div>

          <section className={styles.block}>
            <h3 className={styles.blockTitle}>{t('reports.message')}</h3>
            {report.message ? (
              <p className={styles.message} data-selectable>{report.message}</p>
            ) : (
              <p className={styles.muted}>{t('reports.noMessage')}</p>
            )}
          </section>

          {report.errors.length > 0 ? (
            <section className={styles.block}>
              <h3 className={styles.blockTitle}>
                {t('reports.technicalErrors')}
                <Badge tone="danger">{report.errors.length}</Badge>
              </h3>
              <ol className={styles.errorList}>
                {report.errors.map((error, index) => (
                  <li key={index} className={styles.errorItem}>
                    <div className={styles.errorHead}>
                      <span className={styles.sectionTag}>{error.section || '—'}</span>
                      <time dateTime={error.timestamp}>{formatDate(error.timestamp)}</time>
                    </div>
                    <pre className={styles.pre} data-selectable>{error.message}</pre>
                    {error.comment ? <p className={styles.errorComment}>{error.comment}</p> : null}
                  </li>
                ))}
              </ol>
            </section>
          ) : null}

          <section className={styles.block}>
            <h3 className={styles.blockTitle}>{t('reports.notes')}</h3>
            {report.notes.length === 0 ? (
              <p className={styles.muted}>{t('reports.noNotes')}</p>
            ) : (
              <ol className={styles.timeline}>
                {report.notes.map((item, index) => (
                  <li key={index} className={styles.noteItem}>
                    <span className={styles.noteHead}>
                      <span className={styles.noteAuthor}>{item.author}</span>
                      <time dateTime={item.at}>{formatDate(item.at)}</time>
                    </span>
                    <span className={styles.noteMessage}>{item.message}</span>
                  </li>
                ))}
              </ol>
            )}
            <form className={styles.noteForm} onSubmit={submitNote}>
              <label className={styles.label} htmlFor={noteId}>{t('reports.note')}</label>
              <Textarea
                id={noteId}
                rows={3}
                maxLength={2000}
                placeholder={t('reports.notePlaceholder')}
                value={note}
                onChange={(event) => setNote(event.target.value)}
              />
              <div className={styles.noteFormActions}>
                <Button size="sm" type="submit" disabled={busy || !note.trim()}>
                  {t('reports.addNote')}
                </Button>
              </div>
            </form>
          </section>
        </div>
      ) : null}
    </Dialog>
  )
}

// --- Confirmations ------------------------------------------------------------------------

function ConfirmDialog({
  confirmation,
  pending,
  error,
  onCancel,
  onConfirm,
}: {
  confirmation: Confirmation | null
  pending: boolean
  error: string | null
  onCancel: () => void
  onConfirm: () => void
}) {
  const { t } = useTranslation()

  let title = ''
  let body = ''
  let action = ''
  if (confirmation?.kind === 'delete') {
    title = t('reports.deleteTitle')
    body = t('reports.deleteBody', { reporter: confirmation.report.reporter })
    action = t('common.delete')
  } else if (confirmation?.kind === 'clear') {
    title = t('reports.clearTitle')
    body = t('reports.clearBody', { count: confirmation.count })
    action = t('reports.clearConfirm', { count: confirmation.count })
  } else if (confirmation?.kind === 'block') {
    title = t('reports.blockTitle')
    body = t('reports.blockBody', { email: confirmation.email })
    action = t('reports.block')
  } else if (confirmation?.kind === 'unblock') {
    title = t('reports.unblockTitle')
    body = t('reports.unblockBody', { email: confirmation.email })
    action = t('reports.unblock')
  }
  const destructive = confirmation?.kind === 'delete' || confirmation?.kind === 'clear' || confirmation?.kind === 'block'

  return (
    <Dialog
      open={confirmation !== null}
      onClose={onCancel}
      size="sm"
      title={title}
      footer={
        <div className={styles.confirmFooter}>
          <Button size="sm" onClick={onCancel} disabled={pending}>{t('common.cancel')}</Button>
          <Button size="sm" variant={destructive ? 'danger' : 'primary'} loading={pending} onClick={onConfirm}>
            {action}
          </Button>
        </div>
      }
    >
      <div className={styles.confirmBody}>
        {error ? <InlineError message={error} /> : null}
        <p>{body}</p>
      </div>
    </Dialog>
  )
}

/** A failure shown inside a modal dialog, where the page's toasts sit in the inert background. */
function InlineError({ message }: { message: string }) {
  return (
    <div className={styles.inlineError} role="alert">
      <InfoIcon className={styles.inlineErrorIcon} size="1.1em" aria-hidden="true" />
      <span>{message}</span>
    </div>
  )
}
