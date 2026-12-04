import { requireAdmin } from '@/lib/admin-guard'

function jsonError(error: string, status: number) {
  return Response.json({ error }, { status, headers: { 'Cache-Control': 'no-store' } })
}

// Read-only window into the bridge log files for the admin Logs tab.
export async function GET(request: Request) {
  const access = await requireAdmin(request)
  if ('error' in access) return access.error

  const bridgeUrl = process.env.SKUD_BRIDGE_URL
  const bridgeKey = process.env.SKUD_BRIDGE_KEY
  if (!bridgeUrl || !bridgeKey) {
    return jsonError('MT5 bridge configuration is incomplete.', 503)
  }

  const url = new URL(request.url)
  const file = url.searchParams.get('file')?.trim() ?? ''
  const contains = url.searchParams.get('contains')?.trim() ?? ''
  const lines = url.searchParams.get('lines')?.trim() ?? ''
  if (file && file !== 'current' && !/^\d{4}-\d{2}-\d{2}$/.test(file)) {
    return jsonError("File must be 'current' or a YYYY-MM-DD date.", 400)
  }
  if (contains.length > 200) {
    return jsonError('Search text is too long.', 400)
  }
  if (lines && !/^\d{1,4}$/.test(lines)) {
    return jsonError('Lines must be a number.', 400)
  }

  const params = new URLSearchParams()
  if (file) params.set('file', file)
  if (contains) params.set('contains', contains)
  if (lines) params.set('lines', lines)

  let response: Response
  try {
    response = await fetch(
      `${bridgeUrl.replace(/\/$/, '')}/v1/logs?${params.toString()}`,
      {
        headers: { Authorization: `Bearer ${bridgeKey}` },
        cache: 'no-store',
        signal: AbortSignal.timeout(15_000),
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
