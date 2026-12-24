'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import { RefreshCw, Search, UserX, Zap } from 'lucide-react'
import { getBrowserSupabase } from '@/lib/supabase'

type ConnectedAccount = {
  login: string
  role: string
  state: string
  is_active: boolean
  terminal_running: boolean
  ea_connected: boolean
  mt5_login_confirmed: boolean
  probe_confirmed: boolean
  probe_checked_at: number | null
  copying_ready?: boolean | null
  balance: number | null
  balance_source: 'ea' | 'mt5_probe' | null
  currency: string
  last_seen: number | null
  message?: string
}

type AccountListResponse = { accounts?: ConnectedAccount[]; error?: string }

// How long the Restart button stays locked after a press: the terminal takes
// minutes to relaunch and start heartbeating again.
const RESTART_COOLDOWN_MS = 5 * 60 * 1000

function heartbeatAge(timestamp: number | null) {
  if (!timestamp || !Number.isFinite(timestamp)) return 'Never'
  const ageSeconds = Math.max(0, Math.floor(Date.now() / 1000 - timestamp))
  if (ageSeconds < 60) return `${ageSeconds}s ago`
  if (ageSeconds < 3600) return `${Math.floor(ageSeconds / 60)}m ago`
  return `${Math.floor(ageSeconds / 3600)}h ago`
}

export function AdminConnected() {
  const [accounts, setAccounts] = useState<ConnectedAccount[] | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [lastLoadedAt, setLastLoadedAt] = useState<number | null>(null)
  const [sweepBusy, setSweepBusy] = useState(false)
  const [sweepMessage, setSweepMessage] = useState<{ text: string; error: boolean } | null>(null)
  const [restartDarkBusy, setRestartDarkBusy] = useState(false)
  const [query, setQuery] = useState('')
  const [rowActions, setRowActions] = useState<Record<string, { busy: 'launch' | 'pause' | 'restart' | null; message: string | null; error: boolean; cooldownUntil?: number }>>({})
  const inFlight = useRef(false)

  const load = useCallback(async (quiet = false) => {
    if (inFlight.current) return
    inFlight.current = true
    if (!quiet) setLoading(true)
    try {
      const { data: sessionData } = await getBrowserSupabase().auth.getSession()
      const accessToken = sessionData.session?.access_token
      if (!accessToken) throw new Error('Sign in to continue.')
      const response = await fetch('/api/admin/connected', {
        headers: { 'x-supabase-access-token': accessToken },
        cache: 'no-store',
      })
      const result = await response.json() as AccountListResponse
      if (!response.ok) throw new Error(result.error ?? 'Could not load connected accounts.')
      setAccounts(Array.isArray(result.accounts) ? result.accounts : [])
      setLastLoadedAt(Date.now())
      setLoadError(null)
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : 'Could not load connected accounts.')
    } finally {
      inFlight.current = false
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
    const interval = setInterval(() => {
      if (document.visibilityState === 'visible') void load(true)
    }, 15_000)
    return () => clearInterval(interval)
  }, [load])

  async function sweepExpired() {
    setSweepBusy(true)
    setSweepMessage(null)
    try {
      const { data: sessionData } = await getBrowserSupabase().auth.getSession()
      const accessToken = sessionData.session?.access_token
      if (!accessToken) throw new Error('Sign in to continue.')
      const response = await fetch('/api/admin/clients/sweep-expired', {
        method: 'POST',
        headers: { 'x-supabase-access-token': accessToken },
        cache: 'no-store',
      })
      const result = await response.json() as {
        checked?: number
        activeOnBridge?: number
        deactivated?: { login: string; email: string }[]
        failed?: { login: string; email: string; error: string }[]
        error?: string
      }
      if (!response.ok) throw new Error(result.error ?? 'Could not check expired subscriptions.')
      const dropped = result.deactivated ?? []
      const failed = result.failed ?? []
      const parts: string[] = []
      if (dropped.length > 0) {
        parts.push(`Dropped ${dropped.length} expired terminal${dropped.length === 1 ? '' : 's'}: ${dropped.map((item) => item.login).join(', ')}.`)
      } else {
        parts.push(`Checked ${result.checked ?? 0} linked account${(result.checked ?? 0) === 1 ? '' : 's'} — no expired terminals to drop.`)
      }
      if (failed.length > 0) {
        parts.push(`Could not drop ${failed.length}: ${failed.map((item) => `${item.login} (${item.error})`).join('; ')}`)
      }
      setSweepMessage({ text: parts.join(' '), error: failed.length > 0 })
      await load(true)
    } catch (error) {
      setSweepMessage({ text: error instanceof Error ? error.message : 'Could not check expired subscriptions.', error: true })
    } finally {
      setSweepBusy(false)
    }
  }

  async function accountAction(login: string, action: 'launch' | 'pause' | 'restart') {
    if (action === 'restart') {
      const until = rowActions[login]?.cooldownUntil ?? 0
      if (until > Date.now()) return
    }
    let restartRetryUntil: number | undefined
    setRowActions((current) => ({
      ...current,
      [login]: {
        busy: action,
        message: null,
        error: false,
        // A restart leaves the terminal loading for minutes — lock the button
        // so the account can't be restarted again while it comes up.
        cooldownUntil: action === 'restart' ? Date.now() + RESTART_COOLDOWN_MS : current[login]?.cooldownUntil,
      },
    }))
    try {
      const { data: sessionData } = await getBrowserSupabase().auth.getSession()
      const accessToken = sessionData.session?.access_token
      if (!accessToken) throw new Error('Sign in to continue.')
      const response = await fetch('/api/admin/bridge', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'x-supabase-access-token': accessToken,
        },
        body: JSON.stringify({ action, login }),
      })
      const result = await response.json() as { message?: string; error?: string; retryAfterSec?: number }
      if (action === 'restart' && response.status === 429
        && typeof result.retryAfterSec === 'number' && Number.isFinite(result.retryAfterSec)) {
        restartRetryUntil = Date.now() + result.retryAfterSec * 1000
      }
      if (!response.ok) throw new Error(result.error ?? result.message ?? 'The request failed.')
      const detail = typeof result.message === 'string' && result.message ? `${result.message}. ` : ''
      const message = action === 'pause'
        ? 'Paused — skipped by bring-ups; the funds rotation re-checks it automatically.'
        : action === 'restart'
          ? `${detail}Restart accepted; waiting for a fresh EA heartbeat (~2 minutes). If the old heartbeat remains, check the slot on the server.`
          : `${detail}Terminal launch requested; waiting for a fresh EA heartbeat (~2 minutes).`
      setRowActions((current) => ({
        ...current,
        [login]: { busy: null, message, error: false, cooldownUntil: current[login]?.cooldownUntil },
      }))
      window.setTimeout(() => void load(true), 4000)
    } catch (error) {
      setRowActions((current) => ({
        ...current,
        [login]: {
          busy: null,
          message: error instanceof Error ? error.message : 'The request failed.',
          error: true,
          cooldownUntil: action === 'restart' ? restartRetryUntil : current[login]?.cooldownUntil,
        },
      }))
    }
  }

  async function restartDark() {
    setRestartDarkBusy(true)
    setSweepMessage(null)
    try {
      const { data: sessionData } = await getBrowserSupabase().auth.getSession()
      const accessToken = sessionData.session?.access_token
      if (!accessToken) throw new Error('Sign in to continue.')
      const response = await fetch('/api/admin/bridge', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'x-supabase-access-token': accessToken,
        },
        body: JSON.stringify({ action: 'restart-dark' }),
      })
      const result = await response.json() as { status?: string; error?: string }
      if (!response.ok) throw new Error(result.error ?? 'Could not start the restart pass.')
      setSweepMessage({
        text: result.status === 'already_running'
          ? 'A restart pass is already running — watch the heartbeats return.'
          : 'Restart pass started — dark terminals relaunch one by one (~5s apart). Watch the heartbeats come back.',
        error: false,
      })
      window.setTimeout(() => void load(true), 10_000)
    } catch (error) {
      setSweepMessage({ text: error instanceof Error ? error.message : 'Could not start the restart pass.', error: true })
    } finally {
      setRestartDarkBusy(false)
    }
  }

  const activeAccounts = (accounts ?? []).filter((account) => account.is_active)
  const activeClients = activeAccounts.filter((account) => account.role === 'student')
  const totalCount = activeClients.length
  const connectedCount = activeClients.filter((account) => account.ea_connected).length
  const fundedCount = activeClients.filter((account) => (account.balance ?? 0) > 0).length
  const pausedCount = activeClients.filter((account) => account.state === 'sleeping').length
  const waitingForMentorCount = activeClients.filter((account) => account.state === 'waiting_for_mentor').length
  const notReportingCount = activeClients.filter((account) =>
    account.state !== 'sleeping' && account.state !== 'waiting_for_mentor' && !account.ea_connected,
  ).length

  const trimmedQuery = query.trim()
  const visibleAccounts = activeAccounts.filter((account) =>
    !trimmedQuery || account.login.includes(trimmedQuery),
  )

  return (
    <section className="mx-auto max-w-3xl">
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="text-[10px] font-extrabold uppercase tracking-[0.2em] text-muted-foreground">
            MT5 terminals
          </p>
          <h1 className="mt-2 text-xl font-extrabold tracking-normal">Connected</h1>
          <p className="mt-1 text-sm text-white/55">
            Client and admin MT5 logins with their live balance and heartbeat.
          </p>
        </div>
        <div className="flex shrink-0 flex-col items-end gap-2 sm:flex-row">
          <button
            type="button"
            onClick={() => void restartDark()}
            disabled={restartDarkBusy || notReportingCount === 0}
            aria-label="Restart all terminals that are not reporting"
            className="inline-flex min-h-10 items-center gap-2 rounded-md border border-amber-400/40 px-3 text-xs font-extrabold text-amber-300 transition-colors hover:border-amber-400/70 hover:text-amber-200 disabled:cursor-wait disabled:opacity-50"
          >
            <Zap className="size-4" aria-hidden="true" />
            {restartDarkBusy ? 'Starting…' : `Restart dark (${notReportingCount})`}
          </button>
          <button
            type="button"
            onClick={() => void sweepExpired()}
            disabled={sweepBusy}
            aria-label="Check expired subscriptions and drop their terminals"
            className="inline-flex min-h-10 items-center gap-2 rounded-md border border-primary/50 px-3 text-xs font-extrabold text-primary transition-colors hover:bg-primary/10 disabled:cursor-wait disabled:opacity-50"
          >
            <UserX className="size-4" aria-hidden="true" />
            {sweepBusy ? 'Checking…' : 'Check expiries'}
          </button>
          <button
            type="button"
            onClick={() => void load()}
            disabled={loading}
            aria-label="Refresh connected accounts"
            className="inline-flex min-h-10 items-center gap-2 rounded-md border border-white/15 px-3 text-xs font-extrabold text-white transition-colors hover:border-primary/50 hover:text-primary disabled:cursor-wait disabled:opacity-50"
          >
            <RefreshCw className={`size-4 ${loading ? 'animate-spin' : ''}`} aria-hidden="true" />
            Refresh
          </button>
        </div>
      </div>

      {sweepMessage && (
        <p role="status" className={`mt-3 text-xs leading-relaxed ${sweepMessage.error ? 'text-primary' : 'text-[#4bb543]'}`}>
          {sweepMessage.text}
        </p>
      )}

      {accounts && (
        <>
          <div className="mt-5 grid grid-cols-2 gap-2 sm:grid-cols-4 sm:gap-3">
            <div className="rounded-xl border border-[#4bb543]/35 bg-[#111114] p-3 text-center">
              <p className="text-xl font-extrabold text-[#4bb543]">{connectedCount} / {totalCount}</p>
              <p className="mt-1 text-[9px] font-extrabold uppercase tracking-[0.12em] text-white/45">Connected</p>
            </div>
            <div className="rounded-xl border border-[#4bb543]/35 bg-[#111114] p-3 text-center">
              <p className="text-xl font-extrabold text-[#4bb543]">{fundedCount}</p>
              <p className="mt-1 text-[9px] font-extrabold uppercase tracking-[0.12em] text-white/45">Have funds</p>
            </div>
            <div className="rounded-xl border border-white/15 bg-[#111114] p-3 text-center">
              <p className="text-xl font-extrabold text-white">{pausedCount}</p>
              <p className="mt-1 text-[9px] font-extrabold uppercase tracking-[0.12em] text-white/45">Paused</p>
            </div>
            <div className="rounded-xl border border-primary/35 bg-[#111114] p-3 text-center">
              <p className="text-xl font-extrabold text-primary">{notReportingCount}</p>
              <p className="mt-1 text-[9px] font-extrabold uppercase tracking-[0.12em] text-white/45">Not reporting</p>
            </div>
          </div>
          <p className="mt-2 text-[10px] leading-relaxed text-white/40">
            {totalCount} active client MT5 accounts. Client counters and controls exclude mentor/admin accounts listed below. Connected client accounts with funds receive every trade; "Not reporting" accounts can be restarted, while {waitingForMentorCount} are waiting for SkuD Turbo to confirm its source connection and will launch automatically once it is ready. Paused client accounts have no funds and restart automatically when money arrives.
          </p>
        </>
      )}

      {lastLoadedAt && (
        <p className="mt-3 text-right text-[10px] text-white/40">
          Refreshed {new Date(lastLoadedAt).toLocaleTimeString()} · automatic refresh every 15 seconds
        </p>
      )}

      {loadError && (
        <div className="mt-4 rounded-xl border border-primary/40 bg-[#111114] p-4">
          <p role="alert" className="text-sm text-primary">{loadError}</p>
          <button
            type="button"
            onClick={() => void load()}
            className="mt-3 inline-flex min-h-9 items-center rounded-md border border-white/15 px-3 text-xs font-extrabold text-white hover:border-primary/50 hover:text-primary"
          >
            Try again
          </button>
        </div>
      )}

      {!accounts && !loadError && <p className="mt-6 text-sm text-white/50">Loading client accounts…</p>}
      {accounts?.length === 0 && (
        <div className="mt-5 rounded-xl border border-white/15 bg-[#111114] p-5 text-sm text-white/55">
          No student MT5 accounts have been registered on the bridge.
        </div>
      )}

      {accounts && accounts.length > 0 && (
        <div className="relative mt-5">
          <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-white/40" aria-hidden="true" />
          <input
            type="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Search by MT5 login"
            aria-label="Search MT5 terminals by login"
            className="min-h-11 w-full rounded-md border border-white/15 bg-[#111114] pl-9 pr-3 text-sm text-white outline-none placeholder:text-white/35 focus-visible:border-primary focus-visible:ring-3 focus-visible:ring-ring/50"
          />
        </div>
      )}

      <div className="mt-4 flex flex-col gap-3">
        {trimmedQuery && visibleAccounts.length === 0 && (
          <div className="rounded-xl border border-white/15 bg-[#111114] p-5 text-sm text-white/55">
            No MT5 terminals match "{query.trim()}".
          </div>
        )}
        {visibleAccounts?.map((account) => {
          const balance = typeof account.balance === 'number' && Number.isFinite(account.balance)
            ? `${account.balance.toFixed(2)} ${account.currency}`.trim()
            : 'Not reported'
          const roleLabel = account.role === 'student'
            ? 'Client'
            : `${account.role.charAt(0).toUpperCase()}${account.role.slice(1)}`
          return (
            <article key={account.login} className="rounded-xl border border-white/15 bg-[#111114] p-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <p className="font-mono text-base font-extrabold text-white">{account.login}</p>
                <span className="rounded-full border border-white/20 px-2.5 py-1 text-[9px] font-extrabold uppercase tracking-[0.1em] text-white/55">
                  {roleLabel}
                </span>
                {account.state === 'sleeping' && (
                  <span className="rounded-full border border-white/20 px-2.5 py-1 text-[9px] font-extrabold uppercase tracking-[0.1em] text-white/45">
                    Paused
                  </span>
                )}
                {account.state === 'login_unverified' && (
                  <span className="rounded-full border border-primary/40 px-2.5 py-1 text-[9px] font-extrabold uppercase tracking-[0.1em] text-primary">
                    Login not confirmed
                  </span>
                )}
                {account.state === 'waiting_for_mentor' && (
                  <span className="rounded-full border border-amber-400/40 px-2.5 py-1 text-[9px] font-extrabold uppercase tracking-[0.1em] text-amber-300">
                    Waiting for SkuD Turbo
                  </span>
                )}
              </div>
              <div className="mt-3 grid grid-cols-2 gap-2 text-xs sm:grid-cols-5">
                <p className={account.terminal_running ? 'text-[#4bb543]' : 'text-amber-300'}>
                  <span className="block text-[9px] font-extrabold uppercase tracking-[0.1em] text-white/40">MT5</span>
                  {account.terminal_running ? 'Running' : 'Not running'}
                </p>
                <p className={account.mt5_login_confirmed ? 'text-[#4bb543]' : 'text-amber-300'}>
                  <span className="block text-[9px] font-extrabold uppercase tracking-[0.1em] text-white/40">Broker login</span>
                  {account.ea_connected ? 'EA confirmed' : account.probe_confirmed ? 'Checker confirmed' : 'Not confirmed'}
                </p>
                <p className={account.copying_ready === true ? 'text-[#4bb543]' : 'text-amber-300'}>
                  <span className="block text-[9px] font-extrabold uppercase tracking-[0.1em] text-white/40">Copier</span>
                  {account.copying_ready === true ? 'Ready' : account.copying_ready === false ? 'Not ready' : 'Unconfirmed'}
                </p>
                <p className={(account.balance ?? 0) > 0 ? 'text-white' : 'text-white/50'}>
                  <span className="block text-[9px] font-extrabold uppercase tracking-[0.1em] text-white/40">
                    {account.balance_source === 'mt5_probe' ? 'Balance · checker' : 'Balance'}
                  </span>
                  {balance}
                </p>
                <p className={account.ea_connected ? 'text-white' : 'text-white/50'}>
                  <span className="block text-[9px] font-extrabold uppercase tracking-[0.1em] text-white/40">Last heartbeat</span>
                  {heartbeatAge(account.last_seen)}
                </p>
              </div>
              {account.copying_ready !== true && account.message && (
                <p className={`mt-2 text-[10px] leading-relaxed ${account.state === 'waiting_for_mentor' || account.copying_ready === false ? 'text-amber-300' : 'text-primary/90'}`}>
                  {account.message}
                </p>
              )}
              {account.is_active && (
                <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-white/10 pt-3">
                  {account.role === 'student' && account.state === 'sleeping' ? (
                    <button
                      type="button"
                      onClick={() => void accountAction(account.login, 'launch')}
                      disabled={rowActions[account.login]?.busy != null}
                      className="inline-flex min-h-9 items-center rounded-sm bg-primary px-3 text-[9px] font-extrabold uppercase tracking-[0.08em] text-white transition-colors hover:bg-primary/85 disabled:cursor-wait disabled:opacity-50"
                    >
                      {rowActions[account.login]?.busy === 'launch' ? 'Starting…' : 'Wake & recheck funds'}
                    </button>
                  ) : (
                    <>
                      <button
                        type="button"
                        onClick={() => void accountAction(account.login, 'restart')}
                        disabled={
                          rowActions[account.login]?.busy != null ||
                          account.state === 'waiting_for_mentor' ||
                          (rowActions[account.login]?.cooldownUntil ?? 0) > Date.now()
                        }
                        aria-label={`Restart MT5 terminal for ${account.login}`}
                        className="inline-flex min-h-9 items-center gap-1.5 rounded-sm border border-amber-400/40 px-3 text-[9px] font-extrabold uppercase tracking-[0.08em] text-amber-300 transition-colors hover:border-amber-400/70 hover:text-amber-200 disabled:cursor-wait disabled:opacity-50"
                      >
                        <Zap className="size-3.5" aria-hidden="true" />
                        {rowActions[account.login]?.busy === 'restart'
                          ? 'Restarting…'
                          : (rowActions[account.login]?.cooldownUntil ?? 0) > Date.now()
                            ? `Restarted · wait ${Math.ceil(((rowActions[account.login]?.cooldownUntil ?? 0) - Date.now()) / 60000)}m`
                            : account.state === 'waiting_for_mentor'
                              ? 'Waiting for SkuD Turbo'
                              : 'Restart'}
                      </button>
                      {account.role === 'student' && (
                        <button
                          type="button"
                          onClick={() => void accountAction(account.login, 'pause')}
                          disabled={rowActions[account.login]?.busy != null}
                          className="inline-flex min-h-9 items-center rounded-sm border border-white/15 px-3 text-[9px] font-extrabold uppercase tracking-[0.08em] text-white/70 transition-colors hover:border-primary/50 hover:text-white disabled:cursor-wait disabled:opacity-50"
                        >
                          {rowActions[account.login]?.busy === 'pause' ? 'Pausing…' : 'Pause terminal'}
                        </button>
                      )}
                    </>
                  )}
                  {rowActions[account.login]?.message && (
                    <p role="status" className={`text-[11px] leading-relaxed ${rowActions[account.login]?.error ? 'text-primary' : 'text-[#4bb543]'}`}>
                      {rowActions[account.login]?.message}
                    </p>
                  )}
                </div>
              )}
            </article>
          )
        })}
      </div>
    </section>
  )
}
