# Live e2e scripts (not run in CI)

These drive the real target system through the local RecordWeb server
(`http://127.0.0.1:8765`). They create real test data — run only against
dev/test environments.

Prerequisites: server running (`recordweb serve`), dependencies installed.

```powershell
$env:RW_MAKER_PASSWORD = "<maker/checker password>"   # required, never commit secrets
python e2e/e2e_new_session.py                          # fresh session: create -> submit -> approve
python e2e/e2e_continue_finish.py                      # continue saved session: finish submit + approve
python e2e/e2e_replay_check.py <run_id>                # rerun one exported script via API
```

Optional env: `RW_MAKER_USER`, `RW_CHECKER_USER`, `RW_E2E_RUN_ID`.
