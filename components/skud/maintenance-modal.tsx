'use client'

import { RefreshCw } from 'lucide-react'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'

// Temporary maintenance notice — flip to false (or delete this component) when the server update is done.
const MAINTENANCE_MODE = false

export function MaintenanceModal() {
  if (!MAINTENANCE_MODE) return null

  return (
    <Dialog open onOpenChange={() => {}}>
      <DialogContent
        showCloseButton={false}
        className="top-auto bottom-0 left-0 right-0 w-full max-w-none translate-x-0 translate-y-0 rounded-t-2xl border-white/10 bg-[#111114] p-6 pb-[max(1.5rem,env(safe-area-inset-bottom))] text-white sm:top-1/2 sm:bottom-auto sm:left-1/2 sm:right-auto sm:max-w-sm sm:-translate-x-1/2 sm:-translate-y-1/2 sm:rounded-xl"
      >
        <DialogHeader className="items-center text-center">
          <span className="inline-flex size-12 items-center justify-center rounded-full bg-primary/15 text-primary">
            <RefreshCw className="size-6 animate-spin" aria-hidden="true" />
          </span>
          <DialogTitle className="text-xl font-extrabold text-white">Scheduled maintenance</DialogTitle>
          <DialogDescription className="text-white/55">
            Scheduled maintenance is on — a server update is ongoing.
          </DialogDescription>
        </DialogHeader>
        <p className="mt-1 text-center text-sm font-semibold text-white/80">
          Trading will resume after maintenance is complete.
        </p>
      </DialogContent>
    </Dialog>
  )
}
