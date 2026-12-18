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
  showModal: boolean
}

export function ServerPayModal() {
  const [summary, setSummary] = useState<ServerPaySummary | null>(null)
  const [checking, setChecking] = useState(false)
  const [checked, setChecked] = useState(false)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [remindLater, setRemindLater] = useState(false)

  const fetchSummary = useCallback(async () => {
    const { data, error } = await getBrowserSupabase().auth.getSession()
    if (error) throw new Error('Could not read the admin session. Please try again.')
    const token = data.session?.access_token
    if (!token) throw new Error('Your admin session has expired. Please sign in again.')

    const response = await fetch('/api/admin/server-pay', {
      headers: { 'x-supabase-access-token': token },
      cache: 'no-store',
    })
    if (!response.ok) throw new Error('Could not recheck server payment status. Please try again.')
    return await response.json() as ServerPaySummary
  }, [])

  const load = useCallback(async () => {
    try {
      setSummary(await fetchSummary())
      setErrorMessage(null)
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : 'Could not recheck server payment status.')
    }
  }, [fetchSummary])

  useEffect(() => {
    void load()
    const timer = setInterval(load, 30_000)
    return () => clearInterval(timer)
  }, [load])

  useEffect(() => {
    const reopenReminder = () => {
      if (document.visibilityState === 'visible') setRemindLater(false)
    }
    document.addEventListener('visibilitychange', reopenReminder)
    return () => document.removeEventListener('visibilitychange', reopenReminder)
  }, [])

  async function recheckPayment() {
    setChecking(true)
    setChecked(false)
    setErrorMessage(null)
    try {
      setSummary(await fetchSummary())
      setChecked(true)
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : 'Could not recheck server payment status.')
    } finally {
      setChecking(false)
    }
  }

  if ((!summary?.showModal && !checked) || remindLater) return null

  const paymentStatus = summary?.showModal
    ? `Server records still show ${summary.unpaidCount} approved students without server-payment coverage.`
    : summary && summary.unpaidCount === 0
      ? 'Server records show no approved students awaiting server-payment coverage.'
      : `No full ${summary?.threshold}-student server batch is currently due (${summary?.unpaidCount} approved students are awaiting coverage).`

  return (
    <Dialog open onOpenChange={() => {}}>
      <DialogContent
        showCloseButton={false}
        className="top-auto bottom-4 left-0 right-0 max-h-[88dvh] w-full max-w-none translate-x-0 translate-y-0 overflow-y-auto rounded-2xl border-white/10 bg-[#111114] p-5 pb-[max(1.25rem,env(safe-area-inset-bottom))] text-white sm:top-1/2 sm:bottom-auto sm:left-1/2 sm:right-auto sm:max-w-md sm:-translate-x-1/2 sm:-translate-y-1/2 sm:rounded-xl sm:p-6"
      >
        <DialogHeader className="items-center text-center">
          <CreditCard className="size-8 text-primary" aria-hidden="true" />
          <DialogTitle className="text-xl font-extrabold text-white">
            {summary?.showModal ? 'Server payment due' : 'Server payment status'}
          </DialogTitle>
          <DialogDescription className="text-white/55">
            {summary?.showModal
              ? `The ${summary.threshold}-student server batch is ready for payment. After updating your card, recheck the server records below.`
              : 'The server records have been rechecked.'}
          </DialogDescription>
        </DialogHeader>
        <p className="mt-1 text-center text-xs leading-relaxed text-white/45">
          Rechecking only reads the server records; it does not mark students paid or verify a card charge.
        </p>
        {checked && summary && (
          <p role="status" className="mt-2 rounded-md border border-white/10 bg-white/5 px-3 py-2.5 text-xs leading-relaxed text-white/75">
            {paymentStatus}
          </p>
        )}
        {errorMessage && (
          <p role="alert" className="mt-2 rounded-md border border-primary/40 bg-primary/10 px-3 py-2.5 text-xs leading-relaxed text-primary">
            {errorMessage}
          </p>
        )}
        <button
          type="button"
          onClick={() => void recheckPayment()}
          disabled={checking}
          className="mt-3 inline-flex min-h-11 w-full items-center justify-center rounded-md bg-primary px-4 text-xs font-extrabold uppercase tracking-[0.1em] text-white transition-colors hover:bg-primary/85 disabled:cursor-wait disabled:opacity-60"
        >
          {checking ? 'Checking status…' : 'Card updated'}
        </button>
        {summary?.showModal ? (
          <button
            type="button"
            onClick={() => setRemindLater(true)}
            className="inline-flex min-h-10 w-full items-center justify-center rounded-md border border-white/15 px-4 text-[10px] font-extrabold uppercase tracking-[0.1em] text-white/60 transition-colors hover:border-white/35 hover:text-white"
          >
            Remind me later
          </button>
        ) : (
          <button
            type="button"
            onClick={() => setChecked(false)}
            className="inline-flex min-h-10 w-full items-center justify-center rounded-md border border-white/15 px-4 text-[10px] font-extrabold uppercase tracking-[0.1em] text-white/60 transition-colors hover:border-white/35 hover:text-white"
          >
            Done
          </button>
        )}
      </DialogContent>
    </Dialog>
  )
}