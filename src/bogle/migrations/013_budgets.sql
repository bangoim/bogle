-- 013_budgets: monthly budget per category group (issue #119).
--
-- A group has at most one limit, the current one: changing it counts for the
-- running month as it stands, with no history and nothing recalculated. A group
-- without a row is out of the budget and never alerts.
--
-- ``budget_alerts`` records which band (80: near the limit; 100: over it) of
-- which month ``bogle check`` already reported for a group, so each band is
-- reported once per group and month. Reporting 100 records 80 as well.

CREATE TABLE spending.budgets (
    group_id      BIGINT PRIMARY KEY REFERENCES spending.category_groups (id) ON DELETE CASCADE,
    monthly_limit NUMERIC(14, 2) NOT NULL CHECK (monthly_limit > 0),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE spending.budget_alerts (
    group_id BIGINT NOT NULL REFERENCES spending.category_groups (id) ON DELETE CASCADE,
    month    DATE NOT NULL CHECK (extract(day FROM month) = 1),
    band     SMALLINT NOT NULL CHECK (band IN (80, 100)),
    sent_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (group_id, month, band)
);
