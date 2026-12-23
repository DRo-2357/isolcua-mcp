# Security Policy

## Supported versions

IsolCUA is under active development. Security fixes target the latest `0.1.x`
source on `main`; older snapshots are not supported.

## Reporting a vulnerability

**Please do not open a public GitHub issue for security problems.**

Use GitHub's private vulnerability reporting (Security → Advisories → Report a
vulnerability) for this repository. Include:

- affected version / commit;
- reproduction steps or a minimal proof of concept;
- impact and any known mitigation;
- whether the issue involves the hidden desktop runtime, the local preview
  server, MCP tool surface, or packaging/dependencies.

Reports are handled on a best-effort basis; please allow time for triage and a
fix before public disclosure.

## Security model and scope

- IsolCUA creates a **hidden Win32 desktop** so AI actions do not touch the
  user's default desktop. A hidden desktop is **not a security sandbox**: the
  worker runs under the same user account, file system, and network.
- The preview server binds to `127.0.0.1` only and uses a random per-session
  token. Do not expose the preview port to untrusted networks and do not paste
  preview URLs/tokens into public issues, logs, or screenshots.
- The monitor window lets the user approve/deny AI control requests and take
  back control at any time. AI control requests are visible in the monitor;
  never bypass the control gate.
- Runtime artifacts (`.runtime/`, worker/monitor logs, screenshots, browser
  profiles) may contain sensitive local data. They are git-ignored and should
  not be attached to reports without redaction.

## Out of scope

- Vulnerabilities in third-party dependencies should be reported upstream;
  please still notify us if they affect IsolCUA's usage (see
  `THIRD_PARTY_NOTICES.md`).
- Attacks that require an already-compromised local user session or
  administrator privileges are generally out of scope.
