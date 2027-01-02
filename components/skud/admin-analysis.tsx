'use client'

import { useCallback, useEffect, useState } from 'react'
import { Plus, RefreshCw, X } from 'lucide-react'
import { getBrowserSupabase } from '@/lib/supabase'
import { FALLBACK_SYMBOLS } from '@/lib/trading-symbols'

type AnalysisPair = {
  symbol: string
}

function pairKey(pair: Pick<AnalysisPair, 'symbol'>) {
  return pair.symbol.toLowerCase()
}

export function AdminAnalysis() {
  const [pairs, setPairs] = useState<AnalysisPair[] | null>(null)
  const [symbol, setSymbol] = useState('')
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const { data } = await getBrowserSupabase().auth.getSession()
      const accessToken = data.session?.access_token
      if (!accessToken) throw new Error('Sign in to continue.')
      const response = await fetch('/api/admin/analysis-pairs', {
        headers: { 'x-supabase-access-token': accessToken },
        cache: 'no-store',
      })
      const result = await response.json() as { pairs?: AnalysisPair[]; error?: string }
      if (!response.ok) throw new Error(result.error ?? 'Could not load the current analysis pairs.')
      if (!Array.isArray(result.pairs)) throw new Error('The server returned an invalid pair list.')
      setPairs(result.pairs)
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Could not load analysis pairs.')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  async function save(nextPairs: Array<Pick<AnalysisPair, 'symbol'>>) {
    setSaving(true)
    setError(null)
    try {
      const { data } = await getBrowserSupabase().auth.getSession()
      const accessToken = data.session?.access_token
      if (!accessToken) throw new Error('Sign in to continue.')
      const response = await fetch('/api/admin/analysis-pairs', {
        method: 'POST',
        headers: {
          'x-supabase-access-token': accessToken,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ pairs: nextPairs.map(({ symbol: pairSymbol }) => ({ symbol: pairSymbol })) }),
      })
      const result = await response.json() as { pairs?: AnalysisPair[]; error?: string }
      if (!response.ok) throw new Error(result.error ?? 'Could not save the selected pairs.')
      if (!Array.isArray(result.pairs)) throw new Error('The server returned an invalid saved-pairs response.')
      setPairs(result.pairs)
      setSymbol('')
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Could not save the selected pairs.')
    } finally {
      setSaving(false)
    }
  }

  const selectedPair = { symbol }
  const canAdd = Boolean(symbol) && (pairs?.length ?? 0) < 2 &&
    !(pairs ?? []).some((pair) => pairKey(pair) === pairKey(selectedPair))

  return (
    <section className="mx-auto max-w-3xl">
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="text-[10px] font-extrabold uppercase tracking-[0.2em] text-muted-foreground">
            Client portal
          </p>
          <h1 className="mt-2 text-xl font-extrabold tracking-normal">Analysis portal</h1>
          <p className="mt-1 text-sm text-white/55">
            Choose the pairs clients should see as currently being analysed.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void load()}
          disabled={loading || saving}
          aria-label="Refresh analysis pairs"
          className="inline-flex min-h-10 shrink-0 items-center gap-2 rounded-md border border-white/15 px-3 text-xs font-extrabold text-white transition-colors hover:border-primary/50 hover:text-primary disabled:cursor-wait disabled:opacity-50"
        >
          <RefreshCw className={`size-4 ${loading ? 'animate-spin' : ''}`} aria-hidden="true" />
          Refresh
        </button>
      </div>

      {error && (
        <p role="alert" className="mt-4 rounded-xl border border-primary/40 bg-[#111114] p-4 text-sm text-primary">
          {error}
        </p>
      )}

      <section aria-labelledby="selected-analysis-pairs" className="mt-6 rounded-xl border border-white/10 bg-[#111114] p-4 sm:p-5">
        <div className="flex items-center justify-between gap-3">
          <div>
            <h2 id="selected-analysis-pairs" className="text-sm font-extrabold">Currently shown to clients</h2>
            <p className="mt-1 text-xs text-white/45">{pairs?.length ?? 0} of 2 pairs selected</p>
          </div>
          <span className="inline-flex items-center gap-2 rounded-full border border-[#4bb543]/30 px-3 py-1 text-[9px] font-extrabold uppercase tracking-[0.12em] text-[#7bd471]">
            <span className="size-1.5 rounded-full bg-[#4bb543]" aria-hidden="true" />
            Client-visible
          </span>
        </div>

        {loading && pairs === null ? (
          <p role="status" className="mt-5 text-sm text-white/50">Loading selected pairs…</p>
        ) : pairs?.length ? (
          <ul className="mt-4 flex flex-col gap-2">
            {pairs.map((pair, index) => (
              <li key={`${pairKey(pair)}-${index}`} className="flex items-center justify-between gap-3 rounded-lg border border-white/10 bg-white/[0.03] px-3 py-3">
                <span className="min-w-0">
                  <span className="block truncate text-sm font-bold text-white">{pair.symbol}</span>
                </span>
                <button
                  type="button"
                  onClick={() => void save(pairs.filter((_, pairIndex) => pairIndex !== index))}
                  disabled={saving}
                  aria-label={`Remove ${pair.symbol}`}
                  className="inline-flex size-9 shrink-0 items-center justify-center rounded-full border border-white/10 text-white/55 transition-colors hover:border-primary/40 hover:text-primary disabled:opacity-50"
                >
                  <X className="size-4" aria-hidden="true" />
                </button>
              </li>
            ))}
          </ul>
        ) : (
          <p className="mt-5 rounded-lg border border-dashed border-white/15 px-4 py-6 text-center text-sm text-white/45">
            No pairs selected yet.
          </p>
        )}

        <div className="mt-5 border-t border-white/10 pt-4">
          <label htmlFor="analysis-symbol" className="mb-2 block text-[10px] font-extrabold uppercase tracking-[0.14em] text-white/55">
            Choose a pair to add
          </label>
          <div className="flex flex-col gap-2 sm:flex-row">
            <select
              id="analysis-symbol"
              value={symbol}
              onChange={(event) => setSymbol(event.target.value)}
              disabled={loading || saving || (pairs?.length ?? 0) >= 2}
              className="min-h-11 min-w-0 flex-1 rounded-md border border-white/15 bg-[#1a1a1e] px-3 text-sm text-white outline-none focus-visible:border-primary focus-visible:ring-3 focus-visible:ring-ring/50 disabled:opacity-50"
            >
              <option value="">Choose a pair</option>
              {FALLBACK_SYMBOLS.map((item) => <option key={item} value={item}>{item}</option>)}
            </select>
            <button
              type="button"
              onClick={() => canAdd && void save([...(pairs ?? []), selectedPair])}
              disabled={!canAdd || loading || saving}
              className="inline-flex min-h-11 shrink-0 items-center justify-center gap-2 rounded-md bg-primary px-4 text-xs font-extrabold uppercase tracking-[0.08em] text-white transition-colors hover:bg-primary/85 disabled:cursor-not-allowed disabled:opacity-45"
            >
              <Plus className="size-4" aria-hidden="true" />
              {saving ? 'Saving…' : 'Add pair'}
            </button>
          </div>
        </div>
      </section>
    </section>
  )
}
