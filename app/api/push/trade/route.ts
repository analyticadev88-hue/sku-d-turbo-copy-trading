import { timingSafeEqual } from 'node:crypto'
import { sendTradePush } from '@/lib/push'

function secretMatches(provided: string, expected: string) {
  const providedBytes = Buffer.from(provided)
  const expectedBytes = Buffer.from(expected)
  return providedBytes.length === expectedBytes.length && timingSafeEqual(providedBytes, expectedBytes)
}

export async function POST(request: Request) {
  const secret = process.env.SKUD_PUSH_SECRET ?? ''
  const authorization = request.headers.get('authorization') ?? ''
  const token = authorization.startsWith('Bearer ') ? authorization.slice(7) : ''
  if (!secret || !secretMatches(token, secret)) {
    return Response.json({ error: 'Unauthorized' }, { status: 401 })
  }

  let payload: { login?: unknown; symbol?: unknown; side?: unknown; volume?: unknown }
  try {
    payload = await request.json()
  } catch {
    return Response.json({ error: 'Invalid payload.' }, { status: 400 })
  }
  const login = String(payload.login ?? '').trim()
  const symbol = String(payload.symbol ?? '').slice(0, 64)
  const side = payload.side === 'buy' ? 'Buy' : payload.side === 'sell' ? 'Sell' : ''
  const volume = Number(payload.volume)
  if (!/^\d{4,20}$/.test(login) || !symbol || !side || !Number.isFinite(volume) || volume <= 0) {
    return Response.json({ error: 'Invalid payload.' }, { status: 400 })
  }

  try {
    const sent = await sendTradePush(login, {
      title: 'Your robot opened a trade',
      body: `${side} ${symbol} · ${volume} lots`,
    })
    return Response.json({ sent }, { headers: { 'Cache-Control': 'no-store' } })
  } catch (error) {
    console.error('[push trade] could not send for login', login, error)
    return Response.json({ error: 'Push is not configured.' }, { status: 503 })
  }
}
