# Single-Activity Export Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add an "Export activity" button to the workout detail panel for any finished activity (a completed planned workout or an unplanned activity) that downloads that one activity's Garmin data as JSON, using the same code path as the existing date-range export. It must work well on both desktop and mobile.

**Architecture:** Pull the per-activity Garmin fetch out of `ExportService.build_export()` into one shared helper. `build_export()` and a new `build_activity_export()` both call it. A new route, `GET /api/v1/calendar/activities/{activity_id}/export`, serves the single-activity file. On the frontend, `exportActivities()` and a new `exportActivity()` share one blob-download helper. A new `ExportActivityButton` component appears in the completed and unplanned views of `WorkoutDetailPanel`, sized for touch on mobile.

**Tech Stack:** FastAPI + SQLModel (backend), React 18 + TypeScript + Vitest/RTL (frontend).

**Spec:** No separate spec file. The requirements were agreed in the session on 2026-12-21 and are recorded here:
1. Only finished activities get the button: a planned workout with a paired activity, or an unplanned activity. Planned workouts that are not done yet do not.
2. Reuse the existing export code (`backend/src/services/export_service.py`, `exportActivities` in `frontend/src/api/client.ts`). No second copy of the fetch logic.
3. The file has the same layout as the range export: `{exported_at, date_range: {start, end}, activities: [<one item>]}`, with `start == end == activity.date`.
4. If the Garmin fetch fails, return an HTTP error (502) and show "Export failed" in the panel. Never download a file that holds only an `error` item.
5. Filename: `garmin-export-<date>-<garmin_activity_id>.json`.
6. Design for mobile as well as desktop (see Global Constraints).
7. The PR must get a Render preview: its title contains `[Render Preview]`.

## Global Constraints

- Backend: `from __future__ import annotations`, type hints, no bare `except`, no raw SQL, ruff clean (including DTZ). Test names follow `test_<what>_<when>_<expect>`. Class-based async tests use no `@pytest.mark.asyncio`.
- Look up the DB row and check ownership **before** any Garmin call. Never hold the session open during Garmin calls (`build_export` already calls `await session.close()` before fetching; keep that).
- A missing activity and another user's activity both return the same **404** `"Activity not found"`, so the response does not reveal whether an ID exists.
- Frontend: strict TS, no `any`, **zero hardcoded hex** (CSS vars only), fonts follow the Typography rules (button text uses `'IBM Plex Sans Condensed'`), and no `dangerouslySetInnerHTML`.
- **Mobile (`useIsMobile()` true; the panel is the `.workout-detail-panel-mobile` 60vh bottom sheet, z-index 300, above the tab bar):**
  - The button is **full width** with **`minHeight: '44px'`** (touch target, same as `WorkoutPicker`) and `fontSize: '15px'`.
  - It sits directly below "Refresh from Garmin", with an `8px` gap, in both the completed and unplanned views, so the two Garmin actions read as one group.
  - The error text appears **inline under the button** (no toast or modal; a modal would stack on top of the bottom sheet), and is announced to screen readers (`role="alert"`).
  - The label stays short ("Export activity" / "Exporting…" / "Export failed — retry") so it never wraps at 320px width.
- **Desktop:** the same component, full width inside the 380px side panel, `padding: '8px 12px'`, `fontSize: '13px'`, matching the existing Refresh button's style.
- The button always renders for a finished activity, with no `garminConnected` guard (same rule as `onSync` in root CLAUDE.md). The API returns 403 when Garmin is not connected, and the button shows "Export failed — retry".
- Deploy only via `/release`; the preview comes from the PR title, not from a manual deploy.

## Review Focus

1. **Garmin fetch fails for this one activity** → the user expects an error, not a JSON file with no data. Covered by test `test_export_activity_when_garmin_fails_returns_502` (Task 1).
2. **Another user's activity ID** → expected 404, and no Garmin call is made. Covered by `test_export_activity_other_users_activity_returns_404` (Task 1), which asserts `get_activity` was not called.
3. **Planned workout that is not done yet** → no Export button, so the user can't export an empty file. Covered by test `does not render Export for a planned, not-completed workout` (Task 3).
4. **Double tap on mobile** → only one download. The button is disabled while exporting. Covered by test `disables the button while the export is in flight` (Task 3).
5. **Range-export regression after the refactor** → the main export still writes an `error` item for a failed activity instead of failing the whole range. Covered by the existing `test_export_service.py` tests staying green, plus a new `test_build_export_when_one_fetch_fails_keeps_error_item` (Task 1).

---

### Task 0: Docs first (Phase 0)

**Files:**
- Modify: `STATUS.md`: add an "In Progress — Single-Activity Export" table listing Tasks 1–4 with ⬜ marks.
- Modify: `PLAN.md` (root): in the feature table, add a row "Single-Activity Export" (`features/garmin-activity-fetch/`, depends on Activity Fetch and Workout Detail Panel) marked 🔄, and a short note under the "Workout Detail Panel (Feature 10)" section that finished activities get an Export button.
- Modify: `CLAUDE.md` (root):
  - In "FastAPI File Download Endpoints", add: a single-item export reuses the range export's per-item helper (`_fetch_activity_export`), returns 404 before any Garmin call, and returns 502 instead of a file that holds only an error item.
  - In "WorkoutDetailPanel Patterns", add: `ExportActivityButton` renders only for finished activities (completed or unplanned), always shows (no `garminConnected` guard), uses 44px touch targets on mobile, and shows errors inline.
- Modify: `features/garmin-activity-fetch/PLAN.md`: under "Export Workouts", add a "Single-activity export" subsection covering the route, file layout, filename, and error codes.
- Modify: `features/garmin-activity-fetch/CLAUDE.md`: gotchas about the shared `_fetch_activity_export` helper, the 404 before any Garmin call, the 502 on fetch failure, and the filename format.
- Modify: `features/calendar/CLAUDE.md`: the panel's button order in the completed and unplanned views (Refresh, then Export), and the rule that Export never shows on a planned workout that isn't done.
- Modify: `features/mobile-responsive/CLAUDE.md`: in the bottom-sheet notes, panel action buttons are full width, `minHeight: 44px`, `15px` text, stacked with an 8px gap, errors shown inline (no modal over the sheet).

- [ ] **Step 1:** Update `STATUS.md`.
- [ ] **Step 2:** Update root `PLAN.md`.
- [ ] **Step 3:** Update root `CLAUDE.md`.
- [ ] **Step 4:** Update `features/garmin-activity-fetch/PLAN.md`.
- [ ] **Step 5:** Update `features/garmin-activity-fetch/CLAUDE.md`.
- [ ] **Step 6:** Update `features/calendar/CLAUDE.md` and `features/mobile-responsive/CLAUDE.md`.
- [ ] **Step 7:** Run `claude-md-management:claude-md-improver` to audit all CLAUDE.md files touched above, and apply its fixes.
- [ ] **Step 8: Commit**

```bash
git add STATUS.md PLAN.md CLAUDE.md features/garmin-activity-fetch/ features/calendar/CLAUDE.md features/mobile-responsive/CLAUDE.md
git commit -m "docs: plan single-activity export"
```

---

### Task 1: Backend — shared fetch helper, single-activity service method, route

**Files:**
- Modify: `backend/src/services/export_service.py`
- Modify: `backend/src/api/routers/calendar.py` (new route next to `export_activities`, ~line 294)
- Test: `backend/tests/unit/test_export_service.py`
- Test: `backend/tests/integration/test_export_api.py`

**Interfaces:**
- Produces:
  - `async def _fetch_activity_export(garmin: SyncOrchestrator, act: GarminActivity, sem: asyncio.Semaphore) -> dict[str, Any]` (module-level; the current `fetch_one` body moved out unchanged. On success it returns the item with `summary` and `laps`; on `GarminAdapterError` it returns the item with `"error": "fetch_failed"`.)
  - `ExportService.build_activity_export(self, session: AsyncSession, user_id: int, garmin: SyncOrchestrator, activity_id: int) -> dict[str, Any] | None`. Returns `None` when the activity is missing or belongs to another user, and does so **before** any Garmin call. Otherwise it closes the session, fetches the item via the helper, and returns `{"exported_at", "date_range": {"start": d, "end": d}, "activities": [item]}`, where `d = act.date.isoformat()`.
  - Route `GET /api/v1/calendar/activities/{activity_id}/export` (`activity_id: int`). Same dependencies as `export_activities`. Returns 404 `"Activity not found"` when the service returns `None`. Returns 502 `"Garmin is temporarily unavailable — please try again later"` when `activities[0]` has an `"error"` key. Otherwise returns a `Response` with `application/json` and `Content-Disposition: attachment; filename="garmin-export-{date}-{garmin_activity_id}.json"`. Ends with `await persist_refreshed_token(garmin, current_user.id, session)`, as `refresh_activity` does.
  - No conflict with the `/activities/export` route: the path has a different number of segments.

- [ ] **Step 1: Write failing unit tests** in `TestExportService`:
  - `test_build_activity_export_returns_single_item_shape`: one owned activity (id=1, date 2026-01-15, garmin id "123456"); garmin mocks return a summary and 2 laps → `result["date_range"] == {"start": "2026-01-15", "end": "2026-01-15"}`, `len(result["activities"]) == 1`, `result["activities"][0]["laps"]` has 2 items.
  - `test_build_activity_export_when_not_owned_returns_none_without_garmin_call`: `session.get` returns an activity with `user_id=2` while the caller is user 1 → result `is None`, and `garmin.get_activity.assert_not_called()`.
  - `test_build_activity_export_when_missing_returns_none`: `session.get` returns `None` → result `is None`.
  - `test_build_export_when_one_fetch_fails_keeps_error_item`: two activities; `get_activity` raises `GarminAdapterError` for the first → `activities[0]["error"] == "fetch_failed"` and `activities[1]` has `"laps"`.
- [ ] **Step 2: Run** `cd backend && pytest tests/unit/test_export_service.py -v --no-cov`. Expected: the 3 new `build_activity_export` tests FAIL with `AttributeError`; the range test passes.
- [ ] **Step 3: Implement** the helper and `build_activity_export` as described in Interfaces. Use `await session.get(GarminActivity, activity_id)` for the lookup. `build_export` keeps its signature and output, and only swaps its inner `fetch_one` for the helper.
- [ ] **Step 4: Run** the unit tests again. Expected: all PASS.
- [ ] **Step 5: Write failing integration tests** in `TestExportAPI`, following the file's `create_app()` + dependency-override pattern and seeding real `GarminActivity` rows (no mocking of `build_activity_export`, so the ownership check and the shared helper are tested end to end):
  - `test_export_activity_returns_json_file`: owned row, date 2026-01-15, garmin id "12345" → 200, content-type `application/json`, `garmin-export-2026-01-15-12345.json` in Content-Disposition, `body["activities"][0]["garmin_activity_id"] == "12345"`.
  - `test_export_activity_other_users_activity_returns_404`: row with `user_id=2` → 404, and the mock orchestrator's `get_activity` was not called (have the override return one shared `MagicMock` instance so the test can assert on it).
  - `test_export_activity_missing_returns_404`: id 9999 → 404.
  - `test_export_activity_when_garmin_fails_returns_502`: the orchestrator mock's `get_activity.side_effect = GarminAdapterError("boom")` → 502.
  - `test_export_activity_requires_garmin`: override `_get_garmin_sync_service` to raise `HTTPException(403)` (same as the existing `test_export_requires_garmin`) → 403.
- [ ] **Step 6: Run** `pytest tests/integration/test_export_api.py -v --no-cov`. Expected: the new tests FAIL with 404 / 405 (no route yet).
- [ ] **Step 7: Implement the route** per Interfaces.
- [ ] **Step 8: Run** `pytest tests/unit/test_export_service.py tests/integration/test_export_api.py -v --no-cov && ruff check src/ tests/`. Expected: all PASS, ruff clean.
- [ ] **Step 9: Commit**: `test:` commit for the tests, then `feat(export): single-activity export endpoint` for the implementation (one commit each, per CLAUDE.md).

---

### Task 2: Frontend API — shared download helper + `exportActivity`

**Files:**
- Modify: `frontend/src/api/client.ts` (~line 270, `exportActivities`)
- Test: `frontend/src/tests/client.test.ts` (add a `describe('export downloads')` block)

**Interfaces:**
- Produces:
  - `async function downloadJson(path: string, filename: string): Promise<void>`: the body of today's `exportActivities` (auth header, `fetch`, `throw new Error(\`Export failed: ${res.status}\`)` when the response is not ok, blob → `<a download>` → revoke). Module-private.
  - `exportActivities(start: string, end: string): Promise<void>`: unchanged signature; now calls `downloadJson(\`/calendar/activities/export?start=${start}&end=${end}\`, \`garmin-export-${start}-${end}.json\`)`.
  - `exportActivity(activity: Pick<GarminActivity, 'id' | 'date' | 'garmin_activity_id'>): Promise<void>`: calls `downloadJson(\`/calendar/activities/${activity.id}/export\`, \`garmin-export-${activity.date}-${activity.garmin_activity_id}.json\`)`.

- [ ] **Step 1: Write failing tests** (stub `global.fetch`, `URL.createObjectURL`, and spy on `HTMLAnchorElement.prototype.click`):
  - `exportActivity requests /calendar/activities/7/export and downloads garmin-export-2026-04-10-garmin-42.json`: assert the fetch URL ends with `/calendar/activities/7/export`, and the clicked anchor's `download` equals the filename.
  - `exportActivity throws "Export failed: 502" when the response is not ok`.
  - `exportActivities still requests the range URL and filename`: regression guard for the refactor.
- [ ] **Step 2: Run** `cd frontend && npm test -- --run src/tests/client.test.ts`. Expected: FAIL (`exportActivity` is not exported).
- [ ] **Step 3: Implement** per Interfaces.
- [ ] **Step 4: Run** the same command plus `src/tests/ExportModal.test.tsx`. Expected: all PASS.
- [ ] **Step 5: Commit** (`test:` then `feat(export): exportActivity client helper`).

---

### Task 3: `ExportActivityButton` in the detail panel (desktop + mobile)

**Files:**
- Create: `frontend/src/components/calendar/ExportActivityButton.tsx`
- Modify: `frontend/src/components/calendar/WorkoutDetailPanel.tsx`: in `WorkoutDetailCompleted` (after the Refresh block, ~line 825, only when `workout.activity`), and in `WorkoutDetailUnplanned` (after the Refresh button, ~line 1136)
- Test: `frontend/src/components/calendar/__tests__/WorkoutDetailPanel.export.test.tsx` (follow `WorkoutDetailPanel.refresh.test.tsx`: `vi.hoisted` mock of `exportActivity`, `MemoryRouter`, `defaultProps`, `mockActivity`)

**Interfaces:**
- Consumes: `exportActivity` (Task 2), `useIsMobile()` (`frontend/src/hooks/useIsMobile.ts`).
- Produces: `export function ExportActivityButton({ activity }: { activity: GarminActivity }): JSX.Element`. Internal state is `'idle' | 'exporting' | 'error'`.
  - Labels and `aria-label`s: idle → `Export activity`; exporting → `Exporting…` (button `disabled`, `aria-busy="true"`); error → `Export failed — retry` (button enabled, click retries), plus `<p role="alert">` under it with the text `Couldn't export from Garmin. Check your connection in Settings and try again.`, styled `color: var(--color-error)`, `fontSize: 12px`, `marginTop: 6px`.
  - Style: full width; `border: 1px solid var(--border)`; `background: var(--bg-surface-2)`; `color: var(--text-primary)`; display font; desktop `padding 8px 12px` / `13px`; mobile `minHeight 44px` / `15px`; `marginTop: '8px'`; disabled → `opacity 0.6`, `cursor not-allowed`.
  - Render it **unconditionally** in both views. The unplanned view's Refresh button is currently `display: flex` and not full width. Leave its style unchanged, and wrap both buttons in a `display: flex; flexDirection: column; gap: 8px` container so on mobile they stack as one full-width group. Give that container `marginBottom: 20px` on mobile, so the last button isn't flush against the sheet's safe-area edge.

- [ ] **Step 1: Write failing tests**:
  - `renders Export for an unplanned activity` → `getByRole('button', { name: 'Export activity' })`.
  - `renders Export for a completed planned workout` (workout with `activity: mockActivity`).
  - `does not render Export for a planned, not-completed workout` (`activity: null`) → `queryByRole(... 'Export activity')` is null.
  - `calls exportActivity with the activity on click` → `toHaveBeenCalledWith(expect.objectContaining({ id: 1, garmin_activity_id: 'garmin-42' }))`.
  - `disables the button while the export is in flight` (a promise that never resolves) → button named `Exporting…` is disabled; a second click does not call the mock again (`toHaveBeenCalledTimes(1)`).
  - `shows an inline alert and a retry label when the export fails` → `findByRole('alert')`, then button `Export failed — retry`; clicking it calls the mock a second time.
  - `uses a 44px touch target on mobile`: set `window.matchMedia` to `matches: true` before rendering (do **not** use the file-level `useIsMobile` mock for this test; mock `useIsMobile` via `vi.hoisted` so each test can choose desktop or mobile) → `button.style.minHeight === '44px'`.
  - `uses compact desktop sizing`: desktop → `button.style.minHeight === ''` and `fontSize === '13px'`.
- [ ] **Step 2: Run** `npm test -- --run src/components/calendar/__tests__/WorkoutDetailPanel.export.test.tsx`. Expected: FAIL (no button).
- [ ] **Step 3: Implement** `ExportActivityButton` and add it in both views per Interfaces.
- [ ] **Step 4: Run** the full frontend suite: `npm test -- --run`. Expected: all PASS, including `WorkoutDetailPanel.refresh.test.tsx` and `src/tests/WorkoutDetailPanel.test.tsx`. Then `npx tsc -b`. Expected: no errors.
- [ ] **Step 5: Commit** (`test:` then `feat(calendar): export button in activity detail panel`).

---

### Task 4: Visual check (desktop + mobile), docs wrap-up, PR with Render preview

**Files:**
- Modify: `STATUS.md` (mark Tasks 0–4 ✅, add test counts), root `PLAN.md` (row 🔄 → ✅), `features/garmin-activity-fetch/PLAN.md` (✅)
- Optional, only if a card text lists export: `frontend/src/pages/HelpPage.tsx`

- [ ] **Step 1: Desktop check.** Run the dev stack, open the calendar, and open the panel on a completed workout and on an unplanned activity. Expected: "Export activity" sits under "Refresh from Garmin", and clicking it downloads `garmin-export-<date>-<id>.json` containing one activity with `laps`. Open a planned, not-done workout. Expected: no Export button.
- [ ] **Step 2: Mobile check.** In the browser pane run `resize_window` with the `mobile` preset (375×812), then also 320px wide. Open the panel from the Calendar day view **and** from the Today page. Expected: the bottom sheet shows the full-width 44px buttons stacked under Refresh, labels on one line, the button reachable by scrolling inside the 60vh sheet and not hidden by the tab bar, and the inline error readable in both light and dark themes. Screenshot each state. Reset with the `desktop` preset.
- [ ] **Step 3:** Run `claude-md-management:revise-claude-md` to record what this session learned (anything the build turned up that the Phase 0 notes missed) in root `CLAUDE.md` and the three feature `CLAUDE.md` files.
- [ ] **Step 4:** Run the `wrap-up-docs-check` skill, then mark STATUS.md and both PLAN.md files ✅ and commit (`docs: single-activity export done`).
- [ ] **Step 5: Open the PR via `/ship-pr`**, with a title that **contains `[Render Preview]`**, e.g. `feat: export a single activity from the detail panel [Render Preview]`. Then check the deployment: `gh api repos/noaraz/my-garmin-coach/deployments -q '.[0].id'`, then `gh api repos/noaraz/my-garmin-coach/deployments/<id>/statuses -q '.[0] | {state, environment_url}'`. Expected: `success` with a preview URL. Then repeat Step 2's mobile check on the preview URL, including a real phone if available (iOS Safari opens blob downloads in a preview/share sheet; confirm the file saves).
