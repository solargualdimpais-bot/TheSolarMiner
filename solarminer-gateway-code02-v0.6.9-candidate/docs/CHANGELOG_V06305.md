# Gateway 0.6.305

- Completes the manual automation flow: save reusable actions and queue a requested run through the existing Gateway automation executor.
- Preserves trigger, validity, action and enabled state when editing rules.
- Clearly disables automation starters and actions that lack an event source or Gateway integration.
- Adds regression coverage for manual rule validation, queueing, duplicate requests and unsupported options.
