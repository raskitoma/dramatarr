// @vitest-environment jsdom
/**
 * The reports explorer: counters, filters, the details dialog and the two ways to delete.
 *
 * The API is a small stateful fake rather than a set of canned responses, so every assertion
 * after a mutation is about what the page shows once its queries refetch — which is the part
 * that breaks when an invalidation key drifts. Real Spanish translations are loaded, so each
 * query names the string an admin actually reads.
 */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { ToastProvider } from '@/components/Toast'
import { setupI18n } from '@/i18n'

type Row = {
  id: string
  user_id: string | null
  reporter: string
  category: string
  section: string
  message: string
  errors: { message: string; section: string; timestamp: string; comment: string }[]
  priority: string
  closed: boolean
  notes: { author: string; at: string; message: string }[]
  created_at: string
}

const server = vi.hoisted(() => ({
  reports: [] as unknown[],
  get: vi.fn(),
  patch: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}))

vi.mock('@/api/client', async (original) => ({
  ...(await original<typeof import('@/api/client')>()),
  api: { get: server.get, patch: server.patch, put: server.put, delete: server.delete },
}))

const { AdminReportsPage } = await import('./AdminReportsPage')

const OPEN: Row = {
  id: 'r-open',
  user_id: 'u-viewer',
  reporter: 'ana@casa.example',
  category: 'error',
  section: '/library',
  message: 'The library page goes blank after the third scroll and never recovers on its own.',
  errors: [
    {
      message: 'TypeError: cannot read properties of undefined',
      section: '/library',
      timestamp: '2026-12-20T10:00:00Z',
      comment: 'Happens on the tablet',
    },
  ],
  priority: 'urgent',
  closed: false,
  notes: [{ author: 'admin@casa.example', at: '2026-12-20T11:00:00Z', message: 'Looking into it' }],
  created_at: '2026-12-20T09:00:00Z',
}

const CLOSED: Row = {
  id: 'r-closed',
  user_id: 'u-other',
  reporter: 'beto@casa.example',
  category: 'feature',
  section: '/search',
  message: 'Sort search results by year',
  errors: [],
  priority: 'normal',
  closed: true,
  notes: [],
  created_at: '2026-12-19T09:00:00Z',
}

const rows = () => server.reports as Row[]
const clone = (row: Row): Row => JSON.parse(JSON.stringify(row)) as Row

function installServer(initial: Row[]) {
  server.reports = initial.map(clone)
  server.get.mockImplementation(async (path: string) => {
    if (path === '/admin/reports') return rows().map(clone)
    if (path === '/admin/reports/blocks') return []
    if (path === '/admin/reports/summary') {
      const closed = rows().filter((row) => row.closed).length
      return { total: rows().length, open: rows().length - closed, closed }
    }
    throw new Error(`unexpected GET ${path}`)
  })
  server.patch.mockImplementation(async (path: string, body: { note?: string; closed?: boolean; priority?: string }) => {
    const row = rows().find((item) => path === `/admin/reports/${item.id}`)
    if (!row) throw new Error(`unexpected PATCH ${path}`)
    if (body.closed !== undefined) row.closed = body.closed
    if (body.priority !== undefined) row.priority = body.priority
    if (body.note) row.notes.push({ author: 'admin@casa.example', at: '2026-12-21T08:00:00Z', message: body.note })
    return clone(row)
  })
  server.delete.mockImplementation(async (path: string) => {
    if (path === '/admin/reports/closed') {
      const before = rows().length
      server.reports = rows().filter((row) => !row.closed)
      return { deleted: before - rows().length }
    }
    const row = rows().find((item) => path === `/admin/reports/${item.id}`)
    if (!row) throw new Error(`unexpected DELETE ${path}`)
    server.reports = rows().filter((item) => item !== row)
    return { ok: true }
  })
}

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <AdminReportsPage />
      </ToastProvider>
    </QueryClientProvider>,
  )
}

/** The card a reporter's report renders as. */
function cardFor(reporter: string): HTMLElement {
  const card = screen.getByText(reporter).closest('article')
  expect(card, `${reporter} should have a card`).toBeTruthy()
  return card as HTMLElement
}

async function summaryIs(total: number, open: number, closed: number) {
  await waitFor(() => {
    expect(screen.getByTestId('summary-total').textContent).toBe(String(total))
    expect(screen.getByTestId('summary-open').textContent).toBe(String(open))
    expect(screen.getByTestId('summary-closed').textContent).toBe(String(closed))
  })
}

const detailsDialog = () => screen.queryByRole('dialog', { name: 'Detalles del reporte' })

/** Waits until the details dialog is open, failing rather than resolving to null. */
const openDetails = () =>
  waitFor(() => {
    const node = detailsDialog()
    if (!node) throw new Error('the details dialog is not open')
    return node
  })

beforeAll(async () => {
  await setupI18n('es')
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true
  }
  HTMLDialogElement.prototype.close = function () {
    this.open = false
  }
})

beforeEach(() => {
  vi.clearAllMocks()
  installServer([OPEN, CLOSED])
})

afterEach(cleanup)

describe('AdminReportsPage', () => {
  it('renders the explorer, its counters and its filters', async () => {
    renderPage()

    expect(screen.getByRole('heading', { level: 1, name: 'Explorador de reportes' })).toBeTruthy()
    await summaryIs(2, 1, 1)
    await waitFor(() => expect(screen.getAllByTestId('report-card')).toHaveLength(2))

    const status = screen.getByRole('group', { name: 'Filtrar por estado' })
    fireEvent.click(within(status).getByRole('button', { name: 'Cerrados' }))
    expect(screen.getAllByTestId('report-card')).toHaveLength(1)
    expect(screen.queryByText(OPEN.reporter)).toBeNull()
    fireEvent.click(within(status).getByRole('button', { name: 'Todos' }))

    fireEvent.change(screen.getByRole('combobox', { name: 'Tipo de reporte' }), { target: { value: 'error' } })
    expect(screen.getAllByTestId('report-card')).toHaveLength(1)
    expect(screen.getByText(OPEN.reporter)).toBeTruthy()
    fireEvent.change(screen.getByRole('combobox', { name: 'Tipo de reporte' }), { target: { value: '' } })

    // The search also reaches inside technical error messages, not only the visible text.
    fireEvent.change(screen.getByRole('searchbox', { name: 'Buscar reportes' }), {
      target: { value: 'cannot read properties' },
    })
    expect(screen.getAllByTestId('report-card')).toHaveLength(1)
    expect(screen.getByText(OPEN.reporter)).toBeTruthy()

    fireEvent.change(screen.getByRole('searchbox', { name: 'Buscar reportes' }), {
      target: { value: 'nothing matches this' },
    })
    expect(screen.queryAllByTestId('report-card')).toHaveLength(0)
    expect(screen.getByText('Ningún reporte coincide con estos filtros.')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Limpiar filtros' }))
    expect(screen.getAllByTestId('report-card')).toHaveLength(2)
  })

  it('opens the details dialog, shows everything, adds a note and closes', async () => {
    renderPage()
    await waitFor(() => expect(screen.getByText(OPEN.reporter)).toBeTruthy())

    // A click anywhere on the card that is not one of its buttons opens the report.
    fireEvent.click(within(cardFor(OPEN.reporter)).getByText(OPEN.message))
    const dialog = await openDetails()

    expect(within(dialog).getByText(OPEN.message)).toBeTruthy()
    expect(within(dialog).getByText(OPEN.errors[0]!.message)).toBeTruthy()
    expect(within(dialog).getByText('Happens on the tablet')).toBeTruthy()
    expect(within(dialog).getByText('Looking into it')).toBeTruthy()
    expect((within(dialog).getByRole('combobox', { name: 'Prioridad' }) as HTMLSelectElement).value).toBe('urgent')

    const add = within(dialog).getByRole('button', { name: 'Agregar nota' }) as HTMLButtonElement
    expect(add.disabled).toBe(true)
    fireEvent.change(within(dialog).getByLabelText('Nota de avance'), { target: { value: 'Fixed in the next build' } })
    fireEvent.click(add)

    await waitFor(() =>
      expect(server.patch).toHaveBeenCalledWith('/admin/reports/r-open', { note: 'Fixed in the next build' }),
    )
    // The dialog follows the fresh row: the new note shows up and the draft is cleared.
    await waitFor(() => expect(within(dialog).getByText('Fixed in the next build')).toBeTruthy())
    expect((within(dialog).getByLabelText('Nota de avance') as HTMLTextAreaElement).value).toBe('')

    fireEvent.click(within(dialog).getByRole('button', { name: 'Cerrar' }))
    await waitFor(() => expect(detailsDialog()).toBeNull())
  })

  it('opens details from the “View details” button too', async () => {
    renderPage()
    await waitFor(() => expect(screen.getByText(CLOSED.reporter)).toBeTruthy())
    fireEvent.click(within(cardFor(CLOSED.reporter)).getByRole('button', { name: 'Ver detalles' }))
    const dialog = await openDetails()
    expect(within(dialog).getByText(CLOSED.message)).toBeTruthy()
  })

  it('deletes a single closed report through a confirmation dialog', async () => {
    renderPage()
    await summaryIs(2, 1, 1)
    await waitFor(() => expect(screen.getByText(CLOSED.reporter)).toBeTruthy())

    fireEvent.click(within(cardFor(CLOSED.reporter)).getByRole('button', { name: 'Eliminar' }))
    const confirm = await screen.findByRole('dialog', { name: '¿Eliminar este reporte?' })
    expect(server.delete).not.toHaveBeenCalled()
    expect(within(confirm).getByText(/beto@casa\.example/)).toBeTruthy()

    fireEvent.click(within(confirm).getByRole('button', { name: 'Eliminar' }))

    await waitFor(() => expect(server.delete).toHaveBeenCalledWith('/admin/reports/r-closed'))
    await waitFor(() => expect(screen.queryByText(CLOSED.reporter)).toBeNull())
    await summaryIs(1, 1, 0)
    expect(screen.queryByRole('dialog', { name: '¿Eliminar este reporte?' })).toBeNull()
  })

  it('deletes a closed report from its details dialog and closes it', async () => {
    renderPage()
    await waitFor(() => expect(screen.getByText(CLOSED.reporter)).toBeTruthy())
    fireEvent.click(within(cardFor(CLOSED.reporter)).getByText(CLOSED.message))
    const dialog = await openDetails()

    fireEvent.click(within(dialog).getByRole('button', { name: 'Eliminar' }))
    const confirm = await screen.findByRole('dialog', { name: '¿Eliminar este reporte?' })
    fireEvent.click(within(confirm).getByRole('button', { name: 'Eliminar' }))

    await waitFor(() => expect(server.delete).toHaveBeenCalledWith('/admin/reports/r-closed'))
    await waitFor(() => expect(detailsDialog()).toBeNull())
  })

  it('cancelling the confirmation deletes nothing', async () => {
    renderPage()
    await waitFor(() => expect(screen.getByText(CLOSED.reporter)).toBeTruthy())
    fireEvent.click(within(cardFor(CLOSED.reporter)).getByRole('button', { name: 'Eliminar' }))
    const confirm = await screen.findByRole('dialog', { name: '¿Eliminar este reporte?' })
    fireEvent.click(within(confirm).getByRole('button', { name: 'Cancelar' }))
    await waitFor(() => expect(screen.queryByRole('dialog', { name: '¿Eliminar este reporte?' })).toBeNull())
    expect(server.delete).not.toHaveBeenCalled()
    expect(screen.getByText(CLOSED.reporter)).toBeTruthy()
  })

  it('never offers delete for an open report, on the card or in the dialog', async () => {
    renderPage()
    await waitFor(() => expect(screen.getByText(OPEN.reporter)).toBeTruthy())

    const card = cardFor(OPEN.reporter)
    expect(within(card).queryByRole('button', { name: 'Eliminar' })).toBeNull()
    expect(within(card).getByRole('button', { name: 'Cerrar reporte' })).toBeTruthy()

    fireEvent.click(within(card).getByRole('button', { name: 'Ver detalles' }))
    const dialog = await openDetails()
    expect(within(dialog).queryByRole('button', { name: 'Eliminar' })).toBeNull()
    expect(within(dialog).getByRole('button', { name: 'Bloquear reportes' })).toBeTruthy()
  })

  it('clears every closed report through a confirmation dialog', async () => {
    installServer([OPEN, CLOSED, { ...CLOSED, id: 'r-closed-2', reporter: 'caro@casa.example' }])
    renderPage()
    await summaryIs(3, 1, 2)

    const clear = screen.getByRole('button', { name: 'Borrar cerrados (2)' }) as HTMLButtonElement
    expect(clear.disabled).toBe(false)
    fireEvent.click(clear)

    const confirm = await screen.findByRole('dialog', { name: '¿Borrar los reportes cerrados?' })
    expect(server.delete).not.toHaveBeenCalled()
    fireEvent.click(within(confirm).getByRole('button', { name: 'Eliminar 2 reportes' }))

    await waitFor(() => expect(server.delete).toHaveBeenCalledWith('/admin/reports/closed'))
    await summaryIs(1, 1, 0)
    await waitFor(() => expect(screen.queryByText(CLOSED.reporter)).toBeNull())
    expect(screen.queryByText('caro@casa.example')).toBeNull()
    expect(screen.getByText(OPEN.reporter)).toBeTruthy()

    const after = screen.getByRole('button', { name: 'Borrar cerrados (0)' }) as HTMLButtonElement
    expect(after.disabled).toBe(true)
  })

  it('shows a failed note save inside the details dialog and keeps the draft', async () => {
    server.patch.mockRejectedValueOnce(new Error('offline'))
    renderPage()
    await waitFor(() => expect(screen.getByText(OPEN.reporter)).toBeTruthy())
    fireEvent.click(within(cardFor(OPEN.reporter)).getByRole('button', { name: 'Ver detalles' }))
    const dialog = await openDetails()

    fireEvent.change(within(dialog).getByLabelText('Nota de avance'), { target: { value: 'Will not save' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Agregar nota' }))

    // The toast sits in the inert background of a modal dialog; the alert must be inside it.
    const alert = await within(dialog).findByRole('alert')
    expect(alert.textContent).toBe('No se pudo completar la acción. Intenta de nuevo.')
    expect((within(dialog).getByLabelText('Nota de avance') as HTMLTextAreaElement).value).toBe('Will not save')

    // A new attempt clears the stale error before it starts.
    fireEvent.click(within(dialog).getByRole('button', { name: 'Agregar nota' }))
    await waitFor(() => expect(within(dialog).getByText('Will not save', { selector: 'span' })).toBeTruthy())
    expect(within(dialog).queryByRole('alert')).toBeNull()
  })

  it('shows a failed delete inside its confirmation dialog, and clears it on close', async () => {
    server.delete.mockRejectedValueOnce(new Error('offline'))
    renderPage()
    await waitFor(() => expect(screen.getByText(CLOSED.reporter)).toBeTruthy())

    fireEvent.click(within(cardFor(CLOSED.reporter)).getByRole('button', { name: 'Eliminar' }))
    const confirm = await screen.findByRole('dialog', { name: '¿Eliminar este reporte?' })
    fireEvent.click(within(confirm).getByRole('button', { name: 'Eliminar' }))

    const alert = await within(confirm).findByRole('alert')
    expect(alert.textContent).toBe('No se pudo completar la acción. Intenta de nuevo.')
    // The dialog stays open so the admin can retry or cancel; the report is still there.
    expect(screen.getByRole('dialog', { name: '¿Eliminar este reporte?' })).toBeTruthy()

    fireEvent.click(within(confirm).getByRole('button', { name: 'Cancelar' }))
    await waitFor(() => expect(screen.queryByRole('dialog', { name: '¿Eliminar este reporte?' })).toBeNull())

    fireEvent.click(within(cardFor(CLOSED.reporter)).getByRole('button', { name: 'Eliminar' }))
    const again = await screen.findByRole('dialog', { name: '¿Eliminar este reporte?' })
    expect(within(again).queryByRole('alert')).toBeNull()
  })

  it('a note save finishing late never clears a draft typed on another report', async () => {
    let finish: () => void = () => {}
    const fallback = server.patch.getMockImplementation()!
    server.patch.mockImplementationOnce(
      (path: string, body: { note?: string }) =>
        new Promise((resolve) => {
          finish = () => resolve(fallback(path, body))
        }),
    )
    renderPage()
    await waitFor(() => expect(screen.getByText(OPEN.reporter)).toBeTruthy())

    fireEvent.click(within(cardFor(OPEN.reporter)).getByRole('button', { name: 'Ver detalles' }))
    let dialog = await openDetails()
    fireEvent.change(within(dialog).getByLabelText('Nota de avance'), { target: { value: 'Note for A' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Agregar nota' }))
    await waitFor(() => expect(server.patch).toHaveBeenCalledTimes(1))

    fireEvent.click(within(dialog).getByRole('button', { name: 'Cerrar' }))
    await waitFor(() => expect(detailsDialog()).toBeNull())
    fireEvent.click(within(cardFor(CLOSED.reporter)).getByRole('button', { name: 'Ver detalles' }))
    dialog = await openDetails()
    expect((within(dialog).getByLabelText('Nota de avance') as HTMLTextAreaElement).value).toBe('')
    fireEvent.change(within(dialog).getByLabelText('Nota de avance'), { target: { value: 'Draft for B' } })

    finish()
    await waitFor(() => expect(rows().find((row) => row.id === OPEN.id)!.notes).toHaveLength(2))
    await waitFor(() => expect(screen.getByText('Nota agregada')).toBeTruthy())
    expect((within(dialog).getByLabelText('Nota de avance') as HTMLTextAreaElement).value).toBe('Draft for B')
  })

  it('offers the newest reports when an older page fails to load', async () => {
    const many = Array.from({ length: 50 }, (_, index) => ({
      ...OPEN,
      id: `r-${index}`,
      reporter: `member${index}@casa.example`,
    }))
    installServer(many)
    const fallback = server.get.getMockImplementation()!
    server.get.mockImplementation(async (path: string, params?: { before?: string }) => {
      if (path === '/admin/reports' && params?.before) throw new Error('cursor report is gone')
      return fallback(path, params)
    })
    renderPage()
    await waitFor(() => expect(screen.getAllByTestId('report-card')).toHaveLength(50))

    fireEvent.click(screen.getByRole('button', { name: 'Reportes anteriores' }))
    // Wait for the error state itself; the pager hides its own copy of the button meanwhile,
    // so the only one left is the one offered beside the error.
    await screen.findByRole('button', { name: 'Reintentar' })
    const newest = screen.getAllByRole('button', { name: 'Reportes recientes' })
    expect(newest).toHaveLength(1)
    fireEvent.click(newest[0]!)
    await waitFor(() => expect(screen.getAllByTestId('report-card')).toHaveLength(50))
    expect(screen.queryByRole('button', { name: 'Reportes recientes' })).toBeNull()
  })

  it('disables “clear closed” when nothing is closed', async () => {
    installServer([OPEN])
    renderPage()
    await summaryIs(1, 1, 0)
    const clear = screen.getByRole('button', { name: 'Borrar cerrados (0)' }) as HTMLButtonElement
    expect(clear.disabled).toBe(true)
  })
})
