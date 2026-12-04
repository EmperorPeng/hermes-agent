import { execFile } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { open } from 'node:fs/promises'
import path from 'node:path'
import { promisify } from 'node:util'

type Remaining = 'work_remaining' | 'no_work_observed' | 'not_applicable' | 'unconfirmed'

export type AdeleFleetStatus =
  | { state: 'unconfigured'; configPath: string }
  | { state: 'unconfirmed'; code: 'invalid_target' | 'gateway_unconfirmed' }
  | { state: 'available'; fleet: string; distro: string; checkedAt: number; generation: number | null;
      latched: boolean; remaining: Remaining; validUntil: number | null }

interface Target {
  fleet_id: string
  distro: string
  user: string
  python: string
  gateway_home: string
}

const run = promisify(execFile)
function targetName(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0 && value.length <= 256 &&
    !/[\u0000-\u001f\u007f]/.test(value)
}

function linuxPath(value: unknown): value is string {
  return typeof value === 'string' && value.startsWith('/') && !value.startsWith('//') &&
    !value.split('/').includes('..') && !/[\u0000-\u001f\u007f]/.test(value)
}

function targetFrom(value: Partial<Target>): Target {
  if (!value || !targetName(value.fleet_id) ||
      !targetName(value.distro) || value.distro.startsWith('-') ||
      !targetName(value.user) || value.user.startsWith('-') || value.user === 'root' ||
      !linuxPath(value.python) || !linuxPath(value.gateway_home)) {
    throw new Error('Invalid WSL target')
  }
  return { fleet_id: value.fleet_id, distro: value.distro, user: value.user, python: value.python,
    gateway_home: value.gateway_home }
}

async function readTarget(file: string): Promise<Target> {
  const handle = await open(file, 'r')
  try {
    const metadata = await handle.stat()
    if (!metadata.isFile() || metadata.size > 8192) { throw new Error('Invalid target file') }
    return targetFrom(JSON.parse((await handle.readFile('utf8')).replace(/^\uFEFF/, '')))
  } finally {
    await handle.close()
  }
}

export async function readAdeleFleetStatus(userData: string): Promise<AdeleFleetStatus> {
  const file = path.join(userData, 'adele-fleet.json')
  let target: Target
  try {
    target = await readTarget(file)
  } catch (err) {
    return (err as NodeJS.ErrnoException).code === 'ENOENT'
      ? { state: 'unconfigured', configPath: file } : { state: 'unconfirmed', code: 'invalid_target' }
  }
  const requestId = randomUUID()
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => key.toUpperCase() !== 'WSLENV'))
  const wsl = path.join(process.env.SystemRoot || 'C:\\Windows', process.arch === 'ia32' ? 'Sysnative' : 'System32', 'wsl.exe')
  try {
    const { stdout } = await run(wsl, ['--distribution', target.distro, '--user', target.user, '--cd', '/', '--exec',
      target.python, '-I', '-m', 'hermes_cli.adele_control', 'status', `--fleet-id=${target.fleet_id}`,
      `--gateway-home=${target.gateway_home}`, `--request-id=${requestId}`],
    { encoding: 'utf8', timeout: 20_000, maxBuffer: 528384, windowsHide: true, env })
    const envelope = JSON.parse(stdout)
    const result = envelope?.result
    if (envelope?.protocol !== 'adele-control-v1' || envelope.action !== 'status' || envelope.outcome !== 'available' ||
        envelope.fleet_id !== target.fleet_id || envelope.request_id !== requestId || result?.state !== 'available' ||
        result.fleet_id !== target.fleet_id || result.request_id !== requestId) {
      throw new Error('Unconfirmed response')
    }
    const stop = result.stop
    if (stop !== null && (typeof stop?.latched !== 'boolean' || !Number.isSafeInteger(stop.generation) ||
        stop.generation < 1 || typeof stop.authority_epoch !== 'string' || !stop.authority_epoch.trim() ||
        !Number.isSafeInteger(stop.state_revision) || stop.state_revision < stop.generation)) {
      throw new Error('Unconfirmed stop')
    }
    const checkedAt = Date.now()
    const work = result.gateway_work
    const expiry = typeof work?.valid_until === 'string' ? Date.parse(work.valid_until) : NaN
    const fresh = stop?.latched && expiry > checkedAt &&
      (work?.state === 'work_remaining' || work?.state === 'no_work_observed')
    return { state: 'available', fleet: target.fleet_id, distro: target.distro, checkedAt,
      generation: stop?.generation ?? null, latched: stop?.latched ?? false,
      remaining: stop?.latched ? (fresh ? work.state : 'unconfirmed') : 'not_applicable',
      validUntil: fresh ? expiry : null }
  } catch {
    return { state: 'unconfirmed', code: 'gateway_unconfirmed' }
  }
}
