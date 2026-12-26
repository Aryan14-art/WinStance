## Summary
Describe what this PR changes and why.

## Checklist
- [ ] Ran `.\.venv\Scripts\python.exe -m unittest discover -s tests -v` and all tests pass
- [ ] Verified changes work without admin rights and never touch `%LOCALAPPDATA%\WinStance` during tests
- [ ] Checked Dark, Light, and High Contrast themes (if UI changed)
- [ ] Privacy contract respected (no window titles, URLs, keystrokes, or network calls)
- [ ] No database files, logs, or personal paths included in git diff
