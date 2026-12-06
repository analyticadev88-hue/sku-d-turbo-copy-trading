'use client'

import { useState } from 'react'
import { getBrowserSupabase } from '@/lib/supabase'
import { loadClientSessionId } from './client-session'

type Account = { login: string; statusToken: string }

export function FundsRecheck({ account }: { account: Account }) {
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<{ text: string; error: boolean } | null>(null)

  async function recheck() {
    setBusy(true)
    setMessage(null)
    try {
      const { data } = await getBrowserSupabase().auth.getSession()
      const accessToken = data.session?.access_token
      if (!accessToken) throw new Error('no session')
      const response = await fetch('/api/mt5/recheck', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${account.statusToken}`,
          'Content-Type': 'application/json',
          'x-supabase-access-token': accessToken,
          'x-session-id': loadClientSessionId() ?? '',
        },
        body: JSON.stringify({ login: account.login }),
      })
      if (!response.ok) throw new Error('failed')
      setMessage({ text: 'Checking your account — this takes about a minute. This page updates by itself.', error: false })
    } catch {
      setMessage({ text: 'Could not start the check. Please try again in a few minutes.', error: true })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="mt-3">
      <button
        type="button"
        onClick={() => void recheck()}
        disabled={busy}
        className="inline-flex min-h-10 items-center justify-center rounded-sm bg-primary px-4 text-[10px] font-extrabold uppercase tracking-[0.1em] text-white transition-colors hover:bg-primary/85 disabled:cursor-wait disabled:opacity-60"
      >
        {busy ? 'Starting check…' : "I've added funds — check now"}
      </button>
      {message && (
        <p role="status" className={`mt-2 text-[10px] leading-relaxed ${message.error ? 'text-[#e52f49]' : 'text-white/60'}`}>{message.text}</p>
      )}
    </div>
  )
}
