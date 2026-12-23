## Summary

<!-- What does this PR change and why? -->

## Validation

- [ ] `uv run pytest -q`
- [ ] `uv run isolcua-mcp --version`
- [ ] `uv build` (when packaging/metadata changed)
- [ ] Manual check (if UI or rendering changed): describe environment and result

## Checklist

- [ ] No local absolute paths, usernames, emails, private relay/config names, tokens, logs, screenshots, or `.runtime/` artifacts are committed.
- [ ] Third-party attribution updated if borrowing/adapting new code (`third_party/` and `THIRD_PARTY_NOTICES.md`).
- [ ] Public-facing names remain consistent (`IsolCUA`, `isolcua-mcp`, MCP server `isolcua`).
- [ ] MCP tools/config are kept project-local; no global deployment steps were added.
- [ ] Docs / README updated when behavior, configuration, or tool schema changed.
