import { requireAdmin } from '@/lib/admin-guard'

function jsonError(error: string, status: number) {
  return Response.json({ error }, { status, headers: { 'Cache-Control': 'no-store' } })
}

// Read-only trade log for the admin Trades tab: recent mentor trades with
// per-account outcomes, or one account's copy history (?login=).
export async function GET(request: Request) {
  const access = await requireAdmin(request)
  if ('error' in access) return access.error

  const bridgeUrl = process.env.SKUD_BRIDGE_URL
  const bridgeKey = process.env.SKUD_BRIDGE_KEY
  if (!bridgeUrl || !bridgeKey) {
    return jsonError('MT5 bridge configuration is incomplete.', 503)
  }

  const url = new URL(request.url)
  const login = url.searchParams.get('login')?.trim() ?? ''
  const limit = url.searchParams.get('limit')?.trim() ?? ''
  if (login && !/^\d{4,20}$/.test(login)) {
    return jsonError('Enter a valid MT5 login (digits only).', 400)
  }
  if (limit && !/^\d{1,3}$/.test(limit)) {
    return jsonError('Limit must be a number.', 400)
  }

  const params = new URLSearchParams()
  if (login) params.set('login', login)
  if (limit) params.set('limit', limit)

  let response: Response
  try {
    response = await fetch(
      `${bridgeUrl.replace(/\/$/, '')}/v1/trade-log?${params.toString()}`,
      {
        headers: { Authorization: `Bearer ${bridgeKey}` },
        cache: 'no-store',
        signal: AbortSignal.timeout(10_000),
      },
    )
  } catch {
    return jsonError('Could not reach the MT5 bridge.', 502)
  }

  const body = await response.json().catch(() => null)
  return Response.json(body ?? { error: 'Invalid response from the MT5 bridge.' }, {
    status: response.status,
    headers: { 'Cache-Control': 'no-store' },
  })
}
