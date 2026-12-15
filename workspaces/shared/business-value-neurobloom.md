# Business Value for NeuroBloom issues

This guide turns the Business Value levels in [`estimation.md`](estimation.md#business-value) into rules for NeuroBloom's board (neurobloom-lilly project 2). Each project has its own guide; Winston's is [`business-value-winston.md`](business-value-winston.md). NeuroBloom's levels come from its co-founder's priorities: the owner, 2026-12-14, on NeuroBloom's Business Value levels: "those levels should be dictated by the guidelines that [the co-founder] provided." Those guidelines are his priority list of 2026-11-10, "NeuroBloom app issue priorities", which scores each issue and sorts it into a tier. This guide repeats his score and his tiers as he wrote them and adds no criterion of its own. The level definitions themselves (Critical, High, Medium, Low, None) and how Business Value combines with Velocity into a priority live in `estimation.md`.

## Who rates, and who decides

Product owns Business Value (`estimation.md`). For NeuroBloom, Product is the owner and the co-founder.

When an issue arrives on the board, the agent that triages it proposes a level and writes the reason into the issue. That level is a proposal. The owner or the co-founder sets the final level by changing the board's Business Value field, and that level stands:

- A card whose Business Value field already holds a level keeps it. The triage agent writes its section for that level and never changes the field.
- The triage tool refuses a level that differs from the one on the board.
- A `## Business value` section that a person wrote into the issue stays as written.

### Critical is set by a person

Critical is the level above High, for work that jumps the queue. The owner, 2026-12-14: "we need a new one, though - critical - which we use for when we need something to jump the queue because a customer asked for it, systems are down, or whatever."

- Critical is the one exception to Product alone setting Business Value: the owner or the co-founder sets it, and the engineering lead may set it for an outage or a customer's ask and tells the owner after. Every other level is Product's alone to set, as above.
- Triage never proposes it, however urgent the issue's own text says it is: the highest level triage proposes is High.
- A card that reaches triage already Critical stays Critical. The triage agent writes its section for Critical, says who is affected and what the wait costs, and names the 2026-12-14 statement as its source.
- A Critical card goes first in every stage and skips none of them (`estimation.md`, "Critical").

## The section every issue gets

Triage adds this section to the end of the issue body:

```markdown
## Business value

**Level: High** (proposed at triage; the owner sets the final level on the board)

Who is affected, and what it costs if the issue waits. Two or three sentences,
in plain words a non-engineer can judge: survivors, caregivers or clinicians,
how bad it is for them today, and who raised it. Then the score and the tier
it gives. A Tier 0 issue has no score: name what it blocks from shipping.

Rests on: the co-founder's priority list of 2026-11-10 (the tier), and the owner, 2026-11-16: "[the co-founder]'s priorities are effectively Business Value."
```

Write the cost from the issue's own evidence. When the issue does not say who raised it, score no evidence points and say so.

## From tier to level

NeuroBloom is the clinical app for stroke survivors, their caregivers and their clinicians, with pilot users in the app.

The owner, 2026-11-16: "[the co-founder]'s priorities are effectively Business Value." The priority list sorts issues into tiers, and the board's Tier field holds them. The same day the engineering lead mapped tiers to levels, and new issues use the same map:

| Tier | The list's name for it | Business Value |
|---|---|---|
| 0 | Unblock shipping | High |
| 1 | Survivor trust and broken basics | High |
| 2 | Survivor understanding and motivation | Medium |
| 3 | Clinician workflow for pilot clinicians | Medium |
| 4 | Big bets to start now | Medium |
| E | Engineering items with real user impact | Medium |
| 5 | Later features | Low |
| internal | Not ranked by the list: no user impact during the pilots | None |

## Placing a new issue in a tier

The list's own method, in its words: "Work top to bottom. Fix what a pilot survivor hits this month first, then clinician friction, then the bigger goal and garden features. Behind-the-scenes engineering goes in its own short list."

**Score.** Each user-facing issue gets a score out of 11: **who it helps × how bad it is today + evidence**. An issue that helps survivors and clinicians equally takes the survivor weight.

| Factor | Points |
|---|---|
| Who it helps most | Survivor 3, clinician 2, caregiver 1 |
| How bad it is today | 3 = wrong, frightening, missing data or blocks a task; 2 = daily confusion or friction; 1 = polish |
| Evidence | +1 if raised by someone outside the team (pilot clinician, survivor, caregiver, usability panel); +1 if raised in two or more calls |

**Tiers.** The score sets the order, then the list's two rules move items:

1. **Readiness.** Anything that first needs a spec change and new backend operations goes to Tier 4 or 5, even with a high score.
2. **Size.** Within a tier, smaller items go first, so pilot users see fixes sooner. This orders work inside a tier; it does not change the level.

**Horizon.** A fix a pilot user will see in the next four to six weeks beats a bigger feature that first needs a spec change, backend work and app work.

**Tier 0** is not scored: it holds what blocks shipping, because nothing reaches pilot users while it stands.

## The tiers, with the list's own examples

### High

- **Tier 0: unblock shipping.** Red scheduled builds and what sits on the pilot gate.
  - neurobloom-app#463: the nightly build of development fails, and every pull request inherits the red check.
  - openspec_neuro#197: the consent record states the wrong capacity value for self-consent.
- **Tier 1: survivor trust and broken basics.** What a pilot survivor hits first: a frightening or false message, missing data, a screen they cannot read, or an exercise that does not count.
  - neurobloom-app#475: home shows today's prescribed exercises twice, unmarked (score 11).
  - neurobloom-app#448: the lock screen says "Nothing has changed while you were away" (score 9).
  - neurobloom-backend#455: a failed weekly-report update stops health syncing for about five weeks (score 9).
  - neurobloom-app#465: sign-up with an unrecognised time zone is a dead end (score 9).
- **The gate before depression screening opens to survivors.** The list: neurobloom-backend#376 (a positive screen nobody acknowledges escalates nowhere) "must be done" first. The engineering lead rated this gate High with the map on 2026-11-16.

### Medium

- **Tier 2: survivor understanding and motivation.** neurobloom-app#491: say that the exercise streak counts days, and what keeps it.
- **Tier 3: clinician workflow for pilot clinicians.** neurobloom-app#470: a browser build of the clinician app, for prescribing from a laptop.
- **Tier 4: big bets to start now.** A high score that first needs spec, backend and app work. openspec_neuro#245: a survivor harvests bloomed plants and the garden keeps growing.
- **E: engineering items with real user impact.** neurobloom-backend#536: account deletion removes the stored files before the database row, so a rollback leaves the account without them.

### Low

- **Tier 5: later features.** Large, or waiting on something else. openspec_neuro#235: text survivors their daily reminder when they opt in.

### None

- **internal.** What the list leaves unranked because it "has no user impact during the pilots": research-export rules, proxy consent, admin retries, test flakiness and CI gate changes such as neurobloom-app#447.

Velocity still counts for None and Low work: a tooling fix that unblocks every run scores well on the grid in `estimation.md`.

## When an issue fits two tiers

The list's rules decide, in its order: the score first, then readiness (needs spec and backend first: Tier 4 or 5). When you still cannot tell which of two levels fits, name both in the section and say what would decide it. The owner or the co-founder settles it on the board.
