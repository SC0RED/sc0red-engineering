## Intent

**Purpose:** Never reached. The board check happens entirely in preRun: the schedule rule runs agency_tools.board.sweep there, the two rules a stage run's end reaches queue it (scheduled_tasks.run_async), and each ends in predicate.always_stop, so no LLM run is ever queued for it.
**Success:** Every rule that names this template stops in preRun every time; if this text ever reaches a model, that rule's preRun has been broken.

---

The board check ran in preRun and stopped. There is nothing to do. End the run.
