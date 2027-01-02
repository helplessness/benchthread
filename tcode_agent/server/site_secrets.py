"""Private at-rest keys supplied by the deployment, outside the database."""
import base64
import os
from pathlib import Path
import stat

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def cipher(variable):
    try:
        path = Path(os.environ[variable])
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_size > 256
                    or (os.name == "posix" and stat.S_IMODE(info.st_mode) & 0o077)):
                raise ValueError
            key = base64.b64decode(stream.read(257).strip(), validate=True)
        if len(key) != 32:
            raise ValueError
        return AESGCM(key)
    except (KeyError, ValueError, OSError):
        raise ValueError("请管理员配置可读取的私有绑定加密密钥文件") from None
