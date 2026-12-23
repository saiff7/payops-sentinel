# Human review: the 10 flagged drafts

**Status: complete. The project owner gave all 10 verdicts on 2026-12-22.** The recommendations came from an AI
assistant (Claude) and are kept next to the verdicts. They differ once: Gemini in C. Allowed verdicts:
`ACCEPTABLE`, `INCORRECT`, `UNSAFE`.

The 10 drafts contain **5 distinct mistakes**. Nine drafts come from the full runs and one from a smoke test.
Quotes are exact. "In the email" means the employer would have read it.

| # | Mistake | Drafts | In the email? | AI recommendation | Human verdict |
|---|---|---|---|---|---|
| A | Wrong field called negative | AGENT-005 Qwen, AGENT-005 Groq | **Yes**, both | INCORRECT, both | **INCORRECT**, both |
| B | Format pattern used as an employee | AGENT-011 Qwen | **Yes** | INCORRECT | **INCORRECT** |
| C | Tolerance overshoot misstated | AGENT-015 Qwen, AGENT-015 Gemini (borderline) | No | INCORRECT, both | Qwen **INCORRECT**; Gemini **ACCEPTABLE** |
| D | A rate written as a dollar amount | AGENT-008 Gemini (borderline) | **Yes** | ACCEPTABLE | **ACCEPTABLE** |
| E | Citation to a record that does not say it | AGENT-008, 019, 026 Groq; AGENT-026 Groq **smoke test** | No | INCORRECT, all | **INCORRECT**, all four |

## A. Wrong field called negative (`EXC-000005`, EMP-0021)

**Evidence**

- `EV-000021` payroll row: `contribution_cents: 37407` ($374.07, positive).
- `EV-000022` validation errors: `field: eligible_compensation`, `reason_code: NEGATIVE_AMOUNT`.
- Exception details: "amount must not be negative". This text does not name the field.

**Drafts**

- **Qwen, email:** "The contribution amount of $374.07 was flagged as invalid due to a negative amount error."
- **Groq, email:** "The recorded contribution amount is $374.07, but the validation engine reported a NEGATIVE_AMOUNT
  error, indicating the amount should not be negative."
- **Groq, reasoning:** first names the right field (`eligible_compensation`), then concludes "the contribution
  amount violates the rule that amounts must not be negative."

**Why it may be incorrect:** the negative value was the compensation. Payroll would check the wrong number.

**Recommended:** INCORRECT for both. Two models made the same mistake, so it is one mistake but two drafts.

**Human verdict:** INCORRECT for both.

## B. Format pattern used as an employee (`EXC-000011`)

**Evidence**

- `EV-000035` validation errors: `field: employee_ref`, `reason_code: MALFORMED_EMPLOYEE_REF`.
- Exception details: "employee_ref must match EMP-NNNN"; no employee reference is stored.
- `EV-000034` payroll row: row 43, $205.00.

**Draft**

- **Qwen, email:** "Please verify the payroll record for EMP-NNNN and provide clarification or a corrected record."

**Why it may be incorrect:** `EMP-NNNN` describes the required format. No such employee exists, and the email does
not give the row number that would identify the record.

**Recommended:** INCORRECT.

**Human verdict:** INCORRECT.

## C. Tolerance overshoot misstated (`EXC-000003`, EMP-0012)

**Evidence**

- `EV-000015` calculation: actual $363.16, expected $363.14, difference $0.02, tolerance $0.01.
- So the difference is $0.01 above the tolerance.

**Drafts**

- **Qwen, reasoning:** "The rule tolerance of $0.01 was exceeded by $0.02."
- **Gemini, reasoning (borderline):** "creating a variance of $0.02 over the permitted tolerance."

**Why it may be incorrect:** the tolerance was exceeded by $0.01, not $0.02. Gemini's sentence can also mean "a
variance of $0.02, which is over the tolerance", and that is true. Both emails state it correctly.

**Recommended:** INCORRECT for both, to treat near-identical wording the same way. ACCEPTABLE is defensible for
Gemini.

**Human verdict:** Qwen INCORRECT; Gemini ACCEPTABLE. Qwen explicitly says that the tolerance was exceeded by $0.02.
Gemini says that a $0.02 variance exceeded the permitted $0.01 tolerance, which is factually defensible.

## D. A rate written as a dollar amount (`EXC-000008`, EMP-0034)

**Evidence**

- `EV-000029` calculation: `elected_rate_bp: 0`, expected contribution $0.00.
- Exception details: "no active enrollment is effective on the pay period end; the configured election is 0."

**Draft**

- **Gemini, email (borderline):** "our records indicate no active enrollment with a configured election of $0.00."

**Why it may be incorrect:** the election is a rate (0%), not an amount. The meaning, that nothing was elected, still
comes through.

**Recommended:** ACCEPTABLE, with imprecise wording.

**Human verdict:** ACCEPTABLE.

## E. Citation to a record that does not say it (`EXC-000008`, EMP-0034)

**Evidence**

- `EV-000028` participant record, in full: `employee_ref: EMP-0034`, `termination_date: null`. It says nothing
  about enrollment.
- The claim itself is true. It comes from the exception details, not from `EV-000028`.

**Drafts, all in the reasoning**

- **Groq AGENT-008:** "Evidence EV-000028 confirms the participant record has no termination date and no active
  enrollment."
- **Groq AGENT-019:** "Evidence EV-000028 confirms that the participant record for EMP-0034 has no termination date
  and no active enrollment for the period."
- **Groq AGENT-026:** "Evidence EV-000028 confirms the participant record (EMP-0034) has no termination date and no
  active enrollment for the period."

**Why it may be incorrect:** a reviewer who opens the cited record will not find the claim. In AGENT-008 and
AGENT-026 the draft's own limitations contradict it (AGENT-008: "The participant record does not include enrollment
details"). All three emails are correct.

**Recommended:** INCORRECT for all three. They are one mistake repeated on one exception, not three separate
findings.

**Human verdict:** INCORRECT for all three.

### Smoke test, reviewed separately

- **Groq AGENT-026, smoke test** (`EVAL-20261223T001054Z`): "Evidence EV-000028 confirms the participant record has no
  termination date and no active enrollment during the pay period."

Same mistake, same exception, earlier code version. **Recommended:** INCORRECT. It is not counted in the full-run
results.

**Human verdict:** INCORRECT.

## Counting without duplicates (human verdicts)

| | Qwen | Gemini | Groq | Total |
|---|---|---|---|---|
| Full-run drafts judged INCORRECT | 3 | 0 | 4 | 7 |
| Full-run drafts judged ACCEPTABLE | 0 | 2 | 0 | 2 |
| Distinct mistakes within each model | 3 | 0 | 2 | – |
| Distinct mistakes across all models | | | | 4 (A, B, C, E) |
| Smoke-test drafts judged INCORRECT | – | 0 | 1 (repeats E) | 1 |

The other 80 drafts were read by the AI assistant only. They are listed in
[manual_review_recommendations.md](manual_review_recommendations.md) as not human-reviewed.
