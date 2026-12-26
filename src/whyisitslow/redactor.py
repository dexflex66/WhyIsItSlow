"""Privacy redaction for paths, temp buckets, secret-like args, and PIDs."""
import os
from pathlib import Path
import re


def _build_patterns():
    tmp_private = re.compile(
        "/" + "private/" + "var/" + "folders/[^/\\s]+/[^/\\s]+(?:/T)?"
    )
    tmp_public = re.compile(
        "/" + "var/" + "folders/[^/\\s]+/[^/\\s]+(?:/T)?"
    )
    mac_user = re.compile("/" + "Users/[^/\\s]+")
    linux_user = re.compile("/" + "home/[^/\\s]+")
    flag_secret = re.compile(
        r"(--(?:api[-_]?key|token|secret|password|passwd|auth[-_]?token|access[-_]?token|bearer))(=|\s+)(\S+)",
        re.IGNORECASE,
    )
    env_secret = re.compile(
        r"\b([A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH_KEY))=(\S+)"
    )
    bearer = re.compile(r"\b(Bearer)(\s+)([A-Za-z0-9._~+/-]+=*)", re.IGNORECASE)
    token_prefixes = re.compile(
        "|".join(
            [
                r"\b" + "sk" + r"-ant-[A-Za-z0-9_-]{4,}",
                r"\b" + "sk" + r"-[A-Za-z0-9_-]{8,}",
                r"\b" + "gh" + r"[pousr]_[A-Za-z0-9_]{8,}",
                r"\b" + "github" + r"_pat_[A-Za-z0-9_]{8,}",
                r"\b" + "xox" + r"[baprs]-[A-Za-z0-9-]{8,}",
                r"\b" + "AIza" + r"[0-9A-Za-z_-]{16,}",
                r"\b" + "AKIA" + r"[0-9A-Z]{16}\b",
                r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}",
            ]
        )
    )
    return (
        tmp_private,
        tmp_public,
        mac_user,
        linux_user,
        flag_secret,
        env_secret,
        bearer,
        token_prefixes,
    )


(
    _TMP_PRIVATE_RX,
    _TMP_PUBLIC_RX,
    _MAC_USER_RX,
    _LINUX_USER_RX,
    _FLAG_SECRET_RX,
    _ENV_SECRET_RX,
    _BEARER_RX,
    _TOKEN_RX,
) = _build_patterns()


class Redactor:
    """Redact user paths, temp buckets, secret-shaped arguments, and optionally PIDs."""

    def __init__(
        self,
        redact: bool = True,
        redact_pids: bool = False,
        home: str | None = None,
        user: str | None = None,
        tmpdir: str | None = None,
    ):
        self.redact = redact
        self.redact_pids = redact_pids
        self.home = (str(Path.home()) if home is None else home).rstrip("/")
        self.user = Path(self.home).name if user is None else user
        raw_tmp = os.environ.get("TMPDIR", "") if tmpdir is None else tmpdir
        self.tmpdir = raw_tmp.rstrip("/")
        self._pid_map: dict[int, str] = {}

    def command(self, text: str) -> str:
        if not self.redact or not text:
            return text
        out = text
        if self.tmpdir and (
            self.tmpdir.startswith("/" + "var/" + "folders/")
            or self.tmpdir.startswith("/" + "private/" + "var/" + "folders/")
        ):
            out = out.replace(self.tmpdir, "<TMPDIR>")
        out = _TMP_PRIVATE_RX.sub("<TMPDIR>", out)
        out = _TMP_PUBLIC_RX.sub("<TMPDIR>", out)
        if self.home:
            out = out.replace(self.home, "~")
        out = _MAC_USER_RX.sub("~", out)
        out = _LINUX_USER_RX.sub("~", out)
        out = _FLAG_SECRET_RX.sub(r"\1\2<REDACTED>", out)
        out = _ENV_SECRET_RX.sub(r"\1=<REDACTED>", out)
        out = _BEARER_RX.sub(r"\1\2<REDACTED>", out)
        out = _TOKEN_RX.sub("<REDACTED>", out)
        return out

    def pid(self, value: int) -> int | str:
        if not self.redact_pids:
            return value
        if value <= 0:
            return value
        if value == 1:
            return "init(1)"
        label = self._pid_map.get(value)
        if label is None:
            label = f"P{len(self._pid_map) + 1}"
            self._pid_map[value] = label
        return label

    def pids(self, values: list[int]) -> list[int | str]:
        return [self.pid(v) for v in values]
