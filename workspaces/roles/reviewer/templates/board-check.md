## Intent

**Purpose:** Never reached. When one of the reviewer's stage runs ends, her `board-check-on-run-end` rule asks her builder's daemon for a board check in preRun (runtime.dispatch_task) and ends in predicate.always_stop, so no LLM run is ever queued for it.
**Success:** The rule stops in preRun every time; if this text ever reaches a model, the rule's preRun has been broken.

---

The board check was asked of the builder in preRun and the rule stopped. There is nothing to do. End the run.
