import webpush from 'web-push'
import { prisma } from '@/lib/prisma'

let configured = false

function configure() {
  if (configured) return
  const publicKey = process.env.NEXT_PUBLIC_VAPID_PUBLIC_KEY ?? ''
  const privateKey = process.env.VAPID_PRIVATE_KEY ?? ''
  if (!publicKey || !privateKey) throw new Error('VAPID keys are not configured.')
  webpush.setVapidDetails('mailto:support@skud.toporapula.dev', publicKey, privateKey)
  configured = true
}

export async function sendTradePush(login: string, payload: { title: string; body: string }) {
  configure()
  const subscriptions = await prisma.pushSubscription.findMany({ where: { login } })
  let sent = 0
  for (const subscription of subscriptions) {
    try {
      await webpush.sendNotification(
        {
          endpoint: subscription.endpoint,
          keys: { p256dh: subscription.p256dh, auth: subscription.auth },
        },
        JSON.stringify({ ...payload, url: '/dashboard' }),
        { TTL: 300 },
      )
      sent += 1
    } catch (error) {
      const statusCode = (error as { statusCode?: number }).statusCode
      if (statusCode === 404 || statusCode === 410) {
        // The browser dropped this subscription — forget it.
        await prisma.pushSubscription.delete({ where: { id: subscription.id } }).catch(() => {})
      } else {
        console.error('[push] send failed for login', login, statusCode ?? error)
      }
    }
  }
  return sent
}
