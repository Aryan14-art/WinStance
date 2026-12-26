# Security & Privacy Policy

## Privacy Guarantees

WinStance is designed to operate **100% offline and locally**:

- **Zero network calls**: WinStance never phones home, uploads analytics, or contacts external servers.
- **Zero content capture**: Usage tracking records only executable filenames (e.g., `brave.exe`, `Code.exe`) and active vs. confirmed video durations. Window titles, page URLs, keystrokes, and gamepad inputs are never logged.
- **Read-only Storage Advisor**: Storage Advisor never performs destructive file deletions or moves. Shortcut links, NTFS junctions, browser credential/history databases, and WinStance's own data directories are excluded by design.

## Supported Versions

| Version | Supported |
| ------- | --------- |
| v1.0.x  | Yes       |
| < v1.0  | No        |

## Reporting a Vulnerability

If you discover a security or safety issue (such as unsafe path handling, Explorer launch injection, or privilege escalation):

1. **Do not** open a public issue with exploit details.
2. Open a private GitHub Security Advisory via the repository's **Security -> Advisories** tab, including reproduction steps and affected commit/version.
3. We will review reports promptly and coordinate a fix before public disclosure.
