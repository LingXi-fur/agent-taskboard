# 审查结论 R14：demo-board T065 `serve --redact` 与 `--host` 警告（#91 修复 4）

主线基线：`origin/main`（`d0fcedf`）

---

分支：`gemini/serve-redact-for-session-rows`（审前提交 `cd5920d` → 审后提交 `cd5920d`）

结论：可合并

验收项：
- ✅ `--redact` 覆盖所有返回会话行的接口：核对 `/api/v1/sessions`（任务模式与 `--observe` 模式），开启后每行 `last_message` 置为 `null` 且顶层返回 `"redacted": true`。
- ✅ `nonlocal_host_warning()` 与 `_allowed_hosts()` 大小写及空白归一化生效。
- ✅ **T064 安全防护零削弱**：逐行核对 T064 引入的全部安全防护均原样保留，`tests/test_serve_security.py` 全部通过。
- ✅ 改动范围与双时区测试：`atb check T065` 通过，`python3 -m unittest discover -s tests` 双时区全部通过。

我追加的 `review:` 提交：无。

变异验证：
- 变异 1：临时改回 `redact=False` → 相关脱敏测试失败；恢复后通过。
- 变异 2：临时回退 T065 前原逻辑 → 主机名校验测试失败；恢复后通过。

返工意见（如有）：无。

CHANGELOG 草稿（建议放入 `### Fixed / 修复` 下）：
- Added `atb serve --redact` for `/api/v1/sessions` and normalized `--host` checks (T065, #91).
