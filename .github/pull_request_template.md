## Summary / 变更摘要

<!-- What changed and why? 简述改动内容与动机。 -->

## Verification / 测试验证

```bash
TZ=UTC PYTHONPATH=src python3 -m unittest discover -s tests
TZ=Asia/Shanghai PYTHONPATH=src python3 -m unittest discover -s tests
```

## Checklist / 提交前检查

- [ ] **Zero third-party runtime dependencies**: uses Python 3.11+ standard library and `git` CLI only; no runtime model API calls.
- [ ] **Tests pass across time zones**: full `unittest` suite passes under both `TZ=UTC` and `TZ=Asia/Shanghai`.
- [ ] **Docs synced**: `PYTHONPATH=src python3 -m unittest tests/test_docs_commands.py` passes; updated `docs/guide.md`, `docs/guide.zh-CN.md`, `docs/api.md`, and `CHANGELOG.md` where applicable.
- [ ] **Web Console guardrails** (if touching `src/agent_taskboard/web/`): `test_web_theme.py` and `test_web_locales.py` pass (no CDN URLs, no gradients/monospace, `en.json`/`zh.json` keys complete).
- [ ] **Safety invariants preserved**: no auto-push (never `git push --force` or `git reset --hard`), read-only commands never mutate worktrees or acquire git index locks (`GIT_OPTIONAL_LOCKS=0`), and `atb serve` write endpoints remain CSRF-protected and loopback-only.
