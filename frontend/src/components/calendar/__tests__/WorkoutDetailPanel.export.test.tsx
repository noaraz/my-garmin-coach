import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const { mockExportActivity, mockIsMobile } = vi.hoisted(() => ({
  mockExportActivity: vi.fn(),
  mockIsMobile: vi.fn(() => false),
}))

vi.mock('../../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../api/client')>()
  return { ...actual, exportActivity: mockExportActivity }
})

vi.mock('../../../hooks/useIsMobile', () => ({ useIsMobile: () => mockIsMobile() }))

import { WorkoutDetailPanel } from '../WorkoutDetailPanel'
import type { GarminActivity, ScheduledWorkoutWithActivity } from '../../../api/types'

const mockActivity: GarminActivity = {
  id: 1,
  garmin_activity_id: 'garmin-42',
  activity_type: 'running',
  name: 'Morning Run',
  start_time: '2026-04-10T08:00:00',
  date: '2026-04-10',
  duration_sec: 3600,
  distance_m: 10000,
  avg_hr: 145,
  max_hr: 170,
  avg_pace_sec_per_km: 360,
  calories: 500,
}

const plannedWorkout: ScheduledWorkoutWithActivity = {
  id: 5,
  date: '2026-04-10',
  workout_template_id: null,
  training_plan_id: null,
  resolved_steps: null,
  garmin_workout_id: null,
  sync_status: 'pending',
  completed: false,
  notes: null,
  created_at: '2026-04-01T12:00:00',
  updated_at: '2026-04-01T12:00:00',
  matched_activity_id: null,
  activity: null,
}

const completedWorkout: ScheduledWorkoutWithActivity = {
  ...plannedWorkout,
  completed: true,
  matched_activity_id: 1,
  activity: mockActivity,
}

const noop = () => {}
const noopAsync = async () => {}

const defaultProps = {
  onClose: noop,
  onReschedule: noopAsync,
  onRemove: noopAsync,
  onUnpair: noopAsync,
  onUpdateNotes: noopAsync,
  onNavigateToBuilder: noop,
}

function renderUnplanned() {
  return render(
    <MemoryRouter>
      <WorkoutDetailPanel {...defaultProps} workout={null} activity={mockActivity} />
    </MemoryRouter>,
  )
}

const exportButton = () => screen.getByRole('button', { name: 'Export activity' })

describe('WorkoutDetailPanel — ExportActivityButton', () => {
  beforeEach(() => {
    mockExportActivity.mockReset()
    mockExportActivity.mockResolvedValue(undefined)
    mockIsMobile.mockReturnValue(false)
  })

  it('renders Export for an unplanned activity', () => {
    renderUnplanned()
    expect(exportButton()).toBeInTheDocument()
  })

  it('renders Export for a completed planned workout', () => {
    render(
      <MemoryRouter>
        <WorkoutDetailPanel {...defaultProps} workout={completedWorkout} />
      </MemoryRouter>,
    )
    expect(exportButton()).toBeInTheDocument()
  })

  it('does not render Export for a planned, not-completed workout', () => {
    render(
      <MemoryRouter>
        <WorkoutDetailPanel {...defaultProps} workout={plannedWorkout} />
      </MemoryRouter>,
    )
    expect(screen.queryByRole('button', { name: 'Export activity' })).toBeNull()
  })

  it('calls exportActivity with the activity on click', async () => {
    renderUnplanned()
    fireEvent.click(exportButton())
    await waitFor(() =>
      expect(mockExportActivity).toHaveBeenCalledWith(
        expect.objectContaining({ id: 1, garmin_activity_id: 'garmin-42' }),
      ),
    )
  })

  it('disables the button while the export is in flight', async () => {
    mockExportActivity.mockReturnValue(new Promise(() => {}))
    renderUnplanned()

    fireEvent.click(exportButton())

    const busy = await screen.findByRole('button', { name: 'Exporting…' })
    expect(busy).toBeDisabled()
    fireEvent.click(busy)
    expect(mockExportActivity).toHaveBeenCalledTimes(1)
  })

  it('shows an inline alert and a retry label when the export fails', async () => {
    mockExportActivity.mockRejectedValue(new Error('Export failed: 502'))
    renderUnplanned()

    fireEvent.click(exportButton())

    expect(await screen.findByRole('alert')).toHaveTextContent(/couldn't export/i)
    const retry = screen.getByRole('button', { name: 'Export failed — retry' })
    fireEvent.click(retry)
    await waitFor(() => expect(mockExportActivity).toHaveBeenCalledTimes(2))
  })

  it('uses a 44px touch target on mobile', () => {
    mockIsMobile.mockReturnValue(true)
    renderUnplanned()
    expect(exportButton().style.minHeight).toBe('44px')
    expect(exportButton().style.fontSize).toBe('15px')
  })

  it('gives the completed view Refresh button the same 44px touch target on mobile', () => {
    mockIsMobile.mockReturnValue(true)
    render(
      <MemoryRouter>
        <WorkoutDetailPanel {...defaultProps} workout={completedWorkout} onRefreshActivity={noop} />
      </MemoryRouter>,
    )
    expect(screen.getByRole('button', { name: 'Refresh from Garmin' }).style.minHeight).toBe('44px')
  })

  it('matches the unplanned view Refresh button to Export on mobile (44px, 15px)', () => {
    mockIsMobile.mockReturnValue(true)
    render(
      <MemoryRouter>
        <WorkoutDetailPanel {...defaultProps} workout={null} activity={mockActivity} onRefreshActivity={noop} />
      </MemoryRouter>,
    )
    const refresh = screen.getByRole('button', { name: 'Refresh from Garmin' })
    expect(refresh.style.minHeight).toBe('44px')
    expect(refresh.style.fontSize).toBe('15px')
  })

  it('uses compact desktop sizing', () => {
    renderUnplanned()
    expect(exportButton().style.minHeight).toBe('')
    expect(exportButton().style.fontSize).toBe('13px')
  })
})
