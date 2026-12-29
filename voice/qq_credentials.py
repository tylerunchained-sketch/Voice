"""DPAPI storage for a single QQ bot and its verified private-chat peer."""
from dataclasses import dataclass, field
import json
from pathlib import Path
import re


@dataclass(frozen=True, slots=True)
class Bot:
    app_id: str
    secret: str = field(repr=False)

    def __post_init__(self):
        if not isinstance(self.app_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", self.app_id):
            raise ValueError("请输入机器人数字 AppID，不是 QQ 号。")
        if not isinstance(self.secret, str) or not re.fullmatch(r"[!-~]{1,512}", self.secret):
            raise ValueError("请检查 AppSecret，不能留空或包含空格。")


def _entropy(app_id, open_id):
    if not isinstance(app_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", app_id):
        raise ValueError("机器人 AppID 格式有误。")
    if not isinstance(open_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", open_id):
        raise ValueError("未取得有效的 QQ 单聊 OpenID，请重新绑定。")
    return f"Voice/QQ/v1/{app_id}/{open_id}".encode("ascii")


@dataclass(frozen=True, slots=True)
class Binding:
    bot: Bot
    open_id: str

    def __post_init__(self):
        _entropy(self.bot.app_id, self.open_id)


def local_path(path):
    """Check the drive before any filesystem probe could contact a network share."""
    import win32file

    file = Path(path)
    if (not file.is_absolute() or not re.fullmatch("[A-Za-z]:", file.drive)
            or ":" in str(file)[2:] or win32file.GetDriveType(file.anchor) not in (2, 3)):
        raise ValueError("QQ 凭据需要本机磁盘的绝对路径。")
    return file


def read_secret(path: str, app_id: str, open_id: str) -> str:
    """Never fall back to plaintext, another identity or an environment variable."""
    entropy = _entropy(app_id, open_id)
    try:
        import win32crypt

        with local_path(path).open("rb") as stream:
            blob = stream.read(16385)
        if not 0 < len(blob) <= 16384:
            raise ValueError
        _, data = win32crypt.CryptUnprotectData(blob, entropy, None, None, 1)
        app, user, secret = json.loads(data)
        if (app, user) != (app_id, open_id):
            raise ValueError
        return Bot(app, secret).secret
    except Exception:
        raise ValueError("无法读取 QQ 凭据，请核对本机路径、Windows 账户、机器人和本人绑定，或重新扫码。") from None


def write_secret(path: Path, binding: Binding):
    """Create exclusively. A failed rebind must never overwrite an older reference."""
    created = False
    try:
        import win32crypt

        file = local_path(path)
        bot = binding.bot
        entropy = _entropy(bot.app_id, binding.open_id)
        data = json.dumps([bot.app_id, binding.open_id, bot.secret]).encode("utf-8")
        # CRYPTPROTECT_UI_FORBIDDEN, current user only.
        blob = win32crypt.CryptProtectData(data, "Voice QQ", entropy, None, None, 1)
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("xb") as stream:
            created = True
            stream.write(blob)
        if read_secret(str(file), bot.app_id, binding.open_id) != bot.secret:
            raise ValueError
    except Exception:
        if created:
            file.unlink(missing_ok=True)
        raise ValueError("QQ 凭据未能加密保存，请检查 Windows 账户和本机目录写入权限后重试。") from None
