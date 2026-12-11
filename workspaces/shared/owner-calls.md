# Owner calls: when a card stops for the owner

The engineering board runs without the owner. A plan Scarlett approves goes
straight to Ready for Development, and a split goes straight to its sub-issues.
The owner can't add much to an engineering plan, so a gate on him only adds delay.

`board_block` still stops a card when information is missing or a failure needs
a person to look at it. Beyond those, a card waits for an owner *decision* in
exactly two cases.

## 1. A likely finding still open at the round cap

After two plan-review rounds, a finding still unfixed stops the card only when
it is rated "likely" or "very likely". The rating and the rule are in
[likelihood.md](likelihood.md). Anything rated lower goes ahead as a build note.

## 2. A call only the owner can make

These are the owner-only calls:

- **money:** billing, charges, refunds, credits, prices;
- **legal and regulatory:** anything that needs counsel or a regulator's read
  (for example, whether a feature is a medical device, or a biometrics law);
- **settings and access:** repository settings, rulesets, permissions, keys;
- **practice policy:** what a practice charges, promises or refuses its
  families (Winston).

Product calls are **not** owner calls: defaults, ranges, layout, what a screen
shows, when something celebrates, and the words families, survivors or staff
read. Neither is a clinical-adjacent default. The owner is not a clinician, and
asking him adds delay without adding judgment (owner, 2026-12-10). Whoever
reaches one decides it:

- Patch decides it while planning, picking the conservative option.
- Patch writes it into the plan as a decision: "Decided: ... because ...".
- Scarlett reviews it like any other part of the plan.

Keep clinical claims out of the product rather than asking for one to be
approved. For example, a default goal is shown as an editable starting point,
never as a prescription. Copy still follows the family-copy rule: no promise
without a path that keeps it. A **new or changed promise** to families (for example, "we reply
within 24 hours") is practice policy, so it stays an owner call even when it
appears in product copy.

If the work needs one of these calls and the issue doesn't already settle it,
whoever reaches it (Patch while planning, Scarlett while reviewing) blocks the
card with `board_block`, waiting on the owner. The reason is **one plain-language
question**, such as "Should a late cancel bill the full fee?", with the
recommendation ("Yes, matching the no-show rule") and what happens on each
answer beside it. It is never "review this plan". When an
owner ruling or the issue already answers the question, follow that answer and
don't ask again.

Anything else is decided by the agents and the gates.
