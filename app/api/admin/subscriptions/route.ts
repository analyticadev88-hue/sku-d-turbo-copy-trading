import { requireAdmin } from '@/lib/admin-guard'
import { prisma } from '@/lib/prisma'

const NEAR_EXPIRY_DAYS = 7

function jsonError(error: string, status: number) {
  return Response.json({ error }, { status, headers: { 'Cache-Control': 'no-store' } })
}

export async function GET(request: Request) {
  const access = await requireAdmin(request)
  if ('error' in access) return access.error

  const now = new Date()
  const nearExpiryAt = new Date(now.getTime() + NEAR_EXPIRY_DAYS * 24 * 60 * 60 * 1000)
  const clientFilter = { isAdmin: false, mentorId: null, accessStatus: 'APPROVED' as const }

  try {
    const [expiredUsers, expiringUsers] = await Promise.all([
      prisma.user.findMany({
        where: {
          ...clientFilter,
          subscriptions: {
            some: { status: { in: ['ACTIVE', 'EXPIRED'] }, expiresAt: { lte: now } },
            none: { status: 'ACTIVE', expiresAt: { gt: now } },
          },
        },
        orderBy: { email: 'asc' },
        include: {
          subscriptions: {
            where: { status: { in: ['ACTIVE', 'EXPIRED'] }, expiresAt: { lte: now } },
            orderBy: { expiresAt: 'desc' },
            take: 1,
          },
        },
      }),
      prisma.user.findMany({
        where: {
          ...clientFilter,
          subscriptions: {
            some: { status: 'ACTIVE', expiresAt: { gt: now, lte: nearExpiryAt } },
          },
        },
        orderBy: { email: 'asc' },
        include: {
          subscriptions: {
            where: { status: 'ACTIVE', expiresAt: { gt: now, lte: nearExpiryAt } },
            orderBy: { expiresAt: 'asc' },
            take: 1,
          },
        },
      }),
    ])

    function toSubscriptionRow(user: typeof expiredUsers[number]) {
      const subscription = user.subscriptions[0]
      return {
        id: user.id,
        email: user.email,
        expiresAt: subscription.expiresAt.toISOString(),
        mentorName: subscription.mentorName,
      }
    }

    return Response.json(
      {
        expired: expiredUsers.map(toSubscriptionRow),
        expiring: expiringUsers.map(toSubscriptionRow),
        nearExpiryDays: NEAR_EXPIRY_DAYS,
      },
      { headers: { 'Cache-Control': 'no-store' } },
    )
  } catch {
    return jsonError('Could not load subscription status.', 503)
  }
}
