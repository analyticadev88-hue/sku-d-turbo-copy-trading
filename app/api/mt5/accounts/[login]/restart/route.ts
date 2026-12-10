import { requireApprovedUser } from '@/lib/access-control'
import { prisma } from '@/lib/prisma'

function jsonError(error: string, status: number) {
  return Response.json({ error }, { status, headers: { 'Cache-Control': 'no-store' } })
}

// A restart leaves the terminal loading for minutes. Reject repeat restarts
// of the same login within this window (soft limit: per server instance).
const RESTART_COOLDOWN_MS = 5 * 60 * 1000
const lastRestartAt = new Map<string, number>()

// Self-service restart for a stuck "reconnecting" account. The signed-in
// student may only restart an MT5 login linked to their own user, and no
// status token is required: an expired token is one of the cases this route
// exists to recover from.
export async function POST(
  request: Request,
  { params }: { params: Promise<{ login: string }> },
) {
  const origin = request.headers.get('origin')
  if (origin && origin !== new URL(request.url).origin) {
    return jsonError('Invalid request origin.', 403)
  }
  const access = await requireApprovedUser(request)
  if ('error' in access) return access.error

  const bridgeUrl = process.env.SKUD_BRIDGE_URL
  const bridgeKey = process.env.SKUD_BRIDGE_KEY
  if (!bridgeUrl || !bridgeKey) {
    console.error('[mt5 restart] bridge configuration is incomplete')
    return jsonError('MT5 connection is temporarily unavailable. Please try again in a moment.', 503)
  }

  const { login } = await params
  if (!/^\d{4,20}$/.test(login)) {
    return jsonError('Enter a valid MT5 login.', 400)
  }
  const linked = await prisma.mt5Account.findFirst({
    where: { login, userId: access.user.id },
  })
  if (!linked) {
    return jsonError('Status token is invalid or expired.', 401)
  }

  const previousRestartAt = lastRestartAt.get(login) ?? 0
  const nowMs = Date.now()
  if (nowMs - previousRestartAt < RESTART_COOLDOWN_MS) {
    const retryAfterSec = Math.ceil((RESTART_COOLDOWN_MS - (nowMs - previousRestartAt)) / 1000)
    return Response.json(
      { error: `This account was restarted recently. Try again in ${Math.ceil(retryAfterSec / 60)} minutes.`, retryAfterSec },
      { status: 429, headers: { 'Cache-Control': 'no-store', 'Retry-After': String(retryAfterSec) } },
    )
  }
  // Stamp before the bridge call so simultaneous retries are rejected while
  // the restart is still in flight.
  lastRestartAt.set(login, nowMs)
  if (lastRestartAt.size > 10_000) {
    for (const [key, at] of lastRestartAt) {
      if (nowMs - at > RESTART_COOLDOWN_MS) lastRestartAt.delete(key)
    }
  }

  let bridgeResponse: Response
  try {
    bridgeResponse = await fetch(
      `${bridgeUrl.replace(/\/$/, '')}/v1/accounts/${encodeURIComponent(login)}/restart`,
      {
        method: 'POST',
        headers: { Authorization: `Bearer ${bridgeKey}` },
        cache: 'no-store',
        signal: AbortSignal.timeout(60_000),
      },
    )
  } catch {
    console.error('[mt5 restart] could not reach the bridge for login', login)
    return jsonError('We could not restart your MT5 account right now. Please try again in a moment.', 502)
  }

  const body = await bridgeResponse.json().catch(() => null)
  if (!bridgeResponse.ok) {
    console.error('[mt5 restart] bridge error for login', login, bridgeResponse.status, JSON.stringify(body))
    return Response.json(
      body ?? { error: 'We could not restart your MT5 account right now. Please try again in a moment.' },
      { status: bridgeResponse.status, headers: { 'Cache-Control': 'no-store' } },
    )
  }
  return Response.json(body ?? { login, restarted: true }, {
    status: bridgeResponse.status,
    headers: { 'Cache-Control': 'no-store' },
  })
}
