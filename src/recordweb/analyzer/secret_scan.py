"""Last-gate secret scan for generated/exported script files.

Findings never include the matched values themselves (only kind + line),
so a blocked download response is safe to show/log. High-confidence
secrets (password literals, checksum-valid Thai IDs) are "blocking";
emails and Thai phone numbers are warnings surfaced via a header.
"""
import re

BLOCKING_KINDS = {"password_literal", "thai_id_valid"}

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_PHONE_RE = re.compile(r"\b0\d{9}\b")
_DIGITS13_RE = re.compile(r"\d{13}")
_PASSWORD_WORD_RE = re.compile(r"(?i)password|passwd|\bpwd\b")
_QUOTED_RE = re.compile(r"""(['\"])(.+?)\1""")


def _thai_checksum_valid(digits: str) -> bool:
    if len(digits) != 13 or not digits.isdigit():
        return False
    total = sum(int(ch) * (13 - i) for i, ch in enumerate(digits[:12]))
    return (11 - (total % 11)) % 10 == int(digits[12])


def scan_secrets(text) -> list[dict]:
    """Scan script text; returns findings [{kind, line, severity}]."""
    findings: list[dict] = []
    if not text:
        return findings
    seen: set[tuple[str, int]] = set()

    def _add(kind: str, lineno: int, severity: str) -> None:
        key = (kind, lineno)
        if key in seen:
            return
        seen.add(key)
        findings.append({"kind": kind, "line": lineno, "severity": severity})

    for lineno, line in enumerate(str(text).splitlines(), 1):
        if _PASSWORD_WORD_RE.search(line):
            for m in _QUOTED_RE.finditer(line):
                val = m.group(2)
                v = val.strip()
                # UI labels naming the field itself ("Password", "รหัสผ่าน")
                # and CSS selectors mentioning it are not credential values.
                if v.lower() in ("password", "passwd", "pwd", "pass", "รหัสผ่าน"):
                    continue
                if v.lower() in ("visible", "hidden", "attached", "detached"):
                    continue  # Playwright state literals, not credentials
                if v.lower() in ("enter", "tab", "escape", "backspace", "delete",
                                  "arrowdown", "arrowup", "arrowleft", "arrowright",
                                  "home", "end", "pageup", "pagedown"):
                    continue  # Playwright key names, not credentials
                if v.startswith(("#", ".", "[")) or re.search(r"[\s>+~\[]", v):
                    continue
                # Only value-position literals count (assignment, dict value,
                # call argument) — a quoted string elsewhere on a line that
                # merely mentions "password" (e.g. in a selector) is not a
                # credential value.
                prefix = line[:m.start()].rstrip()
                if not (prefix.endswith(("=", "(", ",", ":"))
                        or re.search(r"(?i)(password|passwd|pwd)[\w'\"]*\s*[:=]\s*$", prefix)):
                    continue
                if len(val) >= 4 and "os.environ" not in val and "RW_" not in val:
                    _add("password_literal", lineno, "blocking")
                    break
        for m in _DIGITS13_RE.finditer(line):
            if _thai_checksum_valid(m.group(0)):
                # A bare 13-digit run passes the Thai checksum ~10% of the
                # time by chance (telemetry ids, tokens), so only block when
                # the surrounding context looks like an ID field; otherwise
                # downgrade to a warning.
                ctx = line[max(0, m.start() - 80): m.end() + 80]
                sev = "blocking" if re.search(
                    r"(?i)thai|passport|national|id_card|เลขบัตร|บัตรประชาชน|#id\b|\"id\"|'id'|\bid\s*[:=]",
                    ctx) else "warn"
                _add("thai_id_valid", lineno, sev)
        if _EMAIL_RE.search(line):
            _add("email", lineno, "warn")
        if _PHONE_RE.search(line):
            _add("phone_thai", lineno, "warn")
    return findings


def blocking_findings(text) -> list[dict]:
    return [f for f in scan_secrets(text) if f["severity"] == "blocking"]
