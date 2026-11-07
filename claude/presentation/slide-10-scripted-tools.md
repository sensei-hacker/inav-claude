$ python3 claude/locks/lock_manager.py status
inav:  LOCKED — task 'investigate-fw-inflight-detection-dead-reckoning', since 2026-10-27
inav2: LOCKED — task 'poc-pic-protocol-module-hardware', since 2026-11-04
inav3: unlocked (clean) — branch 'maintenance-10.x'
inav-configurator: LOCKED — task 'tpa-breakpoint-default-and-migration'

$ python3 claude/manager/scripts/project_ops.py unsent
Unsent active projects (24):
  - feature-motor-wizard-generalize   [📝 Planned]
  - fix-angle-mode-euler-frame-coupling   [Unassigned]

$ python3 claude/agents/email-manager/email_ops.py archive developer task.md
(write, re-read and hash-verify before reporting success)
