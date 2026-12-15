'use client'

import { useCallback, useEffect, useState } from 'react'
import { RefreshCw, ShieldCheck } from 'lucide-react'
import { getBrowserSupabase } from '@/lib/supabase'

type SubscriptionRow = {
  id: string
  email: string
  expiresAt: string
  mentorName: string
}

type SubscriptionSummary = {
  expired: SubscriptionRow[]
  expiring: SubscriptionRow[]
  nearExpiryDays: number
}

type SweepResult = {
  checked?: number
  deactivated?: { login: string; email: string }[]
  failed?: { login: string; email: string; error: string }[]
  verified?: boolean
  verificationError?: string
  error?: string
}

function formatDate(value: string) {
  return new Date(value).toLocaleDateString(undefined, {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  })
}

export function AdminSubscriptions() {
  const [summary, setSummary] = useState<SubscriptionSummary | null>(null)
  const [loading, setLoading] = useState(true)
  const [checking, setChecking] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [checkMessage, setCheckMessage] = useState<{ text: string; error: boolean } | null>(null)

  const load = useCallback(async () => {
    setLoadError(null)
    setLoading(true)
    try {
      const { data } = await getBrowserSupabase().auth.getSession()
      const token = data.session?.access_token
      if (!token) throw new Error('Sign in to continue.')
      const response = await fetch('/api/admin/subscriptions', {
        headers: { 'x-supabase-access-token': token },
        cache: 'no-store',
      })
      const result = await response.json() as SubscriptionSummary & { error?: string }
      if (!response.ok) throw new Error(result.error ?? 'Could not load subscription status.')
      setSummary(result)
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : 'Could not load subscription status.')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  async function checkExpiredAccess() {
    setChecking(true)
    setCheckMessage(null)
    try {
      const { data } = await getBrowserSupabase().auth.getSession()
      const token = data.session?.access_token
      if (!token) throw new Error('Sign in to continue.')
      const response = await fetch('/api/admin/clients/sweep-expired', {
        method: 'POST',
        headers: { 'x-supabase-access-token': token },
        cache: 'no-store',
      })
      const result = await response.json() as SweepResult
      if (!response.ok) throw new Error(result.error ?? 'Could not verify expired access.')

      const deactivated = result.deactivated ?? []
      const failed = result.failed ?? []
      const checkedCount = result.checked ?? 0
      const checkedLabel = `${checkedCount} linked account${checkedCount === 1 ? '' : 's'}`
      const messages = []
      if (!result.verified) {
        messages.push('The bridge did not confirm the post-deactivation status.')
      } else if (failed.length === 0) {
        messages.push(`Verified no expired linked MT5 accounts are active (${checkedLabel} checked).`)
      } else {
        messages.push(
          `Checked bridge status for ${checkedLabel}; ${failed.length} expired login${failed.length === 1 ? '' : 's'} remain active or could not be deactivated.`,
        )
      }
      if (deactivated.length > 0) {
        messages.push(`Deactivated ${deactivated.length} expired MT5 login${deactivated.length === 1 ? '' : 's'}.`)
      }
      if (failed.length > 0) {
        messages.push(`Still active or failed: ${failed.map((item) => `${item.login} (${item.error})`).join('; ')}.`)
      }
      if (result.verificationError) messages.push(result.verificationError)
      setCheckMessage({ text: messages.join(' '), error: !result.verified || failed.length > 0 || Boolean(result.verificationError) })
      await load()
    } catch (error) {
      setCheckMessage({
        text: error instanceof Error ? error.message : 'Could not verify expired access.',
        error: true,
      })
    } finally {
      setChecking(false)
    }
  }

  function renderRows(rows: SubscriptionRow[], expired: boolean) {
    if (rows.length === 0) {
      return (
        <p className="rounded-xl border border-dashed border-white/15 p-5 text-center text-sm text-white/45">
          {expired ? 'No expired subscriptions.' : `No subscriptions expiring within ${summary?.nearExpiryDays ?? 7} days.`}
        </p>
      )
    }

    return (
      <div className="flex flex-col gap-3">
        {rows.map((row) => (
          <article key={row.id} className="rounded-xl border border-white/15 bg-[#111114] p-4">
            <p className="break-all text-sm font-bold">{row.email}</p>
            <p className="mt-2 text-xs text-white/55">
              {expired ? 'Expired' : 'Expires'} {formatDate(row.expiresAt)}
              <span className="mx-2 text-white/25">·</span>
              {row.mentorName}
            </p>
          </article>
        ))}
      </div>
    )
  }

  return (
    <section className="mx-auto max-w-3xl">
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="text-[10px] font-extrabold uppercase tracking-[0.2em] text-white/45">Admin access</p>
          <h1 className="mt-2 text-xl font-extrabold">Subscriptions</h1>
          <p className="mt-1 text-sm text-white/55">
            Review expired subscriptions and those expiring within {summary?.nearExpiryDays ?? 7} days.
          </p>
        </div>
        <div className="flex shrink-0 gap-2">
          <button
            type="button"
            onClick={() => void load()}
            disabled={loading}
            aria-label="Refresh subscriptions"
            className="inline-flex min-h-10 items-center gap-2 rounded-md border border-white/15 px-3 text-xs font-extrabold text-white transition-colors hover:border-primary/50 hover:text-primary disabled:cursor-wait disabled:opacity-50"
          >
            <RefreshCw className={`size-4 ${loading ? 'animate-spin' : ''}`} aria-hidden="true" />
            Refresh
          </button>
          <button
            type="button"
            onClick={() => void checkExpiredAccess()}
            disabled={checking}
            className="inline-flex min-h-10 items-center gap-2 rounded-md border border-primary/50 px-3 text-xs font-extrabold text-primary transition-colors hover:bg-primary/10 disabled:cursor-wait disabled:opacity-50"
          >
            <ShieldCheck className="size-4" aria-hidden="true" />
            {checking ? 'Checking…' : 'Verify expired access'}
          </button>
        </div>
      </div>

      {loadError && <p role="alert" className="mt-4 text-sm text-primary">{loadError}</p>}
      {checkMessage && (
        <p role={checkMessage.error ? 'alert' : 'status'} className={`mt-4 text-sm ${checkMessage.error ? 'text-primary' : 'text-[#4bb543]'}`}>
          {checkMessage.text}
        </p>
      )}
      <p className="mt-3 text-xs leading-relaxed text-white/45">
        App access is blocked automatically at expiry. The check deactivates expired MT5 logins and
        verifies the bridge no longer reports them as active; saved login mappings are retained.
      </p>

      {summary && (
        <div className="mt-6 flex flex-col gap-7">
          <section>
            <div className="mb-3 flex items-center justify-between">
              <h2 className="text-sm font-extrabold uppercase tracking-[0.12em]">Expiring soon</h2>
              <span className="text-xs text-white/45">{summary.expiring.length}</span>
            </div>
            {renderRows(summary.expiring, false)}
          </section>
          <section>
            <div className="mb-3 flex items-center justify-between">
              <h2 className="text-sm font-extrabold uppercase tracking-[0.12em]">Expired</h2>
              <span className="text-xs text-white/45">{summary.expired.length}</span>
            </div>
            {renderRows(summary.expired, true)}
          </section>
        </div>
      )}
    </section>
  )
}
