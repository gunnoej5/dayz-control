# Operator approval tokens (D4)

Provisioning needs `"authorization_mode": "local_token"` in config/provisioning.json. In `disabled` mode the engine refuses all jobs and the CLI mints nothing.

Mint a token on the host for the plan digest shown in the preview:

    python3 -m jobs mint-approval --plan-digest <64-hex plan digest>

Options: `--state-root DIR` (default `state/jobs`, or $DAYZ_JOBS_STATE_DIR), `--config FILE`.

The token is printed once, expires after 10 minutes, is bound to that plan digest and is consumed exactly once when a job passes validation. Only its sha256 is stored (state root, mode 0700). A failed or cancelled job needs a new token to retry.
