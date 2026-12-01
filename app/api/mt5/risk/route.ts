import { createHmac, timingSafeEqual } from 'node:crypto'
import { requireApprovedUser } from '@/lib/access-control'

function jsonError(error: string, status: number) {
  return Response.json({ error }, { status, headers: { 'Cache-Control': 'no-store' } })
}

function tokenMatches(login: string, token: string, bridgeKey: string) {
  const [expiresText, signature, extra] = token.split('.')
  const expires = Number(expiresText)
  if (extra !== undefined || !Number.isInteger(expires) || expires < Date.now() / 1000 || !signature) {
    return false
  }
  const expected = createHmac('sha256', bridgeKey)
    .update(`${login}:${expires}`)
    .digest('base64url')
  const actualBytes = Buffer.from(signature)
  const expectedBytes = Buffer.from(expected)
  return actualBytes.length === expectedBytes.length && timingSafeEqual(actualBytes, expectedBytes)
}

function bridgeConfig() {
  const bridgeUrl = process.env.SKUD_BRIDGE_URL
  const bridgeKey = process.env.SKUD_BRIDGE_KEY
  if (!bridgeUrl || !bridgeKey) return null
  return { base: bridgeUrl.replace(/\/$/, ''), key: bridgeKey }
}

function authorizedLogin(request: Request, login: string): Response | null {
  const config = bridgeConfig()
  if (!config) return jsonError('MT5 connection is temporarily unavailable. Please try again in a moment.', 503)
  const authorization = request.headers.get('authorization') ?? ''
  const token = authorization.startsWith('Bearer ') ? authorization.slice(7) : ''
  if (!/^\d{4,20}$/.test(login) || !tokenMatches(login, token, config.key)) {
    return jsonError('Your account session is invalid. Please reconnect your MT5 account.', 401)
  }
  return null
}

export async function GET(request: Request) {
  const access = await requireApprovedUser(request)
  if ('error' in access) return access.error
  const config = bridgeConfig()
  if (!config) return jsonError('MT5 connection is temporarily unavailable. Please try again in a moment.', 503)

  const login = new URL(request.url).searchParams.get('login')?.trim() ?? ''
  const denied = authorizedLogin(request, login)
  if (denied) return denied

  try {
    const response = await fetch(`${config.base}/v1/accounts`, {
      headers: { Authorization: `Bearer ${config.key}` },
      cache: 'no-store',
      signal: AbortSignal.timeout(8_000),
    })
    const body = await response.json().catch(() => null) as { accounts?: unknown } | null
    if (!response.ok || !Array.isArray(body?.accounts)) {
      return jsonError('Could not load your risk settings right now.', 502)
    }
    const account = body.accounts.find((row): row is Record<string, unknown> =>
      Boolean(row) && typeof row === 'object' && String((row as Record<string, unknown>).login ?? '') === login,
    )
    if (!account) return jsonError('Your MT5 account is not registered on the server yet.', 404)
    const multiplier = Number(account.volume_multiplier)
    const maxPositions = Number(account.max_positions)
    return Response.json(
      {
        volumeMultiplier: Number.isFinite(multiplier) && multiplier > 0 ? multiplier : 1,
        maxPositions: Number.isInteger(maxPositions) && maxPositions > 0 ? maxPositions : 0,
      },
      { headers: { 'Cache-Control': 'no-store' } },
    )
  } catch {
    return jsonError('Could not load your risk settings right now.', 502)
  }
}

export async function POST(request: Request) {
  const origin = request.headers.get('origin')
  if (origin && origin !== new URL(request.url).origin) return jsonError('Invalid request origin.', 403)
  const access = await requireApprovedUser(request)
  if ('error' in access) return access.error
  const config = bridgeConfig()
  if (!config) return jsonError('MT5 connection is temporarily unavailable. Please try again in a moment.', 503)

  let payload: { login?: unknown; volumeMultiplier?: unknown; maxPositions?: unknown }
  try {
    payload = await request.json() as typeof payload
  } catch {
    return jsonError('Invalid risk settings.', 400)
  }
  const login = String(payload.login ?? '').trim()
  const denied = authorizedLogin(request, login)
  if (denied) return denied

  const volumeMultiplier = Number(payload.volumeMultiplier)
  const maxPositions = Number(payload.maxPositions)
  if (!Number.isFinite(volumeMultiplier) || volumeMultiplier < 0.25 || volumeMultiplier > 2) {
    return jsonError('Trade size must be between 25% and 200% of the standard size.', 400)
  }
  if (!Number.isInteger(maxPositions) || maxPositions < 0 || maxPositions > 10) {
    return jsonError('Max open trades must be between 0 (unlimited) and 10.', 400)
  }

  try {
    const response = await fetch(`${config.base}/v1/accounts/${encodeURIComponent(login)}/risk`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${config.key}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ volume_multiplier: volumeMultiplier, max_positions: maxPositions }),
      cache: 'no-store',
      signal: AbortSignal.timeout(8_000),
    })
    const body = await response.json().catch(() => null) as { error?: string } | null
    if (!response.ok) {
      console.error('[mt5 risk] bridge rejected update for login', login, response.status, JSON.stringify(body))
      return jsonError('Could not save your risk settings right now. Please try again in a moment.', 502)
    }
    return Response.json(
      { volumeMultiplier, maxPositions },
      { headers: { 'Cache-Control': 'no-store' } },
    )
  } catch {
    return jsonError('Could not save your risk settings right now. Please try again in a moment.', 502)
  }
}
