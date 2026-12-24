'use client'

import { useCallback, useEffect, useState } from 'react'
import { RefreshCw } from 'lucide-react'
import { getBrowserSupabase } from '@/lib/supabase'

type HealthMetrics = {
  sampled_at: number
  uptime_seconds: number
  host: {
    cpu_percent: number | null
    memory_total_bytes: number | null
    memory_available_bytes: number | null
    disk_total_bytes: number | null
    disk_free_bytes: number | null
  }
  terminals: {
    active_accounts: number
    sleeping_accounts: number
    ea_connected_accounts: number
    copying_ready_accounts: number
    ea_stale_accounts: number
    ea_reported_disconnected_accounts: number
    mt5_probe_confirmed_accounts: number
    queued_orders: number
    running_terminals: number | null
    duplicate_managed_login_slots: number | null
    terminal_process_scan_ok: boolean | null
    terminal_process_sampled_at: number | null
  }
}

function formatBytes(bytes: number | null) {
  if (bytes === null || !Number.isFinite(bytes)) return 'Unavailable'
  const gibibytes = bytes / (1024 ** 3)
  return `${gibibytes.toFixed(1)} GB`
}

function formatPercent(value: number | null) {
  return value === null || !Number.isFinite(value) ? 'Unavailable' : `${value.toFixed(1)}%`
}

function formatUptime(seconds: number) {
  const days = Math.floor(seconds / 86400)
  const hours = Math.floor((seconds % 86400) / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  return days > 0 ? `${days}d ${hours}h` : hours > 0 ? `${hours}h ${minutes}m` : `${minutes}m`
}

function MetricCard({
  label,
  value,
  detail,
  warning = false,
}: {
  label: string
  value: string
  detail?: string
  warning?: boolean
}) {
  return (
    <article className={`rounded-md border bg-[#111114] p-4 ${warning ? 'border-amber-400/40' : 'border-white/10'}`}>
      <p className="text-[9px] font-extrabold uppercase tracking-[0.16em] text-white/45">{label}</p>
      <p className={`mt-2 text-2xl font-extrabold tabular-nums ${warning ? 'text-amber-300' : 'text-white'}`}>{value}</p>
      {detail && <p className="mt-1 text-[10px] leading-relaxed text-white/45">{detail}</p>}
    </article>
  )
}

export function AdminHealth() {
  const [metrics, setMetrics] = useState<HealthMetrics | null>(null)
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setLoadError(null)
    try {
      const { data: sessionData } = await getBrowserSupabase().auth.getSession()
      const accessToken = sessionData.session?.access_token
      if (!accessToken) throw new Error('Sign in to continue.')
      const response = await fetch('/api/admin/bridge?path=metrics', {
        headers: { 'x-supabase-access-token': accessToken },
        cache: 'no-store',
      })
      const result = await response.json() as HealthMetrics & { error?: string }
      if (!response.ok) throw new Error(result.error ?? 'Could not load server health.')
      setMetrics(result)
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : 'Could not load server health.')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
    const refreshWhenVisible = () => {
      if (document.visibilityState === 'visible') void load()
    }
    const interval = window.setInterval(refreshWhenVisible, 30_000)
    document.addEventListener('visibilitychange', refreshWhenVisible)
    return () => {
      window.clearInterval(interval)
      document.removeEventListener('visibilitychange', refreshWhenVisible)
    }
  }, [load])

  const host = metrics?.host
  const terminals = metrics?.terminals
  const memoryUsed = host?.memory_total_bytes !== null && host?.memory_total_bytes !== undefined &&
    host.memory_available_bytes !== null && host.memory_available_bytes !== undefined
    ? host.memory_total_bytes - host.memory_available_bytes
    : null
  const memoryPercent = memoryUsed !== null && host?.memory_total_bytes
    ? (memoryUsed / host.memory_total_bytes) * 100
    : null
  const diskPercentFree = host?.disk_free_bytes !== null && host?.disk_free_bytes !== undefined &&
    host.disk_total_bytes !== null && host.disk_total_bytes !== undefined && host.disk_total_bytes > 0
    ? (host.disk_free_bytes / host.disk_total_bytes) * 100
    : null

  return (
    <section className="mx-auto max-w-4xl">
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="text-[10px] font-extrabold uppercase tracking-[0.2em] text-muted-foreground">Bridge health</p>
          <h1 className="mt-2 text-xl font-extrabold tracking-normal">Server &amp; terminals</h1>
          <p className="mt-1 max-w-2xl text-sm text-white/55">
            Background snapshots only; viewing this page does not scan or restart terminals.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void load()}
          disabled={loading}
          aria-label="Refresh server health"
          className="inline-flex min-h-10 shrink-0 items-center gap-2 rounded-md border border-white/15 px-3 text-xs font-extrabold text-white transition-colors hover:border-primary/50 hover:text-primary disabled:cursor-wait disabled:opacity-50"
        >
          <RefreshCw className={`size-4 ${loading ? 'animate-spin' : ''}`} aria-hidden="true" />
          Refresh
        </button>
      </div>

      {loadError && (
        <p role="status" className="mt-5 rounded-md border border-primary/30 bg-primary/5 p-3 text-sm text-primary">
          {loadError}
        </p>
      )}

      {metrics && host && terminals && (
        <>
          <p className={`mt-5 text-[10px] ${Date.now() / 1000 - metrics.sampled_at > 90 ? 'text-amber-300' : 'text-white/40'}`}>
            Snapshot {new Date(metrics.sampled_at * 1000).toLocaleTimeString()}
            {Date.now() / 1000 - metrics.sampled_at > 90 && ' · Background sampler is stale'}
            {' · '}Bridge uptime {formatUptime(metrics.uptime_seconds)}
          </p>
          <h2 className="mt-4 text-[10px] font-extrabold uppercase tracking-[0.18em] text-white/45">Host resources</h2>
          <div className="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-3">
            <MetricCard
              label="CPU"
              value={formatPercent(host.cpu_percent)}
              detail="System-wide"
              warning={host.cpu_percent !== null && host.cpu_percent >= 85}
            />
            <MetricCard
              label="Memory"
              value={`${formatBytes(memoryUsed)} / ${formatBytes(host.memory_total_bytes)}`}
              detail={`${formatPercent(memoryPercent)} used`}
              warning={memoryPercent !== null && memoryPercent >= 90}
            />
            <MetricCard
              label="Disk free"
              value={formatBytes(host.disk_free_bytes)}
              detail={`${formatPercent(diskPercentFree)} available`}
              warning={diskPercentFree !== null && diskPercentFree < 10}
            />
          </div>

          <h2 className="mt-6 text-[10px] font-extrabold uppercase tracking-[0.18em] text-white/45">Terminal &amp; copier</h2>
          <div className="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-3">
            <MetricCard label="Active accounts" value={String(terminals.active_accounts)} detail={`${terminals.sleeping_accounts} paused`} />
            <MetricCard label="EA connected" value={String(terminals.ea_connected_accounts)} detail="Fresh EA heartbeat" />
            <MetricCard label="Copying ready" value={String(terminals.copying_ready_accounts)} detail="EA-confirmed and eligible" />
            <MetricCard label="EA heartbeat stale" value={String(terminals.ea_stale_accounts)} detail="Active accounts without fresh copier status" warning={terminals.ea_stale_accounts > 0} />
            <MetricCard label="EA reports disconnected" value={String(terminals.ea_reported_disconnected_accounts)} detail="Fresh heartbeat, but not connected to the broker" />
            <MetricCard label="Probe-confirmed" value={String(terminals.mt5_probe_confirmed_accounts)} detail="Recent MT5 login; not proof of copying" />
            <MetricCard
              label="Running terminals"
              value={terminals.running_terminals === null ? 'Not sampled' : String(terminals.running_terminals)}
              detail={terminals.terminal_process_scan_ok === false
                ? 'Process scan failed; see bridge log'
                : terminals.terminal_process_sampled_at
                  ? `Scanned ${new Date(terminals.terminal_process_sampled_at * 1000).toLocaleTimeString()}`
                  : 'Background process scan pending'}
            />
            <MetricCard
              label="Duplicate managed slots"
              value={terminals.duplicate_managed_login_slots === null
                ? 'Not sampled'
                : String(terminals.duplicate_managed_login_slots)}
              detail="Extra managed slots running the same login"
              warning={(terminals.duplicate_managed_login_slots ?? 0) > 0}
            />
            <MetricCard label="Orders queued" value={String(terminals.queued_orders)} detail="Waiting for EA pickup" />
          </div>
          <p className="mt-3 text-[10px] leading-relaxed text-white/40">
            CPU, memory, and disk update in the background every 30 seconds. Terminal process counts are scanned every five minutes.
            Probe-confirmed logins remain separate from EA heartbeat and copying readiness.
          </p>
        </>
      )}

      {!metrics && !loadError && (
        <p role="status" className="mt-8 text-sm text-white/50">Loading the latest background snapshot…</p>
      )}
    </section>
  )
}
