import type { Account } from '../../api/types'

type AccountState = Pick<Account, 'platform' | 'enabled' | 'block_reasons'>

export function waitingReason(account: AccountState) {
  const reasons = account.block_reasons
  const messages: string[] = []
  if (!account.enabled) messages.push('已手动停用，请先启用')
  if (reasons.includes('maintenance')) messages.push('账号维护中')
  if (reasons.includes('credential_invalid')) {
    messages.push(
      account.platform === 'baidu'
        ? '登录已失效，请用原账号重新扫码'
        : account.platform === 'gdrive'
          ? '授权已失效，请用原 Google 账号重新授权'
          : reasons.includes('maintenance')
            ? '凭据失效，正在处理'
            : '凭据失效，请重新扫码',
    )
  } else if (reasons.includes('credential_unverified')) {
    messages.push('凭据待核验，可稍后刷新查看')
  }
  if (!messages.length && reasons.length) messages.push('账号受阻，请查看账号')
  return messages.join('。')
}
