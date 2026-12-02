# Weekly reset grant: observations and an open prediction

Notes on how claude.ai's limit-reset grants behave across plan changes. The
numbers come from aswap's own `weekly_anchors.json` history (`resetsHeld`,
`resetsUsed`); nothing here is documented by Anthropic.

## Unproven prediction (recorded 2026-12-01)

Observed 2026-11-30/12-01 across six accounts: the Weekly reset grant (one
promo, fixed expiry) is one per account, capped at 1. Accounts that spent it
before lapsing showed 0 after buying back on 5x; one such account showed 1 after
upgrading to 20x; accounts that still held one kept exactly 1 through an
upgrade.

Prediction: a 20x purchase/upgrade during the promo tops the grant back up to
1; a 5x purchase does not.

**Unconfirmed.** The next natural 20x purchase of an account showing 0
confirms or breaks it. Nobody should buy anything to test it.

`aswap reset` (no account) lists every account's 7d and Fable counts, so the
check is one command before and after such a purchase.
