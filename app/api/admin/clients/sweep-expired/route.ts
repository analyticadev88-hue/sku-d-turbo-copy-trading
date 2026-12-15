import { requireAdmin } from '@/lib/admin-guard'
import { prisma } from '@/lib/prisma'

function jsonError(error: string, status: number) {
  return Response.json({ error }, { status, headers: { 'Cache-Control': 'no-store' } })
}

async function getActiveStudentLogins(base: string, bridgeKey: string) {
  const response = await fetch(`${base}/v1/accounts`, {
    headers: { Authorization: `Bearer ${bridgeKey}` },
    cache: 'no-store',
    signal: AbortSignal.timeout(10_000),
  })
  const body = await response.json().catch(() => null) as { accounts?: unknown } | null
  if (!response.ok || !Array.isArray(body?.accounts)) {
    throw new Error('The MT5 bridge could not load connected accounts.')
  }
  return new Set(
    body.accounts
      .filter((account): account is Record<string, unknown> =>
        Boolean(account) && typeof account === 'object' &&
        Boolean((account as Record<string, unknown>).is_active) &&
        String((account as Record<string, unknown>).role ?? 'student') === 'student',
      )
      .map((account) => String(account.login ?? '')),
  )
}

// Manual sweep behind the admin "Check expiries" button: deactivate every
// bridge account whose owner no longer has an active subscription, so expired
// clients stop copying and their terminal slots are freed for new clients.
export async function POST(request: Request) {
  const origin = request.headers.get('origin')
  if (origin && origin !== new URL(request.url).origin) return jsonError('Invalid request origin.', 403)
  const access = await requireAdmin(request)
  if ('error' in access) return access.error

  const bridgeUrl = process.env.SKUD_BRIDGE_URL
  const bridgeKey = process.env.SKUD_BRIDGE_KEY
  if (!bridgeUrl || !bridgeKey) {
    return jsonError('MT5 bridge configuration is incomplete.', 503)
  }
  const base = bridgeUrl.replace(/\/$/, '')

  let activeLogins: Set<string>
  try {
    activeLogins = await getActiveStudentLogins(base, bridgeKey)
  } catch (error) {
    return jsonError(error instanceof Error ? error.message : 'Could not reach the MT5 bridge.', 502)
  }

  let expiredLinks: { login: string; user: { email: string } }[]
  try {
    expiredLinks = await prisma.mt5Account.findMany({
      where: {
        user: {
          isAdmin: false,
          subscriptions: { none: { status: 'ACTIVE', expiresAt: { gt: new Date() } } },
        },
      },
      include: { user: { select: { email: true } } },
    })
  } catch {
    return jsonError('Could not load client account mappings.', 503)
  }

  const expired = expiredLinks.filter((link) => activeLogins.has(link.login))
  const deactivated: { login: string; email: string }[] = []
  const failed: { login: string; email: string; error: string }[] = []
  for (const link of expired) {
    try {
      const response = await fetch(
        `${base}/v1/accounts/${encodeURIComponent(link.login)}/deactivate`,
        {
          method: 'POST',
          headers: { Authorization: `Bearer ${bridgeKey}` },
          cache: 'no-store',
          signal: AbortSignal.timeout(20_000),
        },
      )
      if (response.ok) {
        deactivated.push({ login: link.login, email: link.user.email })
      } else {
        const body = await response.json().catch(() => null) as { error?: string } | null
        failed.push({
          login: link.login,
          email: link.user.email,
          error: body?.error ?? `The bridge refused the deactivation (HTTP ${response.status}).`,
        })
      }
    } catch {
      failed.push({ login: link.login, email: link.user.email, error: 'Could not reach the MT5 bridge.' })
    }
  }

  let verified = false
  let verificationError: string | undefined
  try {
    const remainingActiveLogins = await getActiveStudentLogins(base, bridgeKey)
    verified = true
    for (const link of expired) {
      if (remainingActiveLogins.has(link.login) && !failed.some((item) => item.login === link.login)) {
        failed.push({
          login: link.login,
          email: link.user.email,
          error: 'The bridge still reports this expired account as active after deactivation.',
        })
      }
    }
  } catch (error) {
    verificationError = error instanceof Error ? error.message : 'Could not verify bridge account status.'
  }

  return Response.json(
    { checked: expiredLinks.length, activeOnBridge: expired.length, deactivated, failed, verified, verificationError },
    { headers: { 'Cache-Control': 'no-store' } },
  )
}
