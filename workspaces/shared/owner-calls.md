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
- **copy:** new or changed words that families or staff read;
- **clinical judgment;**
- **policy:** what the practice or product promises, allows or refuses.

If the work needs one of these calls and the issue doesn't already settle it,
whoever reaches it (Patch while planning, Scarlett while reviewing) blocks the
card with `board_block`. The reason is **one plain-language question with a
recommendation**, such as "Should a late cancel bill the full fee? I recommend
yes, matching the no-show rule." It is never "review this plan". When an
owner ruling or the issue already answers the question, follow that answer and
don't ask again.

Anything else is decided by the agents and the gates.
