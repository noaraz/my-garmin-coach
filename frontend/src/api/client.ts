import type {
  Profile, ProfileUpdate,
  HRZone, HRZoneCreate,
  PaceZone,
  WorkoutTemplate, WorkoutTemplateCreate,
  ScheduledWorkout, ScheduleCreate,
  CalendarResponse, ScheduledWorkoutWithActivity,
  SyncAllResponse, SyncStatusItem,
  GarminStatusResponse, GarminActivity,
  BootstrapResponse,
  TokenResponse,
  ValidateResult, CommitResult, ActivePlan, PlanWorkoutInput,
  PlanCoachMessage,
} from './types'

const BASE = '/api/v1'

// Singleton promise: if a refresh is already in flight, all callers share it.
// Prevents concurrent 401s from each independently rotating the token. The
// backend tolerates reuse of a just-rotated token only within 60s of its last
// reuse (grace window, kept for client retries after a Worker 504), and each
// reuse replaces the token the previous one issued; any other reuse of a
// revoked token triggers theft detection (revoke-all).
let _refreshPromise: Promise<boolean> | null = null

// Tabs share one refresh cookie, so they must not refresh at the same time
// (e.g. several restored tabs mounting with an expired token): the backend
// would see the same rotated token more than once. A Web Lock serialises them
// across tabs; a tab that waited re-checks localStorage, since the tab ahead
// of it may already have stored a fresh access token.
const REFRESH_LOCK = 'garmincoach-auth-refresh'

// A refresh holds that lock, so it must not hang: a stalled request (dead
// connection after sleep) would block every tab's refresh. Above the Worker's
// 30s write timeout, so a slow-but-alive request still gets its 504 first.
const REFRESH_TIMEOUT_MS = 35_000

/** The refresh endpoint could not be reached (5xx / network). Says nothing
 * about whether the session is still valid — callers must not log out. */
export class RefreshUnavailableError extends Error {
  constructor() {
    super('Session refresh temporarily unavailable')
    this.name = 'RefreshUnavailableError'
  }
}

export async function tryRefreshToken(): Promise<boolean> {
  if (_refreshPromise) return _refreshPromise
  _refreshPromise = _refreshAcrossTabs().finally(() => { _refreshPromise = null })
  return _refreshPromise
}

async function _refreshAcrossTabs(): Promise<boolean> {
  const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined
  if (!locks) return _doRefresh()  // very old browsers: per-tab singleton only

  const tokenBefore = localStorage.getItem('access_token')
  return locks.request(REFRESH_LOCK, async () => {
    const tokenNow = localStorage.getItem('access_token')
    if (tokenNow && tokenNow !== tokenBefore) return true  // another tab refreshed
    return _doRefresh()
  })
}

// Resolves true (refreshed) or false (session invalid: 4xx). Throws
// RefreshUnavailableError when the server is unreachable or returns 5xx twice.
async function _doRefresh(attempt = 1): Promise<boolean> {
  let res: Response
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), REFRESH_TIMEOUT_MS)
  try {
    res = await fetch(`${BASE}/auth/refresh`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'include',
      signal: controller.signal,
    })
  } catch {
    // Network error or timeout: like a 5xx, the refresh may have been applied.
    if (attempt < 2) return _doRefresh(attempt + 1)
    throw new RefreshUnavailableError()
  } finally {
    clearTimeout(timer)
  }

  if (res.status >= 500) {
    // A Worker 504 may mean the refresh was applied upstream; the immediate
    // retry lands inside the backend's reuse grace window.
    if (attempt < 2) return _doRefresh(attempt + 1)
    throw new RefreshUnavailableError()
  }
  if (!res.ok) {
    return false
  }

  const data = await res.json() as TokenResponse
  localStorage.setItem('access_token', data.access_token)
  return true
}

async function request<T>(path: string, options: RequestInit = {}, retried = false): Promise<T> {
  const token = localStorage.getItem('access_token')
  const authHeader: Record<string, string> = token
    ? { Authorization: `Bearer ${token}` }
    : {}

  const res = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json', ...authHeader, ...options.headers },
    credentials: 'include',
    ...options,
  })

  if (res.status === 401) {
    // Only redirect if this was an authenticated request (token expired / revoked).
    // Auth endpoints (login, register) have no token — let the error propagate so
    // the form can display "Invalid credentials" instead of silently reloading.
    if (token && !retried) {
      // Try to refresh the token
      // RefreshUnavailableError propagates: the request fails, but the
      // session is kept (no token removal, no /login redirect).
      const refreshed = await tryRefreshToken()
      if (refreshed) {
        // Retry the original request with the new token
        return request<T>(path, options, true)
      }
    }

    // Refresh failed or already retried — clear tokens and redirect
    if (token) {
      localStorage.removeItem('access_token')
      window.location.href = '/login'
      return undefined as T
    }
  }

  if (!res.ok) {
    let message: string
    try {
      const body = await res.json() as { detail?: string | Array<{ msg: string }> | unknown }
      if (Array.isArray(body.detail)) {
        message = body.detail.map(e => e.msg).join(', ')
      } else if (typeof body.detail === 'string') {
        message = body.detail
      } else {
        message = JSON.stringify(body.detail ?? body)
      }
    } catch {
      message = await res.text()
    }
    throw new Error(`${res.status}: ${message}`)
  }
  if (res.status === 204) return undefined as T
  return res.json()
}

export const fetchProfile = () => request<Profile>('/profile')
export const updateProfile = (data: ProfileUpdate) =>
  request<Profile>('/profile', { method: 'PUT', body: JSON.stringify(data) })

export const fetchHRZones = () => request<HRZone[]>('/zones/hr')
export const updateHRZones = (zones: HRZoneCreate[]) =>
  request<HRZone[]>('/zones/hr', { method: 'PUT', body: JSON.stringify(zones) })
export const recalculateHRZones = () =>
  request<HRZone[]>('/zones/hr/recalculate', { method: 'POST' })

export const fetchPaceZones = () => request<PaceZone[]>('/zones/pace')
export const recalculatePaceZones = () =>
  request<PaceZone[]>('/zones/pace/recalculate', { method: 'POST' })

export const fetchWorkoutTemplates = () => request<WorkoutTemplate[]>('/workouts')

export const fetchWorkoutTemplate = (id: number) =>
  request<WorkoutTemplate>(`/workouts/${id}`)

export const createTemplate = (body: WorkoutTemplateCreate) =>
  request<WorkoutTemplate>('/workouts', { method: 'POST', body: JSON.stringify(body) })

export const updateTemplate = (id: number, body: Partial<WorkoutTemplateCreate>) =>
  request<WorkoutTemplate>(`/workouts/${id}`, { method: 'PUT', body: JSON.stringify(body) })

export const deleteTemplate = (id: number) =>
  request<void>(`/workouts/${id}`, { method: 'DELETE' })

export const fetchCalendarRange = (start: string, end: string) =>
  request<CalendarResponse>(`/calendar?start=${start}&end=${end}`)
export const scheduleWorkout = (body: ScheduleCreate) =>
  request<ScheduledWorkout>('/calendar', { method: 'POST', body: JSON.stringify(body) })
export const rescheduleWorkout = (id: number, date: string) =>
  request<ScheduledWorkout>(`/calendar/${id}`, {
    method: 'PATCH',
    body: JSON.stringify({ date }),
  })
export const updateWorkoutNotes = (id: number, notes: string) =>
  request<ScheduledWorkout>(`/calendar/${id}`, {
    method: 'PATCH',
    body: JSON.stringify({ notes }),
  })
export const unscheduleWorkout = (id: number) =>
  request<void>(`/calendar/${id}`, { method: 'DELETE' })

export const pairActivity = (scheduledId: number, activityId: number) =>
  request<ScheduledWorkoutWithActivity>(`/calendar/${scheduledId}/pair/${activityId}`, { method: 'POST' })
export const unpairActivity = (scheduledId: number) =>
  request<ScheduledWorkoutWithActivity>(`/calendar/${scheduledId}/unpair`, { method: 'POST' })
export const refreshActivity = (id: number) =>
  request<GarminActivity>(`/calendar/activities/${id}/refresh`, { method: 'POST' })

export const syncAll = () =>
  request<SyncAllResponse>('/sync/all', { method: 'POST' })
export const syncOne = (id: number) =>
  request<SyncStatusItem>(`/sync/${id}`, { method: 'POST' })
export const fetchSyncStatus = () =>
  request<SyncStatusItem[]>('/sync/status')

export const googleAuth = (accessToken: string, inviteCode?: string) =>
  request<TokenResponse>('/auth/google', {
    method: 'POST',
    body: JSON.stringify({ access_token: accessToken, invite_code: inviteCode ?? null }),
  })

export const fetchMe = () =>
  request<{ id: number; email: string; is_active: boolean; is_admin: boolean }>('/auth/me')

export const getGarminStatus = () =>
  request<GarminStatusResponse>('/garmin/status')

export const connectGarmin = (email: string, password: string) =>
  request<GarminStatusResponse>('/garmin/connect', {
    method: 'POST',
    body: JSON.stringify({ email, password }),
  })

export const disconnectGarmin = () =>
  request<GarminStatusResponse>('/garmin/disconnect', { method: 'POST' })

export const bootstrapAdmin = (setupToken: string, googleAccessToken: string) =>
  request<BootstrapResponse>('/auth/bootstrap', {
    method: 'POST',
    body: JSON.stringify({ setup_token: setupToken, google_access_token: googleAccessToken }),
  })

export const createInvite = () =>
  request<{ code: string }>('/auth/invite', { method: 'POST' })

export const resetAdmins = (setupToken: string) =>
  request<{ deleted: number }>('/auth/reset-admins', {
    method: 'POST',
    body: JSON.stringify({ setup_token: setupToken }),
  })

// Plan Coach
export const validatePlan = (name: string, workouts: PlanWorkoutInput[]) =>
  request<ValidateResult>('/plans/validate', {
    method: 'POST',
    body: JSON.stringify({ name, source: 'csv', workouts }),
  })

export const commitPlan = (planId: number) =>
  request<CommitResult>(`/plans/${planId}/commit`, { method: 'POST' })

export const getActivePlan = () =>
  request<ActivePlan | null>('/plans/active')

export const deletePlan = (planId: number) =>
  request<void>(`/plans/${planId}`, { method: 'DELETE' })

export const getChatHistory = () =>
  request<PlanCoachMessage[]>('/plans/chat/history')

export const sendChatMessage = (content: string) =>
  request<PlanCoachMessage>('/plans/chat/message', {
    method: 'POST',
    body: JSON.stringify({ content }),
  })

export async function logout(): Promise<void> {
  try {
    await fetch(`${BASE}/auth/logout`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'include',
    })
  } catch {
    // Best-effort — clear localStorage regardless
  }
  localStorage.removeItem('access_token')
}

export async function logoutAll(): Promise<void> {
  const token = localStorage.getItem('access_token')
  const authHeader: Record<string, string> = token
    ? { Authorization: `Bearer ${token}` }
    : {}

  await fetch(`${BASE}/auth/logout-all`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeader },
    credentials: 'include',
  })
}

async function downloadJson(path: string, filename: string): Promise<void> {
  const token = localStorage.getItem('access_token')
  const authHeader: Record<string, string> = token
    ? { Authorization: `Bearer ${token}` }
    : {}

  const res = await fetch(`${BASE}${path}`, { headers: { ...authHeader }, credentials: 'include' })
  if (!res.ok) throw new Error(`Export failed: ${res.status}`)
  const blob = await res.blob()
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  setTimeout(() => URL.revokeObjectURL(url), 100)
}

export function exportActivities(start: string, end: string): Promise<void> {
  return downloadJson(
    `/calendar/activities/export?start=${start}&end=${end}`,
    `garmin-export-${start}-${end}.json`,
  )
}

export function exportActivity(
  activity: Pick<GarminActivity, 'id' | 'date' | 'garmin_activity_id'>,
): Promise<void> {
  return downloadJson(
    `/calendar/activities/${activity.id}/export`,
    `garmin-export-${activity.date}-${activity.garmin_activity_id}.json`,
  )
}
