'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import { RefreshCw, Search } from 'lucide-react'
import { getBrowserSupabase } from '@/lib/supabase'

type TradeAccount = {
  login: string
  status: string
  ticket: string | null
  result_message: string
}

type MentorTrade = {
  source_position_id: string
  symbol: string
  order_type: string
  volume: number
  created_at: number
  counts: Record<string, number>
  accounts: TradeAccount[]
}

type AccountOrder = {
  symbol: string
  order_type: string
  volume: number
  status: string
  ticket: string | null
  result_message: string
  created_at: number
  source_position_id: string
}

type AccountView = {
  login: string
  orders: AccountOrder[]
  terminal: {
    connected: number
    last_seen: number | null
    balance: number | null
    currency: string
    margin_mode: string
  } | null
}

function timeLabel(timestamp: number) {
  const ageSeconds = Math.max(0, Math.floor(Date.now() / 1000 - timestamp))
  if (ageSeconds < 60) return `${ageSeconds}s ago`
  if (ageSeconds < 3600) return `${Math.floor(ageSeconds / 60)}m ago`
  if (ageSeconds < 86400) return `${Math.floor(ageSeconds / 3600)}h ago`
  return new Date(timestamp * 1000).toLocaleString()
}

function outcome(account: { status: string; ticket: string | null; result_message: string }) {
  if (account.status === 'placed') {
    return { text: `Placed · ticket ${account.ticket ?? ''}`.trim(), tone: 'text-[#4bb543]' }
  }
  if (account.status === 'rejected') {
    return { text: `Rejected: ${account.result_message || 'no reason given'}`, tone: 'text-primary' }
  }
  if (account.status === 'failed') {
    return { text: `Failed: ${account.result_message || 'no reason given'}`, tone: 'text-amber-300' }
  }
  return { text: `Pending (${account.status})`, tone: 'text-white/50' }
}

export function AdminTrades() {
  const [query, setQuery] = useState('')
  const [trades, setTrades] = useState<MentorTrade[] | null>(null)
  const [accountView, setAccountView] = useState<AccountView | null>(null)
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const debounceRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)

  const load = useCallback(async (login: string) => {
    setLoading(true)
    setLoadError(null)
    try {
      const { data: sessionData } = await getBrowserSupabase().auth.getSession()
      const accessToken = sessionData.session?.access_token
      if (!accessToken) throw new Error('Sign in to continue.')
      const params = new URLSearchParams()
      if (login) params.set('login', login)
      params.set('limit', login ? '50' : '10')
      const response = await fetch(`/api/admin/trade-log?${params.toString()}`, {
        headers: { 'x-supabase-access-token': accessToken },
        cache: 'no-store',
      })
      const result = await response.json() as AccountView & { trades?: MentorTrade[]; error?: string }
      if (!response.ok) throw new Error(result.error ?? 'Could not load the trade log.')
      if (login) {
        setAccountView(result)
        setTrades(null)
      } else {
        setTrades(Array.isArray(result.trades) ? result.trades : [])
        setAccountView(null)
      }
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : 'Could not load the trade log.')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load('')
    return () => { if (debounceRef.current) clearTimeout(debounceRef.current) }
  }, [load])

  function handleQueryChange(value: string) {
    const digits = value.replace(/\D/g, '')
    setQuery(digits)
    if (debounceRef.current) clearTimeout(debounceRef.current)
    debounceRef.current = setTimeout(() => void load(digits), 400)
  }

  return (
    <section className="mx-auto max-w-3xl">
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="text-[10px] font-extrabold uppercase tracking-[0.2em] text-muted-foreground">
            Trade log
          </p>
          <h1 className="mt-2 text-xl font-extrabold tracking-normal">Trades</h1>
          <p className="mt-1 text-sm text-white/55">
            Every mentor trade and what each account did with it. Search a login to see if it took the trade.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void load(query)}
          disabled={loading}
          aria-label="Refresh trade log"
          className="inline-flex min-h-10 shrink-0 items-center gap-2 rounded-md border border-white/15 px-3 text-xs font-extrabold text-white transition-colors hover:border-primary/50 hover:text-primary disabled:cursor-wait disabled:opacity-50"
        >
          <RefreshCw className={`size-4 ${loading ? 'animate-spin' : ''}`} aria-hidden="true" />
          Refresh
        </button>
      </div>

      <div className="relative mt-5">
        <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-white/40" aria-hidden="true" />
        <input
          type="search"
          value={query}
          onChange={(event) => handleQueryChange(event.target.value)}
          placeholder="Search by MT5 login to see its trades"
          aria-label="Search trade log by MT5 login"
          className="min-h-11 w-full rounded-md border border-white/15 bg-[#111114] pl-9 pr-3 text-sm text-white outline-none placeholder:text-white/35 focus-visible:border-primary focus-visible:ring-3 focus-visible:ring-ring/50"
        />
      </div>

      {loadError && (
        <p role="alert" className="mt-4 rounded-xl border border-primary/40 bg-[#111114] p-4 text-sm text-primary">
          {loadError}
        </p>
      )}

      {accountView && (
        <div className="mt-4 flex flex-col gap-3">
          <div className="rounded-xl border border-white/15 bg-[#111114] p-4">
            <p className="font-mono text-base font-extrabold text-white">{accountView.login}</p>
            <p className="mt-1 text-xs text-white/55">
              {accountView.terminal
                ? `${accountView.terminal.connected ? 'Connected' : 'Not connected'} · balance ${
                    typeof accountView.terminal.balance === 'number'
                      ? `${accountView.terminal.balance.toFixed(2)} ${accountView.terminal.currency}`.trim()
                      : 'not reported'
                  } · ${accountView.terminal.margin_mode || 'mode unknown'} · last heartbeat ${
                    accountView.terminal.last_seen ? timeLabel(accountView.terminal.last_seen) : 'never'
                  }`
                : 'No terminal status reported yet.'}
            </p>
          </div>
          {accountView.orders.length === 0 && (
            <div className="rounded-xl border border-white/15 bg-[#111114] p-5 text-sm text-white/55">
              This account has no copied trades yet.
            </div>
          )}
          {accountView.orders.map((order, index) => {
            const result = outcome(order)
            return (
              <article key={`${order.source_position_id}-${index}`} className="rounded-xl border border-white/15 bg-[#111114] p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-sm font-bold text-white">
                    {order.order_type === 'MARKET_BUY' ? 'Buy' : order.order_type === 'MARKET_SELL' ? 'Sell' : order.order_type}
                    {' '}{order.symbol} · {order.volume}
                  </p>
                  <p className="text-[10px] text-white/40">{timeLabel(order.created_at)}</p>
                </div>
                <p className={`mt-1.5 text-xs font-semibold ${result.tone}`}>{result.text}</p>
              </article>
            )
          })}
        </div>
      )}

      {trades && (
        <div className="mt-4 flex flex-col gap-3">
          {trades.length === 0 && (
            <div className="rounded-xl border border-white/15 bg-[#111114] p-5 text-sm text-white/55">
              No mentor trades recorded yet.
            </div>
          )}
          {trades.map((trade) => (
            <article key={trade.source_position_id} className="rounded-xl border border-white/15 bg-[#111114] p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-sm font-bold text-white">
                  {trade.order_type === 'MARKET_BUY' ? 'Buy' : trade.order_type === 'MARKET_SELL' ? 'Sell' : trade.order_type}
                  {' '}{trade.symbol} · {trade.volume}
                </p>
                <p className="text-[10px] text-white/40">{timeLabel(trade.created_at)}</p>
              </div>
              <div className="mt-2 flex flex-wrap gap-2 text-[10px] font-extrabold uppercase tracking-[0.08em]">
                <span className="rounded-full border border-[#4bb543]/40 px-2 py-0.5 text-[#4bb543]">
                  {trade.counts.placed ?? 0} placed
                </span>
                {(trade.counts.rejected ?? 0) > 0 && (
                  <span className="rounded-full border border-primary/40 px-2 py-0.5 text-primary">
                    {trade.counts.rejected} rejected
                  </span>
                )}
                {(trade.counts.failed ?? 0) > 0 && (
                  <span className="rounded-full border border-amber-400/40 px-2 py-0.5 text-amber-300">
                    {trade.counts.failed} failed
                  </span>
                )}
                {((trade.counts.queued ?? 0) + (trade.counts.claimed ?? 0)) > 0 && (
                  <span className="rounded-full border border-white/20 px-2 py-0.5 text-white/50">
                    {(trade.counts.queued ?? 0) + (trade.counts.claimed ?? 0)} pending
                  </span>
                )}
              </div>
              <details className="mt-3">
                <summary className="cursor-pointer text-[10px] font-extrabold uppercase tracking-[0.1em] text-white/45 hover:text-white/70">
                  Per-account breakdown ({trade.accounts.length})
                </summary>
                <div className="mt-2 flex flex-col gap-1.5 border-t border-white/10 pt-2">
                  {trade.accounts.map((account) => {
                    const result = outcome(account)
                    return (
                      <p key={account.login} className="font-mono text-[11px] leading-relaxed">
                        <span className="text-white/70">{account.login}</span>
                        <span className={`ml-2 ${result.tone}`}>{result.text}</span>
                      </p>
                    )
                  })}
                </div>
              </details>
            </article>
          ))}
        </div>
      )}
    </section>
  )
}
