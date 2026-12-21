import { useState } from 'react'
import type { GarminActivity } from '../../api/types'
import { exportActivity } from '../../api/client'
import { useIsMobile } from '../../hooks/useIsMobile'

type ExportState = 'idle' | 'exporting' | 'error'

const LABELS: Record<ExportState, string> = {
  idle: 'Export activity',
  exporting: 'Exporting\u2026',
  error: 'Export failed \u2014 retry',
}

/** Downloads one finished activity's Garmin data (summary + laps) as JSON. */
export function ExportActivityButton({ activity }: { activity: GarminActivity }) {
  const isMobile = useIsMobile()
  const [state, setState] = useState<ExportState>('idle')
  const exporting = state === 'exporting'

  const handleExport = async () => {
    if (exporting) return
    setState('exporting')
    try {
      await exportActivity(activity)
      setState('idle')
    } catch {
      setState('error')
    }
  }

  return (
    <div>
      <button
        type="button"
        onClick={handleExport}
        disabled={exporting}
        aria-busy={exporting}
        style={{
          width: '100%',
          minHeight: isMobile ? '44px' : undefined,
          padding: '8px 12px',
          borderRadius: '4px',
          border: '1px solid var(--border)',
          background: 'var(--bg-surface-2)',
          color: 'var(--text-primary)',
          fontFamily: "'IBM Plex Sans Condensed', system-ui, sans-serif",
          fontSize: isMobile ? '15px' : '13px',
          whiteSpace: 'nowrap',
          cursor: exporting ? 'not-allowed' : 'pointer',
          opacity: exporting ? 0.6 : 1,
        }}
      >
        {LABELS[state]}
      </button>
      {state === 'error' && (
        <p
          role="alert"
          style={{
            margin: '6px 0 0',
            color: 'var(--color-error)',
            fontFamily: "'IBM Plex Sans', system-ui, sans-serif",
            fontSize: '12px',
          }}
        >
          Couldn't export from Garmin. Check your connection in Settings and try again.
        </p>
      )}
    </div>
  )
}
