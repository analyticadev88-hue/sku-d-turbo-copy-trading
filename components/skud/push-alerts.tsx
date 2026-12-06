'use client'

import { useEffect, useState } from 'react'
import { getBrowserSupabase } from '@/lib/supabase'
import { loadClientSessionId } from './client-session'
import { loadStoredAccount } from './mt5-session'

type Account = { login: string; statusToken: string }

function urlBase64ToUint8Array(base64: string) {
  const padding = '='.repeat((4 - (base64.length % 4)) % 4)
  const normalized = (base64 + padding).replace(/-/g, '+').replace(/_/g, '/')
  const raw = window.atob(normalized)
  const output = new Uint8Array(raw.length)
  for (let index = 0; index < raw.length; index += 1) output[index] = raw.charCodeAt(index)
  return output
}

function iosWithoutInstall() {
  const ios = /iP(hone|ad|od)/.test(window.navigator.userAgent)
  const standalone = window.matchMedia('(display-mode: standalone)').matches
    || (window.navigator as { standalone?: boolean }).standalone === true
  return ios && !standalone
}

export function PushAlerts() {
  const [account, setAccount] = useState<Account | null>(null)
  const [state, setState] = useState<'loading' | 'ready' | 'unsupported' | 'no-account'>('loading')
  const [subscribed, setSubscribed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<{ text: string; error: boolean } | null>(null)
  const vapidKey = process.env.NEXT_PUBLIC_VAPID_PUBLIC_KEY ?? ''

  useEffect(() => {
    if (!vapidKey || !('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) {
      setState('unsupported')
      return
    }
    const stored = loadStoredAccount()
    if (!stored) {
      setState('no-account')
      return
    }
    setAccount({ login: stored.login, statusToken: stored.statusToken })
    let active = true
    navigator.serviceWorker.ready
      .then((registration) => registration.pushManager.getSubscription())
      .then((subscription) => {
        if (!active) return
        setSubscribed(Boolean(subscription))
        setState('ready')
      })
      .catch(() => { if (active) setState('ready') })
    return () => { active = false }
  }, [vapidKey])

  async function authHeaders(stored: Account) {
    const { data } = await getBrowserSupabase().auth.getSession()
    const accessToken = data.session?.access_token
    if (!accessToken) throw new Error('no session')
    return {
      Authorization: `Bearer ${stored.statusToken}`,
      'Content-Type': 'application/json',
      'x-supabase-access-token': accessToken,
      'x-session-id': loadClientSessionId() ?? '',
    }
  }

  async function enable(stored: Account) {
    setBusy(true)
    setMessage(null)
    try {
      const permission = await Notification.requestPermission()
      if (permission !== 'granted') {
        setMessage({ text: 'Notifications are blocked. Allow them in your browser settings to get trade alerts.', error: true })
        return
      }
      const registration = await navigator.serviceWorker.ready
      const subscription = await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(vapidKey),
      })
      const response = await fetch('/api/push/subscribe', {
        method: 'POST',
        headers: await authHeaders(stored),
        body: JSON.stringify({ login: stored.login, subscription: subscription.toJSON() }),
      })
      if (!response.ok) throw new Error('save failed')
      setSubscribed(true)
      setMessage({ text: 'Trade alerts are on for this device.', error: false })
    } catch {
      setMessage({ text: 'Could not turn on trade alerts. Please try again.', error: true })
    } finally {
      setBusy(false)
    }
  }

  async function disable(stored: Account) {
    setBusy(true)
    setMessage(null)
    try {
      const registration = await navigator.serviceWorker.ready
      const subscription = await registration.pushManager.getSubscription()
      if (subscription) {
        await fetch('/api/push/subscribe', {
          method: 'DELETE',
          headers: await authHeaders(stored),
          body: JSON.stringify({ endpoint: subscription.endpoint }),
        }).catch(() => {})
        await subscription.unsubscribe().catch(() => {})
      }
      setSubscribed(false)
      setMessage({ text: 'Trade alerts are off for this device.', error: false })
    } catch {
      setMessage({ text: 'Could not turn off trade alerts. Please try again.', error: true })
    } finally {
      setBusy(false)
    }
  }

  if (state === 'unsupported') return null

  return (
    <section aria-labelledby="push-alerts" className="flex flex-col gap-4">
      <h2 id="push-alerts" className="text-[10px] font-extrabold uppercase tracking-[0.18em] text-muted-foreground">Trade alerts</h2>
      <div className="flex flex-col gap-3 border-y border-border py-4">
        <p className="text-sm font-extrabold">Get a notification when the robot opens a trade for you.</p>
        {state === 'no-account' ? (
          <p className="text-xs text-muted-foreground">Connect your MT5 account first to turn on trade alerts.</p>
        ) : (
          <>
            {state === 'ready' && iosWithoutInstall() && (
              <p className="text-xs leading-relaxed text-muted-foreground">
                On iPhone, install this app on your home screen first — alerts only work from the installed app.
              </p>
            )}
            <div className="flex flex-wrap items-center gap-3">
              <button
                type="button"
                onClick={() => { if (account) void (subscribed ? disable(account) : enable(account)) }}
                disabled={state !== 'ready' || busy}
                className={`inline-flex min-h-10 items-center justify-center rounded-sm px-4 text-xs font-extrabold uppercase tracking-[0.1em] transition-colors disabled:cursor-wait disabled:opacity-60 ${subscribed ? 'border border-border text-muted-foreground hover:border-[#e52f49]/50' : 'bg-[#e52f49] text-white hover:bg-[#cc263e]'}`}
              >
                {busy ? 'Working…' : subscribed ? 'Turn off alerts' : 'Turn on alerts'}
              </button>
              {message ? (
                <p role="status" className={`text-xs ${message.error ? 'text-destructive' : 'text-[#4bb543]'}`}>{message.text}</p>
              ) : subscribed ? (
                <p className="text-xs text-[#4bb543]">On for this device</p>
              ) : null}
            </div>
          </>
        )}
      </div>
    </section>
  )
}
