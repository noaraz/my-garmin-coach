import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import {
  fetchProfile, fetchHRZones, fetchCalendarRange,
  scheduleWorkout, rescheduleWorkout, syncAll,
  tryRefreshToken, logout, logoutAll, RefreshUnavailableError,
  exportActivities, exportActivity,
} from '../api/client'

const mockFetch = vi.fn()
globalThis.fetch = mockFetch

beforeEach(() => {
  mockFetch.mockReset()
  localStorage.clear()
  delete (window as { location?: unknown }).location
  ;(window as { location: Partial<Location> }).location = { href: '' } as Location
})

afterEach(() => {
  vi.restoreAllMocks()
})

function mockResponse(data: unknown, status = 200) {
  mockFetch.mockResolvedValueOnce({
    ok: status >= 200 && status < 300,
    status,
    json: async () => data,
    text: async () => JSON.stringify(data),
  })
}

describe('test_fetchProfile', () => {
  it('mock GET → profile object', async () => {
    const profile = { id: 1, name: 'Athlete', max_hr: 185, lthr: 162, threshold_pace: 270 }
    mockResponse(profile)
    const result = await fetchProfile()
    expect(mockFetch).toHaveBeenCalledWith('/api/v1/profile', expect.objectContaining({ headers: expect.any(Object) }))
    expect(result.id).toBe(1)
    expect(result.lthr).toBe(162)
  })
})

describe('test_fetchHRZones', () => {
  it('mock GET → 5 zones', async () => {
    const zones = Array.from({ length: 5 }, (_, i) => ({
      id: i + 1, profile_id: 1, zone_number: i + 1,
      name: `Z${i + 1}`, lower_bpm: 100 + i * 20, upper_bpm: 120 + i * 20,
      calculation_method: 'coggan', pct_lower: 0.6, pct_upper: 0.7,
    }))
    mockResponse(zones)
    const result = await fetchHRZones()
    expect(result).toHaveLength(5)
    expect(result[0].zone_number).toBe(1)
  })
})

describe('test_fetchCalendarRange', () => {
  it('mock GET → workout list', async () => {
    const workouts = [
      { id: 1, date: '2026-03-09', sync_status: 'pending', completed: false },
      { id: 2, date: '2026-03-10', sync_status: 'synced', completed: false },
    ]
    mockResponse(workouts)
    const result = await fetchCalendarRange('2026-03-09', '2026-03-15')
    expect(mockFetch).toHaveBeenCalledWith('/api/v1/calendar?start=2026-03-09&end=2026-03-15', expect.any(Object))
    expect(result).toHaveLength(2)
  })
})

describe('test_scheduleWorkout', () => {
  it('POST with date+template_id', async () => {
    const created = { id: 10, date: '2026-03-15', workout_template_id: 3, sync_status: 'pending' }
    mockResponse(created, 201)
    const result = await scheduleWorkout({ template_id: 3, date: '2026-03-15' })
    expect(mockFetch).toHaveBeenCalledWith(
      '/api/v1/calendar',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ template_id: 3, date: '2026-03-15' }) })
    )
    expect(result.id).toBe(10)
  })
})

describe('test_rescheduleWorkout', () => {
  it('PATCH with new date', async () => {
    const updated = { id: 5, date: '2026-03-20', sync_status: 'modified' }
    mockResponse(updated)
    await rescheduleWorkout(5, '2026-03-20')
    expect(mockFetch).toHaveBeenCalledWith(
      '/api/v1/calendar/5',
      expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ date: '2026-03-20' }) })
    )
  })
})

describe('test_triggerSync', () => {
  it('POST sync', async () => {
    mockResponse({ synced: 3, failed: 0 })
    const result = await syncAll()
    expect(mockFetch).toHaveBeenCalledWith('/api/v1/sync/all', expect.objectContaining({ method: 'POST' }))
    expect(result.synced).toBe(3)
  })
})

describe('test_handles_network_error', () => {
  it('mock failure → error thrown', async () => {
    mockFetch.mockResolvedValueOnce({ ok: false, status: 500, text: async () => 'Internal Server Error' })
    await expect(fetchProfile()).rejects.toThrow('500:')
  })
})

describe('tryRefreshToken', () => {
  it('tryRefreshToken_concurrent_onlyOneRequest', async () => {
    // Two concurrent calls should result in only one fetch to /auth/refresh
    mockResponse({ access_token: 'new-token', token_type: 'bearer' })

    const [r1, r2] = await Promise.all([tryRefreshToken(), tryRefreshToken()])

    expect(r1).toBe(true)
    expect(r2).toBe(true)
    expect(mockFetch).toHaveBeenCalledTimes(1)  // singleton — only one request
    expect(localStorage.getItem('access_token')).toBe('new-token')
  })

  it('tryRefreshToken_success_storesNewToken', async () => {
    mockResponse({ access_token: 'new-token', token_type: 'bearer' })

    const result = await tryRefreshToken()

    expect(result).toBe(true)
    expect(localStorage.getItem('access_token')).toBe('new-token')
    expect(mockFetch).toHaveBeenCalledWith(
      '/api/v1/auth/refresh',
      expect.objectContaining({
        method: 'POST',
        credentials: 'include',
      })
    )
  })

  it('tryRefreshToken_failure_returnsFalse', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: false,
      status: 401,
      json: async () => ({ detail: 'Token expired' }),
      text: async () => JSON.stringify({ detail: 'Token expired' }),
    })

    const result = await tryRefreshToken()

    expect(result).toBe(false)
    expect(localStorage.getItem('access_token')).toBeNull()
  })
})

describe('tryRefreshToken across tabs (Web Locks)', () => {
  // Tabs share one refresh cookie. The backend accepts each rotated token only
  // once inside its grace window, so tabs must refresh one at a time.
  let request: ReturnType<typeof vi.fn>

  function installLocks(beforeRun: () => void = () => {}) {
    request = vi.fn(async (_name: string, cb: () => Promise<boolean>) => {
      beforeRun()
      return cb()
    })
    Object.defineProperty(navigator, 'locks', { value: { request }, configurable: true })
  }

  afterEach(() => {
    delete (navigator as { locks?: unknown }).locks
  })

  it('tryRefreshToken_withLocks_refreshesInsideSharedLock', async () => {
    installLocks()
    localStorage.setItem('access_token', 'expired-token')
    mockResponse({ access_token: 'fresh-token', token_type: 'bearer' })

    const result = await tryRefreshToken()

    expect(result).toBe(true)
    expect(request).toHaveBeenCalledWith('garmincoach-auth-refresh', expect.any(Function))
    expect(mockFetch).toHaveBeenCalledTimes(1)
    expect(localStorage.getItem('access_token')).toBe('fresh-token')
  })

  it('tryRefreshToken_otherTabRefreshedWhileWaiting_skipsRequest', async () => {
    localStorage.setItem('access_token', 'expired-token')
    installLocks(() => localStorage.setItem('access_token', 'other-tab-token'))

    const result = await tryRefreshToken()

    expect(result).toBe(true)
    expect(mockFetch).not.toHaveBeenCalled()
    expect(localStorage.getItem('access_token')).toBe('other-tab-token')
  })
})

describe('tryRefreshToken when the server is unavailable', () => {
  // A 5xx (e.g. Worker 504) or network error says nothing about the session:
  // the refresh may even have succeeded upstream. Never treat it as logged out.
  it('tryRefreshToken_5xxThenOk_retriesOnceAndSucceeds', async () => {
    mockResponse({ detail: 'Upstream timed out' }, 504)
    mockResponse({ access_token: 'new-token', token_type: 'bearer' })

    const result = await tryRefreshToken()

    expect(result).toBe(true)
    expect(mockFetch).toHaveBeenCalledTimes(2)
    expect(localStorage.getItem('access_token')).toBe('new-token')
  })

  it('tryRefreshToken_5xxTwice_throwsUnavailable', async () => {
    mockResponse({ detail: 'Upstream timed out' }, 504)
    mockResponse({ detail: 'Upstream timed out' }, 504)

    await expect(tryRefreshToken()).rejects.toBeInstanceOf(RefreshUnavailableError)
    expect(mockFetch).toHaveBeenCalledTimes(2)
  })

  it('tryRefreshToken_networkErrorTwice_throwsUnavailable', async () => {
    mockFetch.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    mockFetch.mockRejectedValueOnce(new TypeError('Failed to fetch'))

    await expect(tryRefreshToken()).rejects.toBeInstanceOf(RefreshUnavailableError)
  })

  it('tryRefreshToken_requestHangs_timesOutAndThrowsUnavailable', async () => {
    // A hung refresh holds the cross-tab lock: it must end so other tabs can go on.
    vi.useFakeTimers()
    try {
      mockFetch.mockImplementation((_url: string, init: RequestInit) =>
        new Promise((_resolve, reject) => {
          init.signal?.addEventListener('abort', () =>
            reject(new DOMException('The operation was aborted.', 'AbortError')),
          )
        }),
      )

      const result = tryRefreshToken()
      const assertion = expect(result).rejects.toBeInstanceOf(RefreshUnavailableError)
      await vi.advanceTimersByTimeAsync(2 * 35_000)

      await assertion
      expect(mockFetch).toHaveBeenCalledTimes(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it('client_401_refreshUnavailable_keepsTokenAndDoesNotRedirect', async () => {
    localStorage.setItem('access_token', 'old-token')
    mockResponse({ detail: 'Unauthorized' }, 401)
    mockResponse({ detail: 'Upstream timed out' }, 504)
    mockResponse({ detail: 'Upstream timed out' }, 504)

    await expect(fetchProfile()).rejects.toThrow()

    expect(window.location.href).toBe('')
    expect(localStorage.getItem('access_token')).toBe('old-token')
  })
})

describe('401 retry behavior', () => {
  it('client_401_triesToRefresh_thenRetries', async () => {
    localStorage.setItem('access_token', 'old-token')

    let callCount = 0
    mockFetch.mockImplementation(() => {
      callCount++
      if (callCount === 1) {
        // First call to /profile returns 401
        return Promise.resolve({
          ok: false,
          status: 401,
          json: async () => ({ detail: 'Unauthorized' }),
          text: async () => JSON.stringify({ detail: 'Unauthorized' }),
        })
      } else if (callCount === 2) {
        // Second call to /auth/refresh succeeds
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => ({ access_token: 'new-token', token_type: 'bearer' }),
          text: async () => JSON.stringify({ access_token: 'new-token', token_type: 'bearer' }),
        })
      } else {
        // Third call to /profile succeeds
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => ({ id: 1, name: 'Test' }),
          text: async () => JSON.stringify({ id: 1, name: 'Test' }),
        })
      }
    })

    const profile = await fetchProfile()

    expect(profile).toEqual({ id: 1, name: 'Test' })
    expect(mockFetch).toHaveBeenCalledTimes(3)
    expect(localStorage.getItem('access_token')).toBe('new-token')
  })

  it('client_401_refreshFails_redirectsToLogin', async () => {
    localStorage.setItem('access_token', 'old-token')

    let callCount = 0
    mockFetch.mockImplementation(() => {
      callCount++
      if (callCount === 1) {
        // First call to /profile returns 401
        return Promise.resolve({
          ok: false,
          status: 401,
          json: async () => ({ detail: 'Unauthorized' }),
          text: async () => JSON.stringify({ detail: 'Unauthorized' }),
        })
      } else {
        // Second call to /auth/refresh fails
        return Promise.resolve({
          ok: false,
          status: 401,
          json: async () => ({ detail: 'Refresh token expired' }),
          text: async () => JSON.stringify({ detail: 'Refresh token expired' }),
        })
      }
    })

    // Should not throw, but redirect
    await fetchProfile()

    expect(window.location.href).toBe('/login')
    expect(localStorage.getItem('access_token')).toBeNull()
  })

  it('client_401_noInfiniteRetry', async () => {
    localStorage.setItem('access_token', 'old-token')

    let callCount = 0
    mockFetch.mockImplementation(() => {
      callCount++
      if (callCount === 1) {
        // First call to /profile returns 401
        return Promise.resolve({
          ok: false,
          status: 401,
          json: async () => ({ detail: 'Unauthorized' }),
          text: async () => JSON.stringify({ detail: 'Unauthorized' }),
        })
      } else if (callCount === 2) {
        // Second call to /auth/refresh succeeds
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => ({ access_token: 'new-token', token_type: 'bearer' }),
          text: async () => JSON.stringify({ access_token: 'new-token', token_type: 'bearer' }),
        })
      } else {
        // Third call (retry) to /profile STILL returns 401 (token invalid)
        return Promise.resolve({
          ok: false,
          status: 401,
          json: async () => ({ detail: 'Unauthorized' }),
          text: async () => JSON.stringify({ detail: 'Unauthorized' }),
        })
      }
    })

    await fetchProfile()

    // Should redirect, not retry infinitely
    expect(mockFetch).toHaveBeenCalledTimes(3)
    expect(window.location.href).toBe('/login')
  })
})

describe('logout', () => {
  it('logout_callsBackendEndpoint', async () => {
    localStorage.setItem('access_token', 'token')
    mockResponse({ ok: true })

    await logout()

    expect(mockFetch).toHaveBeenCalledWith(
      '/api/v1/auth/logout',
      expect.objectContaining({
        method: 'POST',
        credentials: 'include',
      })
    )
    expect(localStorage.getItem('access_token')).toBeNull()
  })
})

describe('logoutAll', () => {
  it('logoutAll_callsBackendEndpoint', async () => {
    localStorage.setItem('access_token', 'token')
    mockResponse({ revoked: 3 })

    await logoutAll()

    expect(mockFetch).toHaveBeenCalledWith(
      '/api/v1/auth/logout-all',
      expect.objectContaining({
        method: 'POST',
        credentials: 'include',
      })
    )
  })
})

describe('export downloads', () => {
  let downloads: string[]

  beforeEach(() => {
    downloads = []
    URL.createObjectURL = vi.fn(() => 'blob:test')
    URL.revokeObjectURL = vi.fn()
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      downloads.push(this.download)
    })
  })

  function mockBlobResponse(status = 200) {
    mockFetch.mockResolvedValueOnce({
      ok: status >= 200 && status < 300,
      status,
      blob: async () => new Blob(['{}'], { type: 'application/json' }),
    })
  }

  it('exportActivity requests /calendar/activities/7/export and downloads garmin-export-2026-04-10-garmin-42.json', async () => {
    mockBlobResponse()

    await exportActivity({ id: 7, date: '2026-04-10', garmin_activity_id: 'garmin-42' })

    expect(mockFetch.mock.calls[0][0]).toBe('/api/v1/calendar/activities/7/export')
    expect(downloads).toEqual(['garmin-export-2026-04-10-garmin-42.json'])
  })

  it('exportActivity throws "Export failed: 502" when the response is not ok', async () => {
    mockBlobResponse(502)

    await expect(
      exportActivity({ id: 7, date: '2026-04-10', garmin_activity_id: 'garmin-42' }),
    ).rejects.toThrow('Export failed: 502')
    expect(downloads).toEqual([])
  })

  it('exportActivities still requests the range URL and filename', async () => {
    mockBlobResponse()

    await exportActivities('2026-01-01', '2026-01-31')

    expect(mockFetch.mock.calls[0][0]).toBe('/api/v1/calendar/activities/export?start=2026-01-01&end=2026-01-31')
    expect(downloads).toEqual(['garmin-export-2026-01-01-2026-01-31.json'])
  })
})
