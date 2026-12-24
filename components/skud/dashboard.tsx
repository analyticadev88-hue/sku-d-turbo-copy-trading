'use client'

import { useEffect, useRef, useState } from 'react'
import { DotLottieReact } from '@lottiefiles/dotlottie-react'
import {
  ArrowRight,
  House,
  LifeBuoy,
  LogOut,
  RefreshCw,
  UserRound,
  Zap,
} from 'lucide-react'
import { getBrowserSupabase } from '@/lib/supabase'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { clearStoredAccount, loadStoredAccount } from './mt5-session'
import { clearClientSessionId, loadClientSessionId } from './client-session'
import { DerivMark } from './deriv-logo'
import { MaintenanceModal } from './maintenance-modal'
import { Mt5ConnectDialog } from './mt5-connect'
import { RiskSettings } from './risk-settings'
import { PushAlerts } from './push-alerts'
import { FundsRecheck } from './funds-recheck'

const DEFAULT_MENTOR_ID = 'SkudTurbo'

// After a restart the terminal takes minutes to relaunch and start
// heartbeating — keep the button locked so it can't be spam-restarted.
const RESTART_COOLDOWN_MS = 5 * 60 * 1000

function firstNameFromEmail(email: string | null) {
  if (!email) return ''
  const local = email.split('@')[0] ?? ''
  const raw = (local.split(/[._\-+]/)[0] ?? '').replace(/[^a-zA-Z]/g, '')
  if (!raw) return ''
  return raw.charAt(0).toUpperCase() + raw.slice(1)
}

function greetingForHour(hour: number) {
  if (hour < 12) return 'Good morning'
  if (hour < 17) return 'Good afternoon'
  return 'Good evening'
}

function balanceFreshness(updatedAt: number | null | undefined) {
  if (typeof updatedAt !== 'number' || !Number.isFinite(updatedAt)) return 'Update time unavailable'
  const ageSeconds = Math.max(0, Math.floor(Date.now() / 1000 - updatedAt))
  if (ageSeconds < 60) return 'Updated just now'
  if (ageSeconds < 3600) return `Updated ${Math.floor(ageSeconds / 60)}m ago`
  if (ageSeconds < 86400) return `Updated ${Math.floor(ageSeconds / 3600)}h ago`
  return `Last updated ${new Date(updatedAt * 1000).toLocaleDateString()}`
}

type DashboardProps = { preview?: boolean; membershipExpiresAt?: string }
type Tab = 'home' | 'profile'
type LiveMt5Account = { login: string; server: string; statusToken: string }
type Mt5Status = {
  terminal_connected?: boolean
  last_ea_connected?: boolean
  mt5_login_confirmed?: boolean
  copying_ready?: boolean | null
  balance?: number
  currency?: string
  balance_source?: string
  message?: string
  state?: string
  balance_updated_at?: number | null
  last_trade_issue?: { status: string; result_message: string; created_at: number } | null
}

export function Dashboard({ preview = false, membershipExpiresAt }: DashboardProps) {
  const [tab, setTab] = useState<Tab>('home')
  const [accountConnected, setAccountConnected] = useState(preview)
  const [mentorId, setMentorId] = useState(preview ? DEFAULT_MENTOR_ID : 'Pending setup')
  const [liveAccount, setLiveAccount] = useState<LiveMt5Account | null>(null)
  const [liveStatus, setLiveStatus] = useState<Mt5Status | null>(null)
  const [statusRefreshing, setStatusRefreshing] = useState(false)
  const [statusRefreshError, setStatusRefreshError] = useState<string | null>(null)
  const [accountDialogOpen, setAccountDialogOpen] = useState(false)
  const [accountSheetOpen, setAccountSheetOpen] = useState(false)
  const [disconnecting, setDisconnecting] = useState(false)
  const [disconnectError, setDisconnectError] = useState<string | null>(null)
  const [userEmail, setUserEmail] = useState<string | null>(null)
  const [username, setUsername] = useState('')
  const [restartBusy, setRestartBusy] = useState(false)
  const [restartCooldownUntil, setRestartCooldownUntil] = useState<number | null>(null)
  const [restartMessage, setRestartMessage] = useState<string | null>(null)
  const statusRequestInFlight = useRef(false)
  const refreshStatusRef = useRef<(() => Promise<void>) | null>(null)

  useEffect(() => {
    if (preview) return
    let active = true
    getBrowserSupabase().auth.getUser().then(({ data }) => {
      if (active) {
        setUserEmail(data.user?.email ?? null)
        const savedUsername = data.user?.user_metadata?.username
        setUsername(typeof savedUsername === 'string' ? savedUsername : '')
      }
    }).catch(() => {})
    return () => { active = false }
  }, [preview])

  const greeting = greetingForHour(new Date().getHours())
  const firstName = preview ? 'Skud' : username || firstNameFromEmail(userEmail)
  const mt5LoginConfirmed = liveStatus?.mt5_login_confirmed ??
    (liveStatus?.terminal_connected === true || liveStatus?.state === 'connected')
  const copyingReady = liveStatus?.copying_ready ??
    (liveStatus?.state === 'connected' ? true : undefined)
  const connectionConfirmed = mt5LoginConfirmed || liveStatus?.last_ea_connected === true
  const statusLabel = preview ? 'Preview'
    : liveStatus?.state === 'sleeping' ? 'Paused'
    : liveStatus?.state === 'server_mismatch' ? 'Check MT5 server'
    : connectionConfirmed || copyingReady === true ? 'Connected'
    : liveStatus?.state === 'disconnected' ? 'Reconnecting…'
    : liveStatus?.state === 'login_unverified' ? 'Login not confirmed'
    : 'Checking…'
  const statusColor = statusLabel === 'Connected' || statusLabel === 'Preview'
    ? 'text-[#4bb543]'
    : statusLabel === 'Check MT5 server'
      ? 'text-[#e52f49]'
      : 'text-amber-400'

  useEffect(() => {
    if (preview) return
    const account = loadStoredAccount()
    if (!account) return
    setLiveAccount(account)
    setLiveStatus({ message: 'Account added to the host server.' })
    setAccountConnected(true)
    setMentorId(DEFAULT_MENTOR_ID)
  }, [preview])

  useEffect(() => {
    if (!liveAccount) return
    const account = liveAccount

    let active = true
    let stopped = false

    async function refreshStatus() {
      if (!active || stopped || statusRequestInFlight.current) return
      statusRequestInFlight.current = true
      setStatusRefreshing(true)
      try {
        const { data: sessionData } = await getBrowserSupabase().auth.getSession()
        const accessToken = sessionData.session?.access_token
        if (!accessToken) throw new Error('Your session has expired. Please sign in again.')
        const response = await fetch(`/api/mt5/status?login=${encodeURIComponent(account.login)}`, {
          headers: {
            Authorization: `Bearer ${account.statusToken}`,
            'x-supabase-access-token': accessToken,
            'x-session-id': loadClientSessionId() ?? '',
          },
          cache: 'no-store',
        })
        const result = await response.json() as Mt5Status & { error?: string }
        if (!response.ok) {
          if (active) {
            setStatusRefreshError(response.status === 401
              ? 'Your session expired. Please sign in again.'
              : result.error ?? 'Server offline at the moment. Please try again shortly.')
          }
          if (response.status === 401) {
            stopped = true
            return
          }
        } else if (active) {
          setLiveStatus(result)
          setStatusRefreshError(null)
        }
      } catch (error) {
        if (active) {
          setStatusRefreshError(error instanceof Error
            ? error.message
            : 'Server offline at the moment. Please try again shortly.')
        }
      } finally {
        statusRequestInFlight.current = false
        if (active) setStatusRefreshing(false)
      }
    }

    refreshStatusRef.current = refreshStatus
    void refreshStatus()
    const refreshWhenVisible = () => {
      if (document.visibilityState === 'visible') void refreshStatus()
    }
    const interval = window.setInterval(refreshWhenVisible, 15_000)
    document.addEventListener('visibilitychange', refreshWhenVisible)
    return () => {
      active = false
      stopped = true
      window.clearInterval(interval)
      document.removeEventListener('visibilitychange', refreshWhenVisible)
      if (refreshStatusRef.current === refreshStatus) refreshStatusRef.current = null
    }
  }, [liveAccount])

  async function signOut(): Promise<boolean> {
    setAccountSheetOpen(false)
    const account = liveAccount
    if (account) {
      setDisconnecting(true)
      setDisconnectError(null)
      try {
        const { data: sessionData } = await getBrowserSupabase().auth.getSession()
        const accessToken = sessionData.session?.access_token
        const response = await fetch(`/api/mt5/accounts/${encodeURIComponent(account.login)}/disconnect`, {
          method: 'POST',
          headers: {
            Authorization: `Bearer ${account.statusToken}`,
            ...(accessToken ? { 'x-supabase-access-token': accessToken } : {}),
            'x-session-id': loadClientSessionId() ?? '',
          },
        })
        if (!response.ok) {
          const result = await response.json().catch(() => null) as { error?: string } | null
          setDisconnectError(
            response.status === 401
              ? 'Your session has expired. Sign in to your MT5 account again, then press Disconnect.'
              : result?.error ?? 'We could not disconnect your account. It is still connected and trading — please try again.',
          )
          return false
        }
      } catch {
        setDisconnectError('We could not reach the server. Your account is still connected and trading — please try again.')
        return false
      } finally {
        setDisconnecting(false)
      }
    }
    clearStoredAccount()
    setAccountConnected(false)
    setLiveAccount(null)
    setLiveStatus(null)
    setDisconnectError(null)
    setTab('home')
    return true
  }

  async function signOutOfApp() {
    const disconnected = await signOut()
    if (!disconnected) return
    clearClientSessionId()
    await getBrowserSupabase().auth.signOut()
    window.location.assign('/dashboard?login=1')
  }

  async function restartAccount() {
    const account = liveAccount
    if (!account) return
    if ((restartCooldownUntil ?? 0) > Date.now()) return
    setRestartBusy(true)
    setRestartMessage(null)
    // Lock immediately so double-taps and retries can't stack restarts.
    setRestartCooldownUntil(Date.now() + RESTART_COOLDOWN_MS)
    try {
      const { data: sessionData } = await getBrowserSupabase().auth.getSession()
      const accessToken = sessionData.session?.access_token
      if (!accessToken) throw new Error('Your session has expired. Please sign in again.')
      const response = await fetch(`/api/mt5/accounts/${encodeURIComponent(account.login)}/restart`, {
        method: 'POST',
        headers: {
          'x-supabase-access-token': accessToken,
          'x-session-id': loadClientSessionId() ?? '',
        },
      })
      const result = await response.json().catch(() => null) as { message?: string; error?: string } | null
      if (!response.ok) throw new Error(result?.error ?? 'We could not restart your account. Please try again shortly.')
      setRestartMessage('Restarting — this takes a few minutes. Keep the app open; the status updates itself.')
    } catch (error) {
      setRestartCooldownUntil(null)
      setRestartMessage(error instanceof Error ? error.message : 'We could not restart your account. Please try again shortly.')
    } finally {
      setRestartBusy(false)
    }
  }

  function openAccountDialog() {
    setAccountDialogOpen(true)
  }

  return (
    <div className="mx-auto flex min-h-dvh w-full max-w-5xl flex-col bg-background px-0 pb-24 pt-0 text-foreground sm:px-0">
      {tab === 'profile' && (
        <header className="mx-auto flex w-full max-w-xl items-center justify-between gap-5 px-4 py-5 sm:px-6 sm:py-6">
          <div className="min-w-0">
            <p className="text-[10px] font-extrabold uppercase tracking-[0.2em] text-muted-foreground">Your account</p>
            <h1 className="mt-2 text-xl font-extrabold tracking-normal">Profile</h1>
          </div>
        </header>
      )}

      {tab === 'home' ? (
        <HomeView
          preview={preview}
          accountConnected={accountConnected}
          liveAccount={liveAccount}
          liveStatus={liveStatus}
          mentorId={mentorId}
          greeting={greeting}
          firstName={firstName}
          disconnecting={disconnecting}
          disconnectError={disconnectError}
          statusLabel={statusLabel}
          statusColor={statusColor}
          statusRefreshing={statusRefreshing}
          statusRefreshError={statusRefreshError}
          onConnect={openAccountDialog}
          onSignOut={signOut}
          onAccountDetails={() => setAccountSheetOpen(true)}
          onRefreshStatus={() => { void refreshStatusRef.current?.() }}
          onRestart={() => void restartAccount()}
          restartBusy={restartBusy}
          restartCooldownUntil={restartCooldownUntil}
          restartMessage={restartMessage}
        />
      ) : (
        <ProfileView
          preview={preview}
          mentorId={mentorId}
          firstName={firstName}
          userEmail={userEmail}
          membershipExpiresAt={membershipExpiresAt}
          onUsernameChange={setUsername}
          onSignOut={signOutOfApp}
        />
      )}

      <nav
        aria-label="Main navigation"
        className="fixed inset-x-0 bottom-0 z-30 border-t border-white/10 bg-[#0b0b0d]/95 pb-[max(env(safe-area-inset-bottom),0.75rem)] backdrop-blur-md"
      >
        <div className="mx-auto flex w-full max-w-md items-center justify-center gap-2 px-3 py-2">
          <button
            type="button"
            onClick={() => setTab('home')}
            aria-current={tab === 'home' ? 'page' : undefined}
            className={`flex flex-1 items-center justify-center gap-2 rounded-2xl px-3 py-2.5 text-[10px] font-bold uppercase tracking-[0.12em] transition-all ${tab === 'home' ? 'bg-[#e52f49] text-white shadow-[0_12px_24px_rgba(229,47,73,0.28)]' : 'text-white/60 hover:bg-white/5 hover:text-white'}`}
          >
            <House className="size-[18px]" aria-hidden="true" />
            Home
          </button>
          <button
            type="button"
            onClick={() => setTab('profile')}
            aria-current={tab === 'profile' ? 'page' : undefined}
            className={`flex flex-1 items-center justify-center gap-2 rounded-2xl px-3 py-2.5 text-[10px] font-bold uppercase tracking-[0.12em] transition-all ${tab === 'profile' ? 'bg-[#e52f49] text-white shadow-[0_12px_24px_rgba(229,47,73,0.28)]' : 'text-white/60 hover:bg-white/5 hover:text-white'}`}
          >
            <UserRound className="size-[18px]" aria-hidden="true" />
            Profile
          </button>
        </div>
      </nav>

      <Mt5ConnectDialog open={accountDialogOpen} onOpenChange={setAccountDialogOpen} preview={preview} />

      <MaintenanceModal />

      <Dialog open={accountSheetOpen} onOpenChange={setAccountSheetOpen}>
        <DialogContent className="top-auto bottom-3 left-3 right-3 max-h-[82dvh] w-auto translate-x-0 translate-y-0 overflow-y-auto rounded-t-xl border-white/10 bg-[#111114] p-5 text-white sm:top-1/2 sm:bottom-auto sm:left-1/2 sm:right-auto sm:max-w-md sm:-translate-x-1/2 sm:-translate-y-1/2 sm:rounded-md sm:p-6">
          <DialogHeader>
            <DialogTitle className="text-xl font-extrabold text-white">Account details</DialogTitle>
            <DialogDescription className="text-white/55">
              {preview ? 'This is sample preview data, not a live Deriv connection.' : 'Live status comes from your hosted account.'}
            </DialogDescription>
          </DialogHeader>
          <div className="rounded-md border border-white/10 bg-[#1a1a1e] p-4 sm:p-5">
            <div className="flex items-center justify-between gap-3">
              <div>
                <p className="text-[9px] font-extrabold uppercase tracking-[0.16em] text-white/45">{preview ? 'Preview account' : 'MT5 account'}</p>
                <p className="mt-1 text-sm font-extrabold">Deriv MT5</p>
              </div>
              <span className="rounded-sm border border-primary/30 bg-primary/10 px-2 py-1 text-[9px] font-extrabold uppercase tracking-[0.1em] text-primary">{preview ? 'Sample' : statusLabel}</span>
            </div>
            <p className={`mt-5 text-3xl font-extrabold ${statusColor}`}>{statusLabel}</p>
            <dl className="mt-4 divide-y divide-white/10 border-y border-white/10 text-xs">
              <div className="flex justify-between gap-4 py-3"><dt className="text-white/50">Login</dt><dd className="font-mono font-semibold">{preview ? '345643' : liveAccount?.login ?? 'Not connected'}</dd></div>
              <div className="flex justify-between gap-4 py-3"><dt className="text-white/50">Server</dt><dd className="font-semibold">{preview ? 'Deriv-Demo' : liveAccount?.server ?? '—'}</dd></div>
              <div className="flex justify-between gap-4 py-3"><dt className="text-white/50">Connection</dt><dd className="max-w-[65%] text-right font-semibold text-primary">{preview ? 'Preview only' : statusLabel}</dd></div>
              <div className="flex justify-between gap-4 py-3"><dt className="text-white/50">Balance</dt><dd className="font-semibold">{preview ? '10,000.00 USD' : typeof liveStatus?.balance === 'number' ? `${liveStatus.balance.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${liveStatus.currency}` : 'Waiting for first verified balance'}</dd></div>
              {!preview && typeof liveStatus?.balance === 'number' && (
                <div className="flex justify-between gap-4 py-3">
                  <dt className="text-white/50">Balance update</dt>
                  <dd className="text-right font-semibold">
                    {balanceFreshness(liveStatus.balance_updated_at)}
                    {liveStatus.balance_source === 'mt5_probe' && ' · MT5 check'}
                  </dd>
                </div>
              )}
            </dl>
          </div>
          <button
            type="button"
            onClick={() => {
              setAccountSheetOpen(false)
              openAccountDialog()
            }}
            className="mt-4 inline-flex min-h-11 items-center justify-center gap-2 rounded-sm bg-[#e52f49] px-4 text-xs font-extrabold uppercase tracking-[0.1em] text-white transition-colors hover:bg-[#cc263e] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
          >
            Connect another account
            <ArrowRight className="size-4" aria-hidden="true" />
          </button>
          <button
            type="button"
            onClick={signOut}
            className="mt-3 inline-flex min-h-11 items-center justify-center gap-2 rounded-sm border border-white/15 px-4 text-xs font-extrabold uppercase tracking-[0.1em] text-white/65 transition-colors hover:border-primary/50 hover:text-primary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
          >
            <LogOut className="size-4" aria-hidden="true" />
            Sign out
          </button>
        </DialogContent>
      </Dialog>

    </div>
  )
}

function HomeView({
  preview,
  accountConnected,
  liveAccount,
  liveStatus,
  mentorId,
  greeting,
  firstName,
  disconnecting,
  disconnectError,
  statusLabel,
  statusColor,
  statusRefreshing,
  statusRefreshError,
  onConnect,
  onSignOut,
  onAccountDetails,
  onRefreshStatus,
  onRestart,
  restartBusy,
  restartCooldownUntil,
  restartMessage,
}: {
  preview: boolean
  accountConnected: boolean
  liveAccount: LiveMt5Account | null
  liveStatus: Mt5Status | null
  mentorId: string
  greeting: string
  firstName: string
  disconnecting: boolean
  disconnectError: string | null
  statusLabel: string
  statusColor: string
  statusRefreshing: boolean
  statusRefreshError: string | null
  onConnect: () => void
  onSignOut: () => void
  onAccountDetails: () => void
  onRefreshStatus: () => void
  onRestart: () => void
  restartBusy: boolean
  restartCooldownUntil: number | null
  restartMessage: string | null
}) {
  return (
    <div className="mx-auto flex w-full max-w-5xl flex-1 flex-col bg-[#0b0b0d]">
      <section className="relative isolate flex min-h-[min(72svh,620px)] flex-col overflow-hidden rounded-b-[28px] bg-[#09090b] px-4 pb-6 pt-0 text-white sm:min-h-[520px] sm:px-8 sm:pb-7 sm:rounded-b-[34px]">
        <div className="absolute inset-0 -z-20 bg-[linear-gradient(135deg,#09090b_0%,#09090b_40%,#0d0d10_100%)]" aria-hidden="true" />
        <div
          className="absolute inset-y-0 right-0 -z-10 w-[60%] bg-[linear-gradient(135deg,#ef3549_0%,#c61e39_100%)] sm:w-[62%]"
          style={{ clipPath: 'polygon(22% 0, 100% 0, 100% 100%, 0 100%)' }}
          aria-hidden="true"
        />
        <div className="relative z-10 h-[calc(env(safe-area-inset-top)+2.75rem)] shrink-0" aria-hidden="true" />
        <div className="absolute left-1/2 top-[calc(env(safe-area-inset-top)+2.5rem)] aspect-square w-[min(74vw,38svh,25rem)] -translate-x-1/2 sm:top-[2%] sm:w-[min(38vw,27rem)]" role="img" aria-label="Animated SkuD trading assistant">
          <DotLottieReact
            src="/Anima%20Bot.lottie"
            autoplay
            loop
            className="absolute inset-0 size-full"
          />
        </div>
        <div className="relative z-10 mt-auto max-w-[82%] pb-1 sm:max-w-[65%]">
          <p className="text-[9px] font-extrabold uppercase tracking-[0.2em] text-[#ffc4cd]">MT5 account</p>
          <h1 className="mt-2 text-balance text-3xl font-extrabold uppercase leading-[0.96] sm:text-5xl">
            {firstName ? `${greeting},` : `${greeting}.`}
            {firstName ? (<><br />{firstName}.</>) : null}
          </h1>
        </div>
      </section>

      <section aria-label="MT5 account" className="relative z-10 -mt-5 flex flex-1 flex-col gap-4 rounded-t-[28px] bg-[#0b0b0d] px-4 pb-5 pt-5 text-white sm:rounded-t-[34px] sm:px-8 sm:gap-5">
        <div className="flex items-center justify-between gap-3">
          <div>
            <p className="text-[9px] font-extrabold uppercase tracking-[0.18em] text-white/45">{preview ? 'Preview account' : accountConnected ? 'Account linked' : 'Account access'}</p>
            <p className="mt-1 text-sm font-bold text-white">{accountConnected ? 'Your Deriv MT5' : 'Sign in to Deriv MT5'}</p>
          </div>
        </div>
        <div className="rounded-md border border-white/10 bg-[#17171b] p-4 sm:p-5">
          {accountConnected && (
            <div className="mb-4 flex items-end justify-between gap-3 border-b border-white/10 pb-4">
              <div>
                <p className="text-[8px] font-extrabold uppercase tracking-[0.15em] text-white/40">Status</p>
                <p className={`mt-1 text-2xl font-extrabold ${statusColor}`}>{statusLabel}</p>
                {!preview && typeof liveStatus?.balance === 'number' && (
                  <p className="mt-1 text-sm font-bold text-white/70">
                    {liveStatus.balance.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} {liveStatus.currency}
                  </p>
                )}
                {!preview && typeof liveStatus?.balance === 'number' && (
                  <p className="mt-1 text-[9px] text-white/40">
                    Last known · {balanceFreshness(liveStatus.balance_updated_at)}
                    {liveStatus.balance_source === 'mt5_probe' && ' · MT5 read-only check'}
                  </p>
                )}
              </div>
              <div className="flex items-center gap-3">
                {liveAccount && !preview && (
                  <button
                    type="button"
                    onClick={onRefreshStatus}
                    disabled={statusRefreshing}
                    aria-label="Refresh MT5 status"
                    title="Refresh account status"
                    className="inline-flex size-9 items-center justify-center rounded-full border border-white/15 text-white/70 transition-colors hover:border-white/35 hover:text-white focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:cursor-wait disabled:opacity-50"
                  >
                    <RefreshCw className={`size-4 ${statusRefreshing ? 'animate-spin' : ''}`} aria-hidden="true" />
                  </button>
                )}
                {preview && <span className="pb-1 text-[8px] font-bold uppercase tracking-[0.1em] text-white/35">Sample</span>}
              </div>
            </div>
          )}
          <div className="flex min-h-[58px] items-center justify-between gap-3">
            <button type="button" onClick={accountConnected ? onAccountDetails : onConnect} className="flex min-w-0 flex-1 items-center gap-3 text-left focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">
              <DerivMark className="size-8 shrink-0 rounded-none bg-transparent text-2xl text-primary" />
              <span className="min-w-0"><span className="block text-[8px] font-extrabold uppercase tracking-[0.14em] text-white/45">Login ID</span><span className="mt-1 block truncate font-mono text-sm font-extrabold tabular-nums text-white">{preview ? '345643' : liveAccount?.login ?? 'Not connected'}</span></span>
            </button>
            {accountConnected ? <button type="button" onClick={onSignOut} disabled={disconnecting} className="inline-flex min-h-9 shrink-0 items-center gap-1.5 rounded-sm border border-white/15 px-3 text-[9px] font-extrabold uppercase tracking-[0.08em] text-white/75 transition-colors hover:border-primary/50 hover:text-white focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:opacity-60"><LogOut className="size-3.5" aria-hidden="true" />{disconnecting ? 'Disconnecting…' : 'Disconnect'}</button> : <button type="button" onClick={onConnect} className="inline-flex min-h-9 shrink-0 items-center gap-1.5 rounded-sm bg-primary px-3 text-[9px] font-extrabold uppercase tracking-[0.08em] text-white transition-colors hover:bg-primary/85 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">Sign in <ArrowRight className="size-3.5" aria-hidden="true" /></button>}
          </div>
        </div>
        {accountConnected && preview && <p className="mt-3 px-1 text-[9px] leading-relaxed text-white/40">Preview account details only. Not connected to a broker.</p>}
        {accountConnected && !preview && statusRefreshError && (
          <p role={statusRefreshError ? 'status' : undefined} className={`mt-2 px-1 text-[9px] leading-relaxed ${statusLabel === 'Check MT5 server' ? 'text-[#e52f49]' : 'text-amber-400/90'}`}>
            {statusRefreshError}
          </p>
        )}
        {accountConnected && !preview && statusLabel === 'Paused' && liveAccount && (
          <FundsRecheck account={liveAccount} />
        )}
        {accountConnected && !preview && liveStatus?.state === 'disconnected' && liveAccount && (
          <div className="mt-3 flex flex-wrap items-center gap-2 px-1">
            <button
              type="button"
              onClick={onRestart}
              disabled={restartBusy || (restartCooldownUntil ?? 0) > Date.now()}
              className="inline-flex min-h-9 items-center gap-1.5 rounded-sm border border-amber-400/40 px-3 text-[9px] font-extrabold uppercase tracking-[0.08em] text-amber-300 transition-colors hover:border-amber-400/70 hover:text-amber-200 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:cursor-wait disabled:opacity-50"
            >
              <Zap className="size-3.5" aria-hidden="true" />
              {restartBusy
                ? 'Restarting…'
                : (restartCooldownUntil ?? 0) > Date.now()
                  ? `Restarted · wait ${Math.ceil(((restartCooldownUntil ?? 0) - Date.now()) / 60000)}m`
                  : 'Restart MT5'}
            </button>
            {restartMessage && (
              <p role="status" className="min-w-0 flex-1 basis-full text-[9px] leading-relaxed text-amber-400/90">{restartMessage}</p>
            )}
          </div>
        )}
        {accountConnected && disconnectError && (
          <p className="mt-2 px-1 text-[9px] leading-relaxed text-[#e52f49]">{disconnectError}</p>
        )}
      </section>
    </div>
  )
}

function ProfileView({
  preview,
  mentorId,
  firstName,
  userEmail,
  membershipExpiresAt,
  onUsernameChange,
  onSignOut,
}: {
  preview: boolean
  mentorId: string
  firstName: string
  userEmail: string | null
  membershipExpiresAt?: string
  onUsernameChange: (username: string) => void
  onSignOut: () => void
}) {
  const [usernameDraft, setUsernameDraft] = useState(firstName)
  const [editingUsername, setEditingUsername] = useState(false)
  const [savingUsername, setSavingUsername] = useState(false)
  const [usernameError, setUsernameError] = useState<string | null>(null)
  const [usernameSaved, setUsernameSaved] = useState(false)
  const displayName = preview ? 'Skud Student' : firstName || 'SkuD Turbo member'
  const displayEmail = preview ? 'student@example.com' : userEmail ?? 'Not available'
  const initials = (preview ? 'SS' : firstName || 'ST').slice(0, 2).toUpperCase()
  const validExpiry = membershipExpiresAt ? new Date(membershipExpiresAt) : null
  const expiryLabel = validExpiry && Number.isFinite(validExpiry.getTime())
    ? validExpiry.toLocaleDateString()
    : null
  const helpMessage = `Hello, I need help with my SkuD Turbo account.\nName: ${displayName}\nEmail: ${displayEmail}`

  async function saveUsername() {
    const nextUsername = usernameDraft.trim()
    if (!/^[A-Za-z0-9._-]{3,32}$/.test(nextUsername)) {
      setUsernameError('Use 3–32 letters, numbers, periods, underscores, or hyphens.')
      return
    }

    setSavingUsername(true)
    setUsernameError(null)
    setUsernameSaved(false)
    try {
      const { error } = await getBrowserSupabase().auth.updateUser({
        data: { username: nextUsername },
      })
      if (error) {
        setUsernameError(error.message)
        return
      }
      onUsernameChange(nextUsername)
      setEditingUsername(false)
      setUsernameSaved(true)
    } catch (error) {
      setUsernameError(error instanceof Error ? error.message : 'Could not save your username.')
    } finally {
      setSavingUsername(false)
    }
  }

  return (
    <div className="mx-auto flex w-full max-w-xl flex-1 flex-col gap-6 px-4 pt-5 sm:px-6">
      <section className="flex items-center gap-4 border-b border-border pb-6">
        <div className="flex size-16 items-center justify-center rounded-full bg-[#d8ede6] text-xl font-extrabold text-[#176b58]">
          {initials}
        </div>
        <div className="min-w-0">
          <h2 className="text-xl font-extrabold">{displayName}</h2>
          <p className="mt-1 break-all text-sm text-muted-foreground">{displayEmail}</p>
          {preview && <p className="mt-1 text-[9px] font-bold uppercase tracking-[0.13em] text-primary">Preview profile</p>}
        </div>
      </section>

      <section aria-labelledby="membership-status" className="flex flex-col gap-4">
        <h2 id="membership-status" className="text-[10px] font-extrabold uppercase tracking-[0.18em] text-muted-foreground">Membership access</h2>
        <div className="flex items-start justify-between gap-4 border-y border-border py-4">
          <div>
            <p className="text-sm font-extrabold">{preview ? 'Preview membership' : 'Access approved'}</p>
            <p className="mt-1 max-w-sm text-xs leading-relaxed text-muted-foreground">
              {preview
                ? 'This is a sample profile; membership is not connected.'
                : expiryLabel
                  ? `Your membership is active until ${expiryLabel}.`
                  : 'Your membership is active.'}
            </p>
          </div>
          <span className={`shrink-0 rounded-sm border px-2 py-1 text-[9px] font-extrabold uppercase tracking-[0.1em] ${preview ? 'border-white/20 text-white/50' : 'border-[#4bb543]/40 text-[#4bb543]'}`}>
            {preview ? 'Preview' : 'Approved'}
          </span>
        </div>
      </section>

      {!preview && <RiskSettings />}

      {!preview && <PushAlerts />}

      <section aria-labelledby="profile-details" className="flex flex-col gap-3">
        <h2 id="profile-details" className="text-[10px] font-extrabold uppercase tracking-[0.18em] text-muted-foreground">Personal details</h2>
        <dl className="divide-y divide-border border-y border-border text-sm">
          <div className="flex flex-wrap justify-between gap-x-4 gap-y-2 py-3">
            <dt className="text-muted-foreground">Username</dt>
            <dd className="min-w-0 flex-1 text-right font-semibold">
              {editingUsername ? (
                <form
                  onSubmit={(event) => {
                    event.preventDefault()
                    void saveUsername()
                  }}
                  className="flex flex-col items-end gap-2"
                >
                  <label htmlFor="profile-username" className="sr-only">Username</label>
                  <input
                    id="profile-username"
                    name="username"
                    type="text"
                    autoComplete="nickname"
                    minLength={3}
                    maxLength={32}
                    pattern="[A-Za-z0-9._-]{3,32}"
                    required
                    value={usernameDraft}
                    onChange={(event) => {
                      setUsernameDraft(event.target.value)
                      setUsernameError(null)
                    }}
                    disabled={savingUsername}
                    className="h-10 w-full rounded-sm border border-input bg-background px-3 text-left text-sm font-medium outline-none focus-visible:border-primary focus-visible:ring-3 focus-visible:ring-ring/50"
                  />
                  <p className="text-left text-xs font-normal text-muted-foreground">
                    This display username does not change your sign-in email.
                  </p>
                  <div className="flex gap-2">
                    <button
                      type="submit"
                      disabled={savingUsername}
                      className="min-h-9 rounded-sm bg-primary px-3 text-xs font-extrabold text-primary-foreground disabled:cursor-wait disabled:opacity-60"
                    >
                      {savingUsername ? 'Saving…' : 'Save'}
                    </button>
                    <button
                      type="button"
                      disabled={savingUsername}
                      onClick={() => {
                        setUsernameDraft(firstName)
                        setEditingUsername(false)
                        setUsernameError(null)
                      }}
                      className="min-h-9 rounded-sm border border-border px-3 text-xs font-extrabold text-muted-foreground disabled:opacity-60"
                    >
                      Cancel
                    </button>
                  </div>
                  {usernameError && <p role="alert" className="text-left text-xs font-normal text-destructive">{usernameError}</p>}
                </form>
              ) : (
                <div className="flex items-center justify-end gap-3">
                  <span className="break-all">{displayName}</span>
                  {!preview && (
                    <button
                      type="button"
                      onClick={() => {
                        setUsernameDraft(firstName)
                        setUsernameError(null)
                        setUsernameSaved(false)
                        setEditingUsername(true)
                      }}
                      className="shrink-0 text-xs font-extrabold text-primary hover:underline"
                    >
                      Edit
                    </button>
                  )}
                </div>
              )}
              {usernameSaved && !editingUsername && (
                <p role="status" className="mt-1 text-xs font-normal text-[#4bb543]">Username saved.</p>
              )}
            </dd>
          </div>
          <div className="flex flex-wrap justify-between gap-x-4 gap-y-1 py-3"><dt className="text-muted-foreground">Email</dt><dd className="min-w-0 max-w-full break-all text-right font-semibold">{displayEmail}</dd></div>
          <div className="flex flex-wrap justify-between gap-x-4 gap-y-1 py-3"><dt className="text-muted-foreground">Following</dt><dd className="break-all text-right font-semibold">SkudTurbo</dd></div>
        </dl>
      </section>

      <a
        href={`https://wa.me/26774719272?text=${encodeURIComponent(helpMessage)}`}
        target="_blank"
        rel="noopener noreferrer"
        className="inline-flex min-h-11 items-center justify-center gap-2 self-start rounded-sm bg-[#25D366] px-4 text-xs font-extrabold uppercase tracking-[0.1em] text-[#062b17] transition-colors hover:bg-[#20bd5a] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
      >
        <LifeBuoy className="size-4" aria-hidden="true" />
        Request help from IT
      </a>

      <button
        type="button"
        onClick={onSignOut}
        className="mt-auto inline-flex min-h-11 items-center justify-center gap-2 self-start rounded-sm border border-border px-4 text-xs font-extrabold uppercase tracking-[0.1em] text-muted-foreground transition-colors hover:border-destructive/40 hover:text-destructive focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
      >
        <LogOut className="size-4" aria-hidden="true" />
        Sign out
      </button>
      {preview && <p className="text-[10px] text-muted-foreground">Profile details are sample UI. Account registration and approval are not connected yet.</p>}
    </div>
  )
}
