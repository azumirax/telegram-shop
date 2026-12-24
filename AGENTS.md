# Codex engineering rules

Read README.md, HANDOFF.md and SETTINGS.md at the start of every task. Answer the owner in clear Persian. Preserve the distinction between approved requirements, observations and proposals. Current authorization covers documentation and research only. Obtain explicit owner approval for design and implementation before starting those phases.

## Change boundaries

- Deliver one reviewable feature at a time. Inspect the current branch and working tree first. Preserve unrelated work. Keep main stable and use a focused feature branch for implementation.
- Build independently. Keep Telegram and web handlers thin. Share use cases, authorization checks and business rules across both. Isolate provider adapters and persistence. Avoid speculative infrastructure.
- All changeable product behavior belongs in the web panel. Include settings, validation, permissions, history, tests and docs in the same change. Never hardcode operational values in handlers.
- Keep user messages Persian, natural and free of diacritics. Check RTL, mixed addresses and numbers, rich message fallback, button colors, back navigation and stale buttons. Show a realistic preview for approval before finalizing each screen.

## Money and trust

- Use integer monetary units, explicit rial/toman conversion and nanoTON. Document rounding. Record immutable ledger entries and corrections. Enforce database uniqueness and atomic balance, reservation and limit checks across concurrent requests.
- Treat every callback, provider notification and worker retry as repeatable. Verify provider results independently. Persist a unique operation reference before external effects. Reconcile unknown outcomes before retrying or refunding. Never pay twice.
- Recheck permissions and membership server-side on every user action. Continue settling already accepted obligations. Never trust a client-supplied price, role or receipt image as proof of payment.
- Keep credentials, deployment addresses, personal data, OTPs, wallet keys and real receipts out of Git, CI, issues, screenshots and logs. Use synthetic fixtures. Public CI uses standard GitHub-hosted runners, minimal read permissions and no staging access. Never execute untrusted PR code on the bot host.

## Done means verified

1. Record scope, acceptance criteria, risk and rollback. Make migrations backward compatible and test upgrades on disposable data.
2. Run formatting, lint, type checks, unit and integration tests as available. Add regression tests for failures, concurrent clicks, timeouts, permission denial and recovery. Report missing checks honestly.
3. Deploy the reviewed revision only to isolated staging after implementation approval. Verify health, then give the owner the exact Telegram steps and expected outcomes. Fix feedback and repeat. Do not merge to main before owner acceptance. Production is separate.
4. Update HANDOFF.md with revision, tests, unresolved issues and next action. Update the relevant decision document with date, reason and impact. Never claim a deployment or approval without evidence.
