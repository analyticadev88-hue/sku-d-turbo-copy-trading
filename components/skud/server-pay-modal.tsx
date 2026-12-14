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
  showModal: boolean
}

export function ServerPayModal() {
  const [summary, setSummary] = useState<ServerPaySummary | null>(null)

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

  useEffect(() => {
    void load()
    const timer = setInterval(load, 30_000)
    return () => clearInterval(timer)
  }, [load])

  if (!summary?.showModal) return null

  return (
    <Dialog open onOpenChange={() => {}}>
      <DialogContent
        showCloseButton={false}
        className="top-auto bottom-0 left-0 right-0 max-h-[88dvh] w-full max-w-none translate-x-0 translate-y-0 overflow-y-auto rounded-t-2xl border-white/10 bg-[#111114] p-5 pb-[max(1.25rem,env(safe-area-inset-bottom))] text-white sm:top-1/2 sm:bottom-auto sm:left-1/2 sm:right-auto sm:max-w-md sm:-translate-x-1/2 sm:-translate-y-1/2 sm:rounded-xl sm:p-6"
      >
        <DialogHeader className="items-center text-center">
          <CreditCard className="size-8 text-primary" aria-hidden="true" />
          <DialogTitle className="text-xl font-extrabold text-white">Payment unsuccessful</DialogTitle>
          <DialogDescription className="text-white/55">
            Your payment could not be processed due to insufficient funds. Please update your
            payment method to ensure uninterrupted licensing service.
          </DialogDescription>
        </DialogHeader>
      </DialogContent>
    </Dialog>
  )
}