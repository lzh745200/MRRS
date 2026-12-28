#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""旧版备份包「覆盖恢复」命令行工具（仅标准库，Python 3.8+）。

用途：1.19.12–1.19.16 起旧覆盖恢复接口（/system/backup/restore、/upload-restore）
曾被 403 停用，现作为「旧版备份包兼容入口」重新开放（仅超级管理员 + 二次确认密码）。
本工具用于在**界面只提供「恢复为新空间」**的情况下，直接调用这两个接口恢复：

- 未传 ``--backup-password`` 时，服务端会自动尝试本机运行时密钥（``BACKUP_ENCRYPTION_KEY``），
  可解本机「手动备份 / 自动备份默认加密」的包；
- 跨机密钥指纹不一致默认拒绝（409），确认要用旧密钥覆盖本机才加 ``--allow-key-mismatch``。

示例（在装有后端 Python 的机器上，或直接双击用系统 Python 运行均可）：
  python scripts/restore_old_backup.py --file D:\\backup_20261201.zip
  python scripts/restore_old_backup.py --filename backup_20261201_020000_ab12.zip
"""
from __future__ import annotations

import argparse
import getpass
import http.cookiejar
import json
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

# Windows 控制台中文兜底
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass


class RestoreToolError(RuntimeError):
    """可读的错误信息。"""


def _open(opener, req: urllib.request.Request, timeout: int) -> Tuple[int, bytes, Any]:
    try:
        resp = opener.open(req, timeout=timeout)
        return resp.getcode(), resp.read(), resp.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers
    except urllib.error.URLError as exc:
        raise RestoreToolError(f"无法连接服务端（{exc.reason}），请确认程序已启动") from None


def _detail(status: int, body: bytes) -> str:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except Exception:
        return body.decode("utf-8", errors="replace")[:500] or f"HTTP {status}"
    if isinstance(data, dict):
        detail = data.get("detail") or data.get("message")
        if detail:
            return str(detail)
    return str(data)[:500]


class Client:
    """带 CookieJar 的轻量 HTTP 客户端（自动携带 CSRF）。"""

    def __init__(self, server: str, timeout: int = 1800):
        self.server = server.rstrip("/")
        self.timeout = timeout
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.csrf: Optional[str] = None
        self.token: Optional[str] = None

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        h: Dict[str, str] = {}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if self.csrf:
            h["X-CSRF-Token"] = self.csrf
        if extra:
            h.update(extra)
        return h

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        raw_body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Any]:
        data = raw_body
        hdrs = self._headers(headers)
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if content_type:
            hdrs["Content-Type"] = content_type
        req = urllib.request.Request(self.server + path, data=data, headers=hdrs, method=method)
        status, body, _ = _open(self.opener, req, self.timeout)
        try:
            parsed = json.loads(body.decode("utf-8", errors="replace"))
        except Exception:
            parsed = body.decode("utf-8", errors="replace")
        return status, parsed

    def refresh_csrf(self) -> None:
        status, body = self.request("GET", "/api/v1/auth/csrf-token")
        if status != 200 or not isinstance(body, dict):
            raise RestoreToolError(f"获取 CSRF token 失败：{_detail(status, str(body).encode('utf-8'))}")
        data = body.get("data") or {}
        self.csrf = data.get("csrf_token") or body.get("csrf_token")

    def login(self, username: str, password: str) -> None:
        status, body = self.request(
            "POST", "/api/v1/auth/login", json_body={"username": username, "password": password}
        )
        if status != 200 or not isinstance(body, dict):
            raise RestoreToolError(f"登录失败：{_detail(status, str(body).encode('utf-8'))}")
        data = body.get("data") or body
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise RestoreToolError(f"登录未返回 access_token（返回：{str(body)[:300]}）")
        self.token = str(token)

    def upload_restore(
        self, file_path: Path, *, password: Optional[str], allow_key_mismatch: bool, confirm_password: str
    ) -> Tuple[int, Any]:
        boundary = "----MrrmsRestore" + uuid.uuid4().hex
        parts = []

        def field(name: str, value: str) -> None:
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )

        def file_part(name: str, filename: str, content: bytes) -> None:
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                    "Content-Type: application/octet-stream\r\n\r\n"
                ).encode("utf-8")
                + content
                + b"\r\n"
            )

        if password:
            field("password", password)
        field("allow_key_mismatch", "true" if allow_key_mismatch else "false")
        file_part("file", file_path.name, file_path.read_bytes())
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        raw = b"".join(parts)
        return self.request(
            "POST",
            "/api/v1/system/backup/upload-restore",
            raw_body=raw,
            content_type=f"multipart/form-data; boundary={boundary}",
            headers={"X-Confirm-Password": confirm_password},
        )


def detect_server(explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    candidates = [f"http://127.0.0.1:{p}" for p in range(8000, 8011)]
    for url in candidates:
        try:
            req = urllib.request.Request(url + "/health", method="GET")
            with urllib.request.urlopen(req, timeout=2) as resp:
                if resp.status == 200:
                    return url
        except Exception:
            continue
    raise RestoreToolError("未在 127.0.0.1 的 8000–8010 端口发现运行中的后端，请用 --server 指定地址")


def parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="旧版备份包覆盖恢复（调用 /system/backup/restore 或 /upload-restore）")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--file", help="本机备份包路径（上传恢复，恢复后临时文件自动删除）")
    g.add_argument("--filename", help="服务端备份目录内已有的备份文件名（如 backup_xxx.zip）")
    p.add_argument("--server", default=None, help="后端地址（默认自动探测 127.0.0.1:8000-8010）")
    p.add_argument("--username", default="admin", help="超级管理员用户名（默认 admin）")
    p.add_argument("--password", default=None, help="登录密码（省略则交互输入；同时作为二次确认密码）")
    p.add_argument("--backup-password", default=None, help="备份解密密码（本机自动/手动默认加密可省略）")
    p.add_argument("--allow-key-mismatch", action="store_true", help="跨机密钥不一致时强制继续（默认拒绝）")
    p.add_argument("--yes", action="store_true", help="跳过交互确认（脚本化使用）")
    return p.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = parse_args(argv)
    confirm_password = args.password or getpass.getpass("请输入当前超级管理员登录密码（兼作二次确认）：")

    print("⚠️  覆盖恢复将替换当前数据库与上传附件（会自动先做恢复前快照）。原空间账号将被备份中的账号替换。")
    if not args.yes:
        try:
            answer = input("确认继续？输入 yes 继续：").strip().lower()
        except EOFError:
            answer = ""
        if answer != "yes":
            print("已取消。")
            return 2

    server = detect_server(args.server)
    print(f"后端地址：{server}")
    client = Client(server)
    client.refresh_csrf()
    client.login(args.username, confirm_password)

    if args.file:
        fpath = Path(args.file)
        if not fpath.is_file():
            print(f"文件不存在：{fpath}", file=sys.stderr)
            return 1
        print(f"正在上传并恢复：{fpath}（大包需耐心等待）…")
        status, body = client.upload_restore(
            fpath,
            password=args.backup_password,
            allow_key_mismatch=args.allow_key_mismatch,
            confirm_password=confirm_password,
        )
    else:
        status, body = client.request(
            "POST",
            "/api/v1/system/backup/restore",
            json_body={
                "filename": args.filename,
                "password": args.backup_password,
                "allow_key_mismatch": args.allow_key_mismatch,
            },
            headers={"X-Confirm-Password": confirm_password},
        )

    if status == 200 and isinstance(body, dict) and body.get("success"):
        msg = body.get("message") or "恢复成功"
        print(f"✅ {msg}")
        data = body.get("data") or {}
        if isinstance(data, dict) and data.get("message"):
            print(f"   说明：{data['message']}")
        print("   建议立即重启应用，再核对数据与敏感字段是否完整可读。")
        return 0

    detail = body.get("detail") if isinstance(body, dict) else body
    print(f"❌ 恢复失败（HTTP {status}）：{detail}", file=sys.stderr)
    if status == 401:
        print("   提示：登录态失效或密码不对；若是刚覆盖恢复了旧备份，请改用旧备份里的超管账号重新登录。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
