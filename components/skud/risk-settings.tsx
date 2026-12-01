'use client'

import { useEffect, useState } from 'react'
import { getBrowserSupabase } from '@/lib/supabase'
import { loadClientSessionId } from './client-session'
import { loadStoredAccount } from './mt5-session'

const SIZE_STEPS = [0.25, 0.5, 1, 1.5, 2]
const SIZE_NAMES = ['Very small', 'Small', 'Standard', 'Large', 'Very large']
const TRADE_LIMITS = [1, 2, 3, 5, 0]

function sizeExample(multiplier: number) {
  const scaled = 10 * multiplier
  const amount = Number.isInteger(scaled) ? `$${scaled}` : `$${scaled.toFixed(2)}`
  return `If a standard trade wins or loses $10, yours wins or loses ${amount}.`
}

export function RiskSettings() {
  const [account, setAccount] = useState<{ login: string; statusToken: string } | null>(null)
  const [sizeIndex, setSizeIndex] = useState(SIZE_STEPS.indexOf(1))
  const [maxTrades, setMaxTrades] = useState(0)
  const [state, setState] = useState<'loading' | 'ready' | 'unavailable'>('loading')
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState<{ text: string; error: boolean } | null>(null)

  useEffect(() => {
    const stored = loadStoredAccount()
    if (!stored) {
      setState('unavailable')
      return
    }
    setAccount({ login: stored.login, statusToken: stored.statusToken })
    let active = true
    async function load() {
      try {
        const { data } = await getBrowserSupabase().auth.getSession()
        const accessToken = data.session?.access_token
        if (!accessToken) throw new Error('no session')
        const response = await fetch(`/api/mt5/risk?login=${encodeURIComponent(stored!.login)}`, {
          headers: {
            Authorization: `Bearer ${stored!.statusToken}`,
            'x-supabase-access-token': accessToken,
            'x-session-id': loadClientSessionId() ?? '',
          },
          cache: 'no-store',
        })
        const result = await response.json() as { volumeMultiplier?: number; maxPositions?: number }
        if (!response.ok) throw new Error('unavailable')
        if (!active) return
        const index = SIZE_STEPS.indexOf(Number(result.volumeMultiplier))
        setSizeIndex(index >= 0 ? index : SIZE_STEPS.indexOf(1))
        setMaxTrades(Number(result.maxPositions) || 0)
        setState('ready')
      } catch {
        if (active) setState('unavailable')
      }
    }
    void load()
    return () => { active = false }
  }, [])

  async function save() {
    if (!account) return
    setSaving(true)
    setMessage(null)
    try {
      const { data } = await getBrowserSupabase().auth.getSession()
      const accessToken = data.session?.access_token
      if (!accessToken) throw new Error('Your session has expired. Please sign in again.')
      const response = await fetch('/api/mt5/risk', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${account.statusToken}`,
          'x-supabase-access-token': accessToken,
          'x-session-id': loadClientSessionId() ?? '',
        },
        body: JSON.stringify({
          login: account.login,
          volumeMultiplier: SIZE_STEPS[sizeIndex],
          maxPositions: maxTrades,
        }),
      })
      const result = await response.json() as { error?: string }
      if (!response.ok) throw new Error(result.error ?? 'Could not save your risk settings.')
      setMessage({ text: 'Risk settings saved. They apply to new trades from now on.', error: false })
    } catch (error) {
      setMessage({ text: error instanceof Error ? error.message : 'Could not save your risk settings.', error: true })
    } finally {
      setSaving(false)
    }
  }

  if (state === 'unavailable') return null

  const multiplier = SIZE_STEPS[sizeIndex]

  return (
    <section aria-labelledby="risk-settings" className="flex flex-col gap-4">
      <h2 id="risk-settings" className="text-[10px] font-extrabold uppercase tracking-[0.18em] text-muted-foreground">Risk settings</h2>
      <div className="flex flex-col gap-5 border-y border-border py-4">
        <div>
          <p className="text-sm font-extrabold">Trade size</p>
          <p className="mt-1 text-xs text-muted-foreground">How much each trade wins or loses for you.</p>
          <p className="mt-3 text-lg font-extrabold text-[#e52f49]">{SIZE_NAMES[sizeIndex]}</p>
          <input
            type="range"
            min={0}
            max={SIZE_STEPS.length - 1}
            step={1}
            value={sizeIndex}
            disabled={state !== 'ready' || saving}
            onChange={(event) => setSizeIndex(Number(event.target.value))}
            aria-label="Trade size"
            className="mt-2 w-full accent-[#e52f49] disabled:opacity-50"
          />
          <div className="mt-1 flex justify-between text-[9px] font-bold uppercase tracking-[0.08em] text-muted-foreground">
            <span>Smaller wins &amp; losses</span>
            <span>Bigger wins &amp; losses</span>
          </div>
          <p className="mt-2 text-xs leading-relaxed text-muted-foreground">{sizeExample(multiplier)}</p>
          {multiplier !== 1 && (
            <p className="mt-1 text-xs leading-relaxed text-muted-foreground">Most clients stay on Standard.</p>
          )}
        </div>
        <div>
          <p className="text-sm font-extrabold">Max open trades</p>
          <p className="mt-1 text-xs text-muted-foreground">The most trades the robot can have open for you at the same time. At your limit, it waits for one to close before opening another.</p>
          <div className="mt-3 flex flex-wrap gap-2">
            {TRADE_LIMITS.map((limit) => (
              <button
                key={limit}
                type="button"
                disabled={state !== 'ready' || saving}
                onClick={() => setMaxTrades(limit)}
                aria-pressed={maxTrades === limit}
                className={`min-h-9 rounded-sm border px-3 text-xs font-extrabold transition-colors disabled:opacity-50 ${maxTrades === limit ? 'border-[#e52f49] bg-[#e52f49] text-white' : 'border-border text-muted-foreground hover:border-[#e52f49]/50'}`}
              >
                {limit === 0 ? 'Unlimited' : limit}
              </button>
            ))}
          </div>
        </div>
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={() => void save()}
            disabled={state !== 'ready' || saving}
            className="inline-flex min-h-10 items-center justify-center rounded-sm bg-[#e52f49] px-4 text-xs font-extrabold uppercase tracking-[0.1em] text-white transition-colors hover:bg-[#cc263e] disabled:cursor-wait disabled:opacity-60"
          >
            {saving ? 'Saving…' : 'Save risk settings'}
          </button>
          {message && (
            <p role="status" className={`text-xs ${message.error ? 'text-destructive' : 'text-[#4bb543]'}`}>{message.text}</p>
          )}
        </div>
        <p className="text-[10px] leading-relaxed text-muted-foreground">
          The robot chooses every instrument automatically — these settings only control how much and how many.
        </p>
      </div>
    </section>
  )
}
