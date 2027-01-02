import { requireAdmin } from '@/lib/admin-guard'
import { prisma } from '@/lib/prisma'

type AnalysisPairInput = {
  symbol: string
}

function jsonError(error: string, status: number) {
  return Response.json({ error }, { status, headers: { 'Cache-Control': 'no-store' } })
}

function validPairs(value: unknown): value is AnalysisPairInput[] {
  if (!Array.isArray(value) || value.length > 2) return false
  const seen = new Set<string>()
  for (const pair of value) {
    if (!pair || typeof pair !== 'object') return false
    const candidate = pair as Record<string, unknown>
    if (typeof candidate.symbol !== 'string' ||
        !/^[A-Za-z0-9._ ()-]{1,64}$/.test(candidate.symbol.trim())) {
      return false
    }
    const key = candidate.symbol.trim().toLowerCase()
    if (seen.has(key)) return false
    seen.add(key)
  }
  return true
}

async function getPairs() {
  return prisma.analysisPair.findMany({
    orderBy: { slot: 'asc' },
    select: { symbol: true },
  })
}

export async function GET(request: Request) {
  const access = await requireAdmin(request)
  if ('error' in access) return access.error

  try {
    return Response.json({ pairs: await getPairs() }, { headers: { 'Cache-Control': 'no-store' } })
  } catch (error) {
    console.error('[analysis pairs] could not load selection', error)
    return jsonError('Could not load the current analysis pairs.', 503)
  }
}

export async function POST(request: Request) {
  const origin = request.headers.get('origin')
  if (origin && origin !== new URL(request.url).origin) {
    return jsonError('Invalid request origin.', 403)
  }
  const access = await requireAdmin(request)
  if ('error' in access) return access.error

  let payload: { pairs?: unknown } | null
  try {
    payload = await request.json() as { pairs?: unknown }
  } catch {
    return jsonError('Invalid pair selection.', 400)
  }
  const pairs = payload?.pairs
  if (!validPairs(pairs)) {
    return jsonError('Choose up to two unique pairs with valid symbols.', 400)
  }

  try {
    await prisma.$transaction(async (transaction) => {
      await transaction.analysisPair.deleteMany()
      if (pairs.length) {
        await transaction.analysisPair.createMany({
          data: pairs.map((pair, slot) => ({
            slot,
            symbol: pair.symbol.trim(),
          })),
        })
      }
    })
    return Response.json({ pairs: await getPairs() }, { headers: { 'Cache-Control': 'no-store' } })
  } catch (error) {
    console.error('[analysis pairs] could not save selection', error)
    return jsonError('Could not save the selected pairs.', 503)
  }
}
