import { randomUuid } from '@hermes/shared'
import { useState } from 'react'

import { type ProfileScope, saveHermesConfigRecord } from '@/hermes'
import { useI18n } from '@/i18n'
import { notifyError } from '@/store/notifications'

import { useHermesConfigRecord } from '../hooks/use-config-record'
import { ToggleRow } from './primitives'

const copy = {
  ko: {
    pause: '작업 후 자동 화면 관찰 일시 중지', scope: '현재 프로필의 허용·제외 목록은 유지됩니다. 직접 요청한 캡처는 별도입니다.',
    allowed: '허용 앱', excluded: '제외 앱', titles: '제외할 창 제목 문구', unrestricted: '제외 목록 이외의 앱',
    empty: '없음', noApps: '허용한 앱 없음', loading: '관찰 설정을 불러오는 중입니다.',
    unavailable: '이 프로필의 관찰 설정을 확인할 수 없습니다.', saveFailed: '관찰 설정을 저장할 수 없습니다.',
    editor: '목록은 설정의 구성 편집기에서 computer_use.capture_after_policy 항목을 변경하세요.'
  },
  en: {
    pause: 'Pause automatic post-action captures', scope: 'Keeps this profile’s app and title lists. Explicit capture requests are separate.',
    allowed: 'Allowed apps', excluded: 'Excluded apps', titles: 'Excluded title fragments', unrestricted: 'Apps outside the exclusion list',
    empty: 'None', noApps: 'No apps permitted', loading: 'Loading observation settings.',
    unavailable: 'Observation settings are unavailable for this profile.', saveFailed: 'Could not save observation settings.',
    editor: 'Edit the lists in the Settings config editor under computer_use.capture_after_policy.'
  }
}

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined
}

function names(value: unknown): value is string[] {
  return Array.isArray(value) && value.every(item => typeof item === 'string' && item.trim() !== '')
}

export function ObservationScopePanel({ profile }: { profile?: ProfileScope }) {
  const { locale } = useI18n()
  const c = copy[locale.startsWith('ko') ? 'ko' : 'en']
  const { data, isError, refetch, writeScope } = useHermesConfigRecord(profile)
  const [saving, setSaving] = useState(false)
  const policy = record(record(data?.computer_use)?.capture_after_policy)
  const allowed = policy?.allow_apps
  const excluded = policy?.exclude_apps
  const titles = policy?.exclude_title_contains

  if (!data && !isError) return <p role="status">{c.loading}</p>
  if (isError || !policy || typeof policy.paused !== 'boolean' || typeof policy.control_revision !== 'string' ||
      (allowed !== null && !names(allowed)) || !names(excluded) || !names(titles)) {
    return <p role="status">{c.unavailable}</p>
  }

  const toggle = async (paused: boolean) => {
    if (saving) return
    setSaving(true)
    try {
      // Sparse update pinned to the gateway/profile which supplied the displayed lists.
      const result = await saveHermesConfigRecord({
        computer_use: { capture_after_policy: { paused, control_revision: randomUuid() } }
      }, writeScope ?? profile)
      if (!result.ok) throw new Error(c.saveFailed)
      await refetch()
    } catch (error) {
      notifyError(error, c.saveFailed)
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="grid gap-2" aria-label={c.pause}>
      <ToggleRow checked={policy.paused} disabled={saving} label={c.pause} description={c.scope} onChange={on => void toggle(on)} />
      <dl className="grid gap-1 px-2 text-xs">
        {[
          [c.allowed, allowed === null ? c.unrestricted : allowed.join(', ') || c.noApps],
          [c.excluded, excluded.join(', ') || c.empty],
          [c.titles, titles.join(', ') || c.empty]
        ].map(([label, value]) => (
          <div key={label} className="grid gap-0.5">
            <dt className="font-medium">{label}</dt>
            <dd className="break-words text-muted-foreground">{value}</dd>
          </div>
        ))}
      </dl>
      <p className="px-2 text-xs text-muted-foreground">{c.editor}</p>
    </section>
  )
}
