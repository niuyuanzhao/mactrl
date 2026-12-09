// Shared presentation of gateway channel breakers; this module owns no state or timers.
import { formatCountdown } from './models-catalog.js';

export const BREAKER_STRINGS = Object.freeze({
  locked: '渠道锁定',
  paused: '渠道暂停',
  manual: '需手动解除',
  remaining: '剩余',
  release: '解除',
  releaseScope: '？此操作作用于整个 UCP 渠道。',
  summary: '有',
  lockedBanner: '渠道已锁定',
  pausedBanner: '渠道暂停中',
  clearAll: '清除全部 UCP 冷却（含渠道暂停与锁定）',
  blockedRowTitle: '模型本身未冷却，但所属渠道已被 UCP 暂停或锁定',
});

/** Render one channel breaker consistently at every control-panel surface. */
export function breakerPresentation(channel, breaker, remaining = breaker?.remaining_seconds) {
  const S = BREAKER_STRINGS;
  const latched = breaker?.latched === true;
  const state = latched ? S.locked : S.paused;
  const countdown = !latched && Number.isFinite(remaining) && remaining > 0 ? formatCountdown(Math.ceil(remaining)) : '';
  const reason = typeof breaker?.reason === 'string' ? breaker.reason : '';
  const title = [channel, reason, latched ? S.manual : ''].filter(Boolean).join(' · ');
  const release = `${S.release} ${channel} ${state}`;
  const bannerState = latched
    ? `${S.lockedBanner}（${S.manual}）`
    : `${S.pausedBanner}${countdown ? `（${S.remaining} ${countdown}）` : ''}`;
  return {
    latched,
    chip: countdown ? `${state} ${countdown}` : state,
    title,
    release,
    confirm: `${release}${S.releaseScope}`,
    summary: `${S.summary}${state}`,
    banner: `⚠ ${channel} ${bannerState}${reason ? `${latched || countdown ? '· ' : ' · '}${reason}` : ''}`,
  };
}
