'use client'

import { useCallback, useEffect, useState } from 'react'
import { CreditCard } from 'lucide-react'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { getBrowserSupabase } from '@/lib/supabase'

type ServerPaySummary = {
  unpaidCount: number
  threshold: number
  pricePerStudent: number
  batchSize: number
  totalDue: number
  showModal: boolean
}

const SNOOZE_SESSION_KEY = 'skud-server-pay-snoozed'
const SNOOZE_COUNT_KEY = 'skud-server-pay-snooze-count'
const MAX_SNOOZES = 10

export function ServerPayModal() {
  const [summary, setSummary] = useState<ServerPaySummary | null>(null)
  const [verifying, setVerifying] = useState(false)
  const [verifyError, setVerifyError] = useState<string | null>(null)
  const [snoozed, setSnoozed] = useState(false)
  const [snoozeCount, setSnoozeCount] = useState(0)

  const load = useCallback(async () => {
    try {
      const { data } = await getBrowserSupabase().auth.getSession()
      const token = data.session?.access_token
      if (!token) return
      const response = await fetch('/api/admin/server-pay', {
        headers: { 'x-supabase-access-token': token },
        cache: 'no-store',
      })
      if (!response.ok) return
      setSummary(await response.json() as ServerPaySummary)
    } catch {
      // Keep the dashboard usable when the check fails; it retries on interval.
    }
  }, [])

  async function checkPaid() {
    setVerifying(true)
    setVerifyError(null)
    try {
      const { data } = await getBrowserSupabase().auth.getSession()
      const token = data.session?.access_token
      if (!token) throw new Error('no session')
      const response = await fetch('/api/admin/server-pay', {
        headers: { 'x-supabase-access-token': token },
        cache: 'no-store',
      })
      if (!response.ok) throw new Error('verification failed')
      const result = await response.json() as ServerPaySummary
      setSummary(result)
      if (result.showModal) {
        setVerifyError('Payment verification failed — your payment has not been confirmed yet. Please try again in a moment.')
      }
      // When the balance is settled the fresh summary hides this modal itself.
    } catch {
      setVerifyError('Payment verification failed — please try again in a moment.')
    } finally {
      setVerifying(false)
    }
  }

  useEffect(() => {
    try {
      setSnoozeCount(Number(localStorage.getItem(SNOOZE_COUNT_KEY)) || 0)
      setSnoozed(sessionStorage.getItem(SNOOZE_SESSION_KEY) === '1')
    } catch {
      // Storage unavailable — snoozing simply won't persist.
    }
    void load()
    const timer = setInterval(load, 30_000)
    return () => clearInterval(timer)
  }, [load])

  function snooze() {
    const count = snoozeCount + 1
    try {
      localStorage.setItem(SNOOZE_COUNT_KEY, String(count))
      sessionStorage.setItem(SNOOZE_SESSION_KEY, '1')
    } catch {
      // Storage unavailable — the modal just reappears next load.
    }
    setSnoozeCount(count)
    setSnoozed(true)
  }

  // --- REMOVED: dismissed check (was `if (!summary?.showModal || dismissed) return null`) ---
  if (!summary?.showModal) return null
  if (snoozed) return null

  const totalUsd = `$${summary.totalDue.toFixed(2)} USD`

  return (
    // --- CHANGED: onOpenChange no longer writes to sessionStorage / sets dismissed.
    // The dialog is non-dismissable (showCloseButton={false}); it closes on its own
    // once the server reports showModal: false after a successful payment check.
    <Dialog open onOpenChange={() => {}}>
      <DialogContent
        showCloseButton={false}
        className="top-auto bottom-0 left-0 right-0 max-h-[88dvh] w-full max-w-none translate-x-0 translate-y-0 overflow-y-auto rounded-t-2xl border-white/10 bg-[#111114] p-5 pb-[max(1.25rem,env(safe-area-inset-bottom))] text-white sm:top-1/2 sm:bottom-auto sm:left-1/2 sm:right-auto sm:max-w-md sm:-translate-x-1/2 sm:-translate-y-1/2 sm:rounded-xl sm:p-6"
      >
        <DialogHeader className="items-center text-center">
          <CreditCard className="size-8 text-primary" aria-hidden="true" />
          <DialogTitle className="text-xl font-extrabold text-white">Payment required</DialogTitle>
          <DialogDescription className="text-white/55">
            Kindly update your card so the outstanding balance can be collected.
          </DialogDescription>
        </DialogHeader>
        <div className="mt-4 divide-y divide-white/10 border-y border-white/10 text-sm">
          <div className="flex items-center justify-between gap-3 py-2.5">
            <span className="text-white/55">Students in this batch</span>
            <span className="font-mono font-semibold">{summary.batchSize} × ${summary.pricePerStudent.toFixed(2)}</span>
          </div>
          <div className="flex items-center justify-between gap-3 py-2.5">
            <span className="text-white/55">Total owed</span>
            <span className="font-mono font-extrabold">{totalUsd}</span>
          </div>
        </div>
        <p className="mt-3 text-xs leading-relaxed text-white/45">
          Please update or add funds to your card so the next automatic debit can be processed
          successfully. Please note: this interruption affects billing only — student access to
          copying services remains unaffected.
        </p>
        {verifyError && (
          <p role="alert" className="mt-3 rounded-md border border-primary/40 bg-primary/10 px-3 py-2.5 text-xs leading-relaxed text-primary">
            {verifyError}
          </p>
        )}
        <button
          type="button"
          onClick={() => void checkPaid()}
          disabled={verifying}
          className="mt-4 inline-flex min-h-11 w-full items-center justify-center rounded-md bg-primary px-4 text-xs font-extrabold uppercase tracking-[0.1em] text-white transition-colors hover:bg-primary/85 disabled:cursor-wait disabled:opacity-60"
        >
          {verifying ? 'Checking payment…' : 'Card updated'}
        </button>
        {snoozeCount < MAX_SNOOZES ? (
          <button
            type="button"
            onClick={snooze}
            className="mt-2 inline-flex min-h-10 w-full items-center justify-center rounded-md border border-white/15 px-4 text-[10px] font-extrabold uppercase tracking-[0.1em] text-white/60 transition-colors hover:border-white/35 hover:text-white"
          >
            Remind me later
          </button>
        ) : (
          <p className="mt-3 text-center text-[10px] leading-relaxed text-white/40">
            No reminders left on this device — please update your card.
          </p>
        )}
      </DialogContent>
    </Dialog>
  )
}