#!/usr/bin/env python3
"""重置管理员密码"""

import secrets
import sys
from pathlib import Path

# 执行的是 scripts/ 下的脚本，但 app 包位于其上一级 backend/ 目录。
# 不能加脚本自身所在目录，否则按文档 `cd backend && python scripts/...` 执行会 ImportError。
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))


def main(username: str = "admin") -> int:
    """重置一个管理员的密码并返回进程退出码；不把异常误报为成功。"""
    from app.core.database import SessionLocal
    from app.core.security import hash_password
    from app.models.user import User

    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.username == username).first()
        if not admin:
            print("未找到管理员用户")
            return 1

        new_password = secrets.token_urlsafe(12)
        admin.hashed_password = hash_password(new_password)
        admin.must_change_password = True
        admin.failed_login_count = 0
        admin.locked_until = None
        admin.revoke_all_tokens()
        db.commit()
        print(f"管理员密码已重置，临时密码: {new_password}")
        print("首次登录后将强制要求修改密码")
        return 0
    except Exception as e:
        print(f"重置密码错误: {e}")
        db.rollback()
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
