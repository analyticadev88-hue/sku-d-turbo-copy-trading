import { createHmac, timingSafeEqual } from 'node:crypto'
import { requireApprovedUser } from '@/lib/access-control'
import { prisma } from '@/lib/prisma'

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

type PushKeys = { endpoint?: unknown; keys?: { p256dh?: unknown; auth?: unknown } }

function validKeys(subscription: PushKeys) {
  const endpoint = String(subscription.endpoint ?? '')
  const p256dh = String(subscription.keys?.p256dh ?? '')
  const auth = String(subscription.keys?.auth ?? '')
  if (!endpoint.startsWith('https://') || endpoint.length > 1024 || !p256dh || !auth) return null
  return { endpoint, p256dh, auth }
}

export async function POST(request: Request) {
  const origin = request.headers.get('origin')
  if (origin && origin !== new URL(request.url).origin) {
    return Response.json({ error: 'Invalid request origin.' }, { status: 403 })
  }
  const access = await requireApprovedUser(request)
  if ('error' in access) return access.error

  const bridgeKey = process.env.SKUD_BRIDGE_KEY
  if (!bridgeKey) {
    return Response.json({ error: 'Trade alerts are temporarily unavailable.' }, { status: 503 })
  }

  let payload: { login?: unknown; subscription?: PushKeys }
  try {
    payload = await request.json()
  } catch {
    return Response.json({ error: 'Invalid subscription.' }, { status: 400 })
  }
  const login = String(payload.login ?? '').trim()
  const authorization = request.headers.get('authorization') ?? ''
  const token = authorization.startsWith('Bearer ') ? authorization.slice(7) : ''
  if (!/^\d{4,20}$/.test(login) || !tokenMatches(login, token, bridgeKey)) {
    return Response.json({ error: 'Status token is invalid or expired.' }, { status: 401 })
  }
  const keys = validKeys(payload.subscription ?? {})
  if (!keys) {
    return Response.json({ error: 'Invalid subscription.' }, { status: 400 })
  }

  await prisma.pushSubscription.upsert({
    where: { endpoint: keys.endpoint },
    create: { userId: access.user.id, login, ...keys },
    update: { userId: access.user.id, login, p256dh: keys.p256dh, auth: keys.auth },
  })
  return Response.json({ status: 'subscribed' }, { headers: { 'Cache-Control': 'no-store' } })
}

export async function DELETE(request: Request) {
  const origin = request.headers.get('origin')
  if (origin && origin !== new URL(request.url).origin) {
    return Response.json({ error: 'Invalid request origin.' }, { status: 403 })
  }
  const access = await requireApprovedUser(request)
  if ('error' in access) return access.error

  let payload: { endpoint?: unknown }
  try {
    payload = await request.json()
  } catch {
    return Response.json({ error: 'Invalid request.' }, { status: 400 })
  }
  const endpoint = String(payload.endpoint ?? '')
  if (endpoint) {
    await prisma.pushSubscription.deleteMany({
      where: { endpoint, userId: access.user.id },
    })
  }
  return Response.json({ status: 'unsubscribed' }, { headers: { 'Cache-Control': 'no-store' } })
}
