from filewize.contracts import Pa40Draft, Pa40TaxYear


def whole_dollars(cents: int) -> int:
    return (cents + 50) // 100


def wage_only_draft(
    tax_year: Pa40TaxYear, wages_cents: int | None, withholding_cents: int | None
) -> Pa40Draft:
    draft = Pa40Draft(
        rule_version=f"pa40-{tax_year}-wages-v1",
        tax_year=tax_year,
        wages_cents=wages_cents,
        withholding_cents=withholding_cents,
    )
    if wages_cents is None or withholding_cents is None:
        return draft

    # The supported PA-40 years use whole dollars and a 3.07% rate for this scenario.
    tax_dollars = (whole_dollars(wages_cents) * 307 + 5_000) // 10_000
    withheld_dollars = whole_dollars(withholding_cents)
    difference = withheld_dollars - tax_dollars
    return draft.model_copy(
        update={
            "total_withheld_cents": withheld_dollars * 100,
            "tax_liability_cents": tax_dollars * 100,
            "refund_cents": max(0, difference) * 100,
            "balance_due_cents": max(0, -difference) * 100,
        }
    )
