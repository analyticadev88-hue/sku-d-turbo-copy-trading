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
  modalVariant: 'payment_due' | 'insufficient_funds'
}

export function ServerPayModal() {
  const [summary, setSummary] = useState<ServerPaySummary | null>(null)
  const [checking, setChecking] = useState(false)
  const [checked, setChecked] = useState(false)
  const [dismissed, setDismissed] = useState(false)
  const [toastMessage, setToastMessage] = useState<string | null>(null)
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
      const nextSummary = await fetchSummary()
      setSummary(nextSummary)
      if (nextSummary.showModal) setDismissed(false)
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

  useEffect(() => {
    if (!toastMessage) return
    const timer = window.setTimeout(() => setToastMessage(null), 5_000)
    return () => window.clearTimeout(timer)
  }, [toastMessage])

  async function recheckPayment() {
    setChecking(true)
    setChecked(false)
    setDismissed(false)
    setToastMessage(null)
    setErrorMessage(null)
    try {
      const nextSummary = await fetchSummary()
      setSummary(nextSummary)
      if (nextSummary.unpaidCount < nextSummary.threshold) {
        setDismissed(true)
      } else if (nextSummary.modalVariant === 'insufficient_funds') {
        setToastMessage('Please check back later for an update.')
      } else {
        setChecked(true)
      }
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : 'Could not recheck server payment status.')
    } finally {
      setChecking(false)
    }
  }

  const insufficientFundsNotice = summary?.modalVariant === 'insufficient_funds'
  if ((!summary?.showModal && !checked) || dismissed || (!insufficientFundsNotice && remindLater)) return null

  const paymentStatus = summary
    ? `Payment verification is still pending. Server records show ${summary.unpaidCount} approved students without server-payment coverage.`
    : ''

  return (
    <Dialog open onOpenChange={() => {}}>
      <DialogContent
        showCloseButton={false}
        className="top-auto bottom-4 left-0 right-0 max-h-[88dvh] w-full max-w-none translate-x-0 translate-y-0 overflow-y-auto rounded-2xl border-white/10 bg-[#111114] p-5 pb-[max(1.25rem,env(safe-area-inset-bottom))] text-white sm:top-1/2 sm:bottom-auto sm:left-1/2 sm:right-auto sm:max-w-md sm:-translate-x-1/2 sm:-translate-y-1/2 sm:rounded-xl sm:p-6"
      >
        <DialogHeader className="items-center text-center">
          <CreditCard className="size-8 text-primary" aria-hidden="true" />
          <DialogTitle className="text-xl font-extrabold text-white">
            {insufficientFundsNotice ? 'Insufficient funds' : 'Server payment due'}
          </DialogTitle>
          <DialogDescription className="text-white/55">
            {insufficientFundsNotice
              ? 'The automatic charge for your MT5 API licence was declined due to insufficient funds. Please update your payment method to avoid interruption to your MT5 API licensing service.'
              : `The ${summary?.threshold}-student server batch is ready for payment. After updating your card, recheck the server records below.`}
          </DialogDescription>
        </DialogHeader>
        <p className="mt-1 text-center text-xs leading-relaxed text-white/45">
          “Card updated” checks server records only; it does not charge your card or confirm a payment.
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
        {toastMessage && (
          <p
            role="status"
            aria-live="polite"
            className="mt-3 rounded-md border border-white/15 bg-white/10 px-3 py-2.5 text-center text-xs leading-relaxed text-white/85"
          >
            {toastMessage}
          </p>
        )}
        {summary?.modalVariant === 'payment_due' && (
          <button
            type="button"
            onClick={() => setRemindLater(true)}
            className="inline-flex min-h-10 w-full items-center justify-center rounded-md border border-white/15 px-4 text-[10px] font-extrabold uppercase tracking-[0.1em] text-white/60 transition-colors hover:border-white/35 hover:text-white"
          >
            Remind me later
          </button>
        )}
      </DialogContent>
    </Dialog>
  )
}