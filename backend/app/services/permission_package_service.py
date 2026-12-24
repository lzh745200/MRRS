"""
权限配置包管理服务

用于离线多机协作场景：管理员导出完整权限配置为 ZIP 包，
在另一台电脑导入后完全还原权限分配。

ZIP 结构:
  manifest.json           — 版本、时间戳、用户数、角色数、SHA-256 校验和
  data/roles.json         — 所有 RBAC 角色 + 权限定义
  data/user_roles.json    — 用户↔角色关联
  data/user_permissions.json — 用户直接权限
  data/user_menus.json    — 用户 allowed_menus 覆盖
  data/user_legacy.json   — User.role, User.permissions, User.data_scope

导入策略：默认完全替换（mirror mode）RBAC 角色/权限/菜单/组织；用户名匹配用户，
不存在则跳过。

边界（2026-11-28 产品边界收口）：`data/user_legacy.json` 中的 `role` /
`data_scope` / `permissions` 属于**账号级**权限，默认**不落库**（即使包内携带），
避免导入权限包时静默改写 `users.role` / `users.data_scope`。调用方需显式传
`apply_legacy_privileges=True` 才恢复 1.0 的全量恢复行为；跳过数量经
`stats['legacy_privileges_skipped']`、响应字段与 warnings 一并回传。

版本：manifest `version` 当前为 1.2（`CURRENT_VERSION`）。1.0/1.1 旧包继续兼容
导入但按普通信任处理（仅 merge、禁止提权）；1.2 起必须带 security + Ed25519
来源签名，只有本机默认数据空间签发的受信签名才允许 overwrite。
"""

import hashlib
import json
import logging
import os
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.utils.upload_helper import ensure_zip_within_limit, read_zip_member
from app.models.rbac import (
    RbacRole,
    RolePermission,
    UserPermission,
    UserRole,
)
from app.models.user import User

logger = logging.getLogger(__name__)

# 权限包 manifest 版本（2026-11-28 由 1.0 升至 1.1）：
#   1.1 起 user_legacy 的角色/数据范围/权限默认不落库（需 apply_legacy_privileges=true），
#   角色导入补齐非空 code。1.0 包仍按兼容模式导入。
CURRENT_VERSION = "1.2"
SUPPORTED_IMPORT_VERSIONS = ("1.0", "1.1", CURRENT_VERSION)

# 系统内置角色名 — 导入时不删除/不覆盖
SYSTEM_ROLE_NAMES = {"super_admin", "admin", "user", "viewer"}


class PermissionPackageService:
    """权限配置包服务"""

    def __init__(self, db: Session):
        self.db = db
        # M27（R27 排查）：username / 角色名 → 行 的记忆化缓存。导入时同一
        # 用户名（角色名）会在用户-角色、用户权限、菜单、遗留字段中反复出现，
        # 旧实现每条绑定各发一次 SELECT（N+1）；一次导入内不会创建新用户，
        # 缓存不会过期。
        self._user_name_cache: Dict[str, Optional[User]] = {}
        self._role_name_cache: Dict[str, Optional[RbacRole]] = {}
        # 目标机不存在的用户名（P1：导入完成后统一告警，不能再静默跳过）
        self._missing_usernames: set[str] = set()

    # ================================================================
    # 导出
    # ================================================================

    def export_package(  # noqa: C901
        self,
        password: Optional[str] = None,
        description: Optional[str] = None,
        role_names: Optional[list] = None,
        bind_machine_code: bool = False,
        exporter: Any = None,
    ) -> Dict[str, Any]:
        """
        导出权限配置包

        Args:
            password: 可选的加密密码
            description: 导出说明
            role_names: 选择性导出——仅包含指定角色及其用户绑定；None/空 导出全部
            exporter: 导出者（用于记录来源身份与有效权限快照，签名覆盖该元数据）

        Returns:
            PermissionPackageExportResult 字典
        """
        selected_roles = {r for r in (role_names or []) if r}

        # 1. 收集所有 RBAC 角色 + 权限（部分导出时按名称过滤）
        roles = self.db.query(RbacRole).order_by(RbacRole.priority).all()
        roles_data = []
        for role in roles:
            if selected_roles and role.name not in selected_roles:
                continue
            role_perms = (
                self.db.query(RolePermission)
                .filter(RolePermission.role_id == role.id)
                .all()
            )
            roles_data.append({
                "id": role.id,
                "name": role.name,
                "description": role.description,
                "is_system": role.is_system,
                "is_active": role.is_active,
                "priority": role.priority,
                "permissions": [rp.permission for rp in role_perms],
            })

        # 2. 收集用户-角色关联（附带 username/role_name，跨机器按名称匹配而非数字ID）
        user_roles = self.db.query(UserRole).all()
        user_id_to_name = {
            u.id: u.username
            for u in self.db.query(User.id, User.username).all()
        }
        role_id_to_name = {
            r.id: r.name for r in self.db.query(RbacRole.id, RbacRole.name).all()
        }
        org_id_to_code = {}
        from app.models.organization import Organization

        for o in self.db.query(Organization.id, Organization.code).all():
            org_id_to_code[o.id] = o.code

        user_roles_data = []
        for ur in user_roles:
            user_roles_data.append({
                "user_id": ur.user_id,
                "username": user_id_to_name.get(ur.user_id),
                "role_id": ur.role_id,
                "role_name": role_id_to_name.get(ur.role_id),
                "expires_at": ur.expires_at.isoformat() if ur.expires_at else None,
            })

        # 3. 收集用户直接权限（附带 username）
        user_permissions = self.db.query(UserPermission).all()
        user_permissions_data = []
        for up in user_permissions:
            user_permissions_data.append({
                "user_id": up.user_id,
                "username": user_id_to_name.get(up.user_id),
                "permission": up.permission,
                "expires_at": up.expires_at.isoformat() if up.expires_at else None,
            })

        # 4. 收集用户菜单覆盖
        users = self.db.query(User).filter(User.is_active == True).all()  # noqa: E712
        user_menus_data = []
        user_legacy_data = []
        for user in users:
            # 菜单覆盖
            if user.allowed_menus is not None:
                try:
                    menus = (
                        json.loads(user.allowed_menus)
                        if isinstance(user.allowed_menus, str)
                        else user.allowed_menus
                    )
                except (json.JSONDecodeError, TypeError):
                    menus = None
                if menus is not None:
                    user_menus_data.append({
                        "username": user.username,
                        "allowed_menus": menus,
                    })
            # 遗留权限字段（附带组织编码，跨机器按编码恢复归属）
            user_legacy_data.append({
                "username": user.username,
                "role": user.role or "user",
                "permissions": user.permissions or "",
                "data_scope": user.data_scope or "org",
                "is_superuser": user.is_superuser or False,
                "organization_id": user.organization_id,
                "organization_code": org_id_to_code.get(user.organization_id),
            })

        # 5. 收集组织信息（用于跨机器迁移时恢复用户-组织关联）
        orgs = self.db.query(Organization).filter(Organization.is_active == True).all()  # noqa: E712
        organizations_data = []
        for org in orgs:
            organizations_data.append({
                "id": org.id,
                "name": org.name,
                "code": org.code,
                "org_type": getattr(org, "org_type", None),
                "level": getattr(org, "level", None),
                "parent_id": getattr(org, "parent_id", None),
                "is_active": org.is_active,
                "sort_order": getattr(org, "sort_order", 0),
            })

        # 6. 部分导出裁剪：仅保留选中角色及其关联用户的数据
        if selected_roles:
            user_roles_data = [
                ur for ur in user_roles_data
                if ur.get("role_name") in selected_roles
            ]
            scoped_usernames = {
                ur.get("username") for ur in user_roles_data if ur.get("username")
            }
            user_permissions_data = [
                up for up in user_permissions_data
                if up.get("username") in scoped_usernames
            ]
            user_menus_data = [
                um for um in user_menus_data
                if um.get("username") in scoped_usernames
            ]
            user_legacy_data = [
                ul for ul in user_legacy_data
                if ul.get("username") in scoped_usernames
            ]
            scoped_org_keys = {
                (ul.get("organization_id"), ul.get("organization_code"))
                for ul in user_legacy_data
            }
            organizations_data = [
                o for o in organizations_data
                if (o["id"], o["code"]) in scoped_org_keys
                or any(o["id"] == oid for oid, _ in scoped_org_keys if oid is not None)
            ]

        # 内容级校验和：对数据段规范化序列化后取 SHA-256，
        # 写入 manifest 供导入端校验（ZIP 字节自身无法嵌入自身校验和）
        content_checksum = self._calculate_content_checksum({
            "roles": roles_data,
            "user_roles": user_roles_data,
            "user_permissions": user_permissions_data,
            "user_menus": user_menus_data,
            "user_legacy": user_legacy_data,
            "organizations": organizations_data,
        })

        # 构建清单
        manifest = {
            "version": CURRENT_VERSION,
            "export_time": datetime.now(timezone.utc).isoformat(),
            "user_count": len(user_legacy_data),
            "role_count": len(roles_data),
            "organization_count": len(organizations_data),
            "description": description,
            "content_checksum": content_checksum,
        }
        if selected_roles:
            manifest["scope"] = "partial"
            manifest["selected_roles"] = sorted(selected_roles)
        manifest["encryption"] = {
            "encrypted": bool(password),
            "algorithm": "fernet" if password else "none",
        }

        # 机器码绑定（可选）：仅允许在指定机器导入
        if bind_machine_code:
            code = ""
            try:
                from app.services.machine_code_service import MachineCodeService
                from app.core.database import SessionLocal as _SL

                _s = _SL()
                try:
                    code = MachineCodeService(_s).get_machine_code() or ""
                finally:
                    _s.close()
            except Exception:  # pragma: no cover - 权限包内容异常兜底：逐条收集错误、不中断整包导入
                logger.warning("获取本机机器码失败，跳过绑定", exc_info=True)
            if code:
                manifest["machine_codes"] = [code]

        # v1.19.12：来源签名 / 信任分级。签名覆盖整个 manifest（含 security、
        # content_checksum、encryption、machine_codes）。失败时降级为 v1.1
        # 无签名普通信任包（仅 merge），绝不产出“伪受信”包。
        trust_level = "standard"
        package_id = None
        try:
            from app.core import permission_package_trust as _ppt

            security = _ppt.build_security_metadata(self.db, exporter)
            manifest["security"] = security
            manifest["trust_level"] = security["trust_level"]
            manifest["signature"] = _ppt.sign_manifest(manifest)
            trust_level = security["trust_level"]
            package_id = security["package_id"]
        except Exception:  # noqa: BLE001 - 签发失败不能阻断兼容导出，但必须留痕并降级
            logger.warning("权限包签名失败，降级导出为无签名普通信任包（仅 merge）", exc_info=True)
            for key in ("security", "signature", "trust_level"):
                manifest.pop(key, None)
            manifest["version"] = "1.1"
            manifest["trust_level"] = "standard"
            trust_level = "standard"
            package_id = None

        # 生成 ZIP
        # 必须用 get_runtime_uploads_path：download/import/confirm 三个端点都用它解析目录，
        # 而它优先读 UPLOAD_DIR 环境变量（Electron 打包时由 main.js 注入 userData/uploads）。
        # 此前这里用静态的 get_uploads_path（只推 <app_data_dir>/uploads，无视 UPLOAD_DIR），
        # 打包环境下写读分叉 —— 导出接口返回 success 但下载恒 404「文件不存在或已被清理」。
        from app.utils.paths import get_runtime_uploads_path

        upload_dir = str(get_runtime_uploads_path("permission_packages"))
        os.makedirs(upload_dir, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        file_name = f"permission_package_{timestamp}.zip"
        file_path = os.path.join(upload_dir, file_name)

        with zipfile.ZipFile(file_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            zf.writestr("data/roles.json", json.dumps(roles_data, ensure_ascii=False, indent=2))
            zf.writestr("data/user_roles.json", json.dumps(user_roles_data, ensure_ascii=False, indent=2))
            zf.writestr("data/user_permissions.json", json.dumps(user_permissions_data, ensure_ascii=False, indent=2))
            zf.writestr("data/user_menus.json", json.dumps(user_menus_data, ensure_ascii=False, indent=2))
            zf.writestr("data/user_legacy.json", json.dumps(user_legacy_data, ensure_ascii=False, indent=2))
            zf.writestr("data/organizations.json", json.dumps(organizations_data, ensure_ascii=False, indent=2))

        # 计算校验和
        # 口令加密（Phase E 真实现）：Fernet 整包加密替换文件内容
        if password:
            from app.utils.package_crypto import encrypt_bytes

            raw = file_path.read_bytes() if hasattr(file_path, "read_bytes") else Path(file_path).read_bytes()
            with open(file_path, "wb") as _f:
                _f.write(encrypt_bytes(raw, password))
        checksum = self._calculate_checksum(file_path)

        logger.info(
            "权限配置包已导出: %s (角色 %d, 用户 %d, checksum=%s)",
            file_path,
            len(roles_data),
            len(user_legacy_data),
            checksum,
        )

        return {
            "success": True,
            "file_path": file_path,
            "file_name": file_name,
            "file_size": os.path.getsize(file_path),
            "checksum": checksum,
            "user_count": len(user_legacy_data),
            "role_count": len(roles_data),
            "trust_level": trust_level,
            "package_id": package_id,
            "signed": trust_level == "trusted",
            "message": f"导出完成: {len(roles_data)} 个角色, {len(user_legacy_data)} 个用户, {len(organizations_data)} 个组织",
        }

    # ================================================================
    # 导入 — 预览阶段
    # ================================================================

    def import_package(  # noqa: C901
        self,
        file_path: str,
        password: Optional[str] = None,
        current_machine_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        导入权限配置包（预览阶段 — 验证 + 返回预览数据）

        Args:
            file_path: 包文件路径
            password: 加密包口令（未加密包忽略）
            current_machine_code: 本机机器码（用于 manifest.machine_codes 绑定校验）

        Returns:
            {"success": bool, "preview": dict | None, "errors": list, "message": str}
        """
        # Phase E：加密包预读取（读取失败不在此处报错，交由后续通用流程兜底）
        _raw = b""
        try:
            with open(file_path, "rb") as _f:
                _raw = _f.read()
        except OSError:
            _raw = b""

        if not _raw:
            return {"success": False, "errors": ["文件不存在"], "message": "文件不存在"}

        from app.utils.package_crypto import looks_encrypted, decrypt_bytes

        # M3：解密全程在内存进行，绝不将明文写回磁盘或上传路径；预览成功且为
        # 加密包时上传目录仍保留密文，/confirm 需重新提供口令并解密到私有临时区。
        working = _raw
        if looks_encrypted(_raw):
            if not password:
                return {
                    "success": False,
                    "errors": ["该权限包已加密，请输入导出时设置的密码"],
                    "message": "该权限包已加密",
                }
            try:
                working = decrypt_bytes(_raw, password)
            except Exception:
                return {"success": False, "errors": ["密码错误或包已损坏"], "message": "密码错误"}
        errors = []
        warnings = []

        import io as _io

        if not zipfile.is_zipfile(_io.BytesIO(working)):
            return {"success": False, "errors": ["不是有效的 ZIP 文件"], "message": "不是有效的 ZIP 文件"}

        try:
            with zipfile.ZipFile(_io.BytesIO(working), "r") as zf:
                # R2 第三层：配置包同样是用户可控 zip，先卡解压后总量
                ensure_zip_within_limit(zf)
                names = zf.namelist()

                # 验证必要文件（manifest 可为旧包缺失：预览只读允许并标注 legacy_unverified，
                # 写库阶段 confirm 会因缺 manifest/校验和 fail-closed 拒绝）
                required = ["data/roles.json", "data/user_legacy.json"]
                for req in required:
                    if req not in names:
                        errors.append(f"缺少必要文件: {req}")

                if errors:
                    return {"success": False, "errors": errors, "message": "包结构不完整"}

                # 读取清单（旧包可能没有 manifest.json）
                manifest_present = "manifest.json" in names
                if manifest_present:
                    manifest = json.loads(read_zip_member(zf, "manifest.json").decode("utf-8"))
                    if not isinstance(manifest, dict):
                        return {
                            "success": False,
                            "errors": ["manifest.json 格式错误"],
                            "message": "文件内容格式错误",
                        }
                else:
                    manifest = {}
                    warnings.append("该权限包为旧版格式（缺少 manifest.json），仅允许预览，不能直接写入")
                version = manifest.get("version", "unknown") if manifest_present else "1.0"
                if version not in SUPPORTED_IMPORT_VERSIONS:
                    warnings.append(
                        f"配置包版本 {version} 与支持范围 {SUPPORTED_IMPORT_VERSIONS} 不匹配，"
                        "将按当前版本格式尽力兼容导入"
                    )
                elif version != CURRENT_VERSION:
                    warnings.append(
                        f"配置包为旧版 v{version}（当前 v{CURRENT_VERSION}）：账号级"
                        "遗留权限默认不落库，确认导入时需显式 apply_legacy_privileges=true"
                    )

                # Phase E：机器码绑定校验
                allowed_mc = manifest.get("machine_codes")
                if allowed_mc and current_machine_code not in allowed_mc:
                    return {
                        "success": False,
                        "errors": ["该权限包已绑定其他机器，本机不在授权清单内"],
                        "message": "机器码校验失败",
                    }

                # 读取角色
                roles_data = json.loads(read_zip_member(zf, "data/roles.json").decode("utf-8"))

                # 读取用户遗留数据用于用户名匹配
                user_legacy_data = json.loads(read_zip_member(zf, "data/user_legacy.json").decode("utf-8"))

                # 读取全部数据段并做内容校验和强校验（防损坏/篡改）
                def _read_json(name):
                    return (
                        json.loads(read_zip_member(zf, name).decode("utf-8"))
                        if name in names else []
                    )

                segments = {
                    "roles": roles_data,
                    "user_roles": _read_json("data/user_roles.json"),
                    "user_permissions": _read_json("data/user_permissions.json"),
                    "user_menus": _read_json("data/user_menus.json"),
                    "user_legacy": user_legacy_data,
                    "organizations": _read_json("data/organizations.json"),
                }
                expected_checksum = manifest.get("content_checksum")
                integrity = "legacy_unverified"
                if expected_checksum:
                    actual_checksum = self._calculate_content_checksum(segments)
                    if actual_checksum != expected_checksum:
                        errors.append(
                            "内容校验和不匹配：权限包已损坏或被篡改，拒绝导入"
                        )
                        return {
                            "success": False,
                            "errors": errors,
                            "message": "内容校验失败，请重新导出权限包",
                        }
                    integrity = "verified"
                else:
                    warnings.append("配置包缺少内容校验和（旧版本导出），已跳过完整性校验")

                # W27（W26-P0-7）：来源签名校验（仅在配置了 PACKAGE_PUBKEY 时强制）。
                # 内容完整性已由上面的 content_checksum 承担；本层补"来源可信"。
                _sig_err = self._signature_error(manifest)
                if _sig_err is not None:
                    errors.append(_sig_err)
                    return {
                        "success": False,
                        "errors": errors,
                        "message": "权限包签名校验失败，已拒绝导入",
                    }

                # v1.19.12：平台信任分级（来源签名/空间/有效期/版本降级）。
                from app.core import permission_package_trust as _ppt

                trust_result = _ppt.evaluate_manifest_trust(
                    manifest if manifest_present else {"version": "1.0"}
                )
                if trust_result["errors"]:
                    return {
                        "success": False,
                        "errors": trust_result["errors"],
                        "message": trust_result["errors"][0],
                        "error_code": trust_result.get("error_code"),
                        "status_code": trust_result.get("status_code", 400),
                        "trust_level": trust_result.get("trust_level", "standard"),
                        "package_id": trust_result.get("package_id"),
                    }
                # 预览为只读阶段：授予边界（提权角色/权限）留到 confirm 写库前校验，
                # 避免旧版含系统角色（如 admin）的兼容包连预览都被拒绝；旧包只提示未校验。
                warnings.extend(trust_result.get("warnings", []))

                export_usernames = {u["username"] for u in user_legacy_data}

                # 检查哪些用户在当前系统中存在
                existing_users = (
                    self.db.query(User)
                    .filter(User.username.in_(export_usernames))
                    .all()
                )
                existing_usernames = {u.username for u in existing_users}
                missing_usernames = export_usernames - existing_usernames
                if missing_usernames:
                    warnings.append(
                        f"以下 {len(missing_usernames)} 个用户在目标系统中不存在，将跳过: "
                        + ", ".join(sorted(list(missing_usernames))[:10])
                        + ("..." if len(missing_usernames) > 10 else "")
                    )

                preview = {
                    "version": version,
                    "export_time": manifest.get("export_time"),
                    "integrity": integrity,
                    "trust_level": trust_result.get("trust_level", "standard"),
                    "package_id": trust_result.get("package_id"),
                    "trusted": bool(trust_result.get("trusted")),
                    "signed": bool(trust_result.get("signed")),
                    "source_space_id": (trust_result.get("source") or {}).get("space_id"),
                    "requires_merge": not bool(trust_result.get("trusted")),
                    "source_username": (trust_result.get("source") or {}).get("username"),
                    "roles": roles_data[:20],  # 预览前 20 个角色
                    "role_count": len(roles_data),
                    "user_role_count": (
                        len(json.loads(read_zip_member(zf, "data/user_roles.json").decode("utf-8")))
                        if "data/user_roles.json" in names else 0
                    ),
                    "user_permission_count": (
                        len(json.loads(read_zip_member(zf, "data/user_permissions.json").decode("utf-8")))
                        if "data/user_permissions.json" in names else 0
                    ),
                    "user_menu_count": (
                        len(json.loads(read_zip_member(zf, "data/user_menus.json").decode("utf-8")))
                        if "data/user_menus.json" in names else 0
                    ),
                    "user_legacy_count": len(user_legacy_data),
                    "warnings": warnings,
                }

            result = {
                "success": True,
                "preview": preview,
                "integrity": integrity,
                "errors": [],
                "trust_level": trust_result.get("trust_level", "standard"),
                "package_id": trust_result.get("package_id"),
                "trusted": bool(trust_result.get("trusted")),
                "requires_merge": not bool(trust_result.get("trusted")),
                "warnings": warnings,
                "message": f"验证通过。将导入 {len(roles_data)} 个角色，更新 {len(existing_usernames)} 个用户权限",
            }
            return result

        except json.JSONDecodeError:
            # 安全：JSONDecodeError 文本含出错位置与文档片段，可泄露包内结构，不出站
            logger.error("权限配置包 JSON 解析失败", exc_info=True)
            return {"success": False, "errors": ["文件内容格式错误"], "message": "文件内容格式错误"}
        except Exception:
            # 安全：不向用户回传内部异常文本（可能泄露路径/栈信息），仅服务端日志留痕
            logger.error("权限配置包预览失败", exc_info=True)
            return {"success": False, "errors": ["文件解析错误"], "message": "文件解析错误"}

    # ================================================================
    # 导入 — 确认阶段
    # ================================================================

    @staticmethod
    def _verify_overwrite_requirements(
        manifest: Any,
        allow_privileged: bool,
        trust_result: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        base = {
            "trust_level": trust_result.get("trust_level", "standard"),
            "package_id": trust_result.get("package_id"),
        }
        if not allow_privileged:
            return {
                "success": False,
                "errors": ["仅超级管理员可执行完全替换导入，请改用「合并模式」"],
                "message": "仅超级管理员可执行完全替换导入，请改用「合并模式」",
                "error_code": "super_admin_required",
                "status_code": 403,
                **base,
            }
        encryption = manifest.get("encryption") if isinstance(manifest, dict) else None
        encrypted = bool(encryption.get("encrypted")) if isinstance(encryption, dict) else False
        if not encrypted:
            return {
                "success": False,
                "errors": ["整库替换导入必须使用加密的权限配置包；请在导出时设置加密口令后重试（或改用合并模式）"],
                "message": "整库替换导入必须使用加密的权限配置包，已拒绝导入",
                "error_code": "encrypted_trusted_required",
                "status_code": 400,
                **base,
            }
        return None

    def _verify_confirm_trust(
        self,
        *,
        file_path: str,
        merge_mode: bool,
        allow_privileged: bool,
        apply_legacy_privileges: bool,
        roles_data: Any,
        user_roles_data: Any,
        user_permissions_data: Any,
        user_legacy_data: Any,
    ) -> tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """确认导入前复验信任/签名/覆盖条件/授予边界；返回 (trust_result, error)。"""
        from app.core import permission_package_trust as _ppt

        manifest = self._load_manifest(file_path)
        trust_result = _ppt.evaluate_manifest_trust(manifest)
        if trust_result["errors"]:
            return trust_result, {
                "success": False,
                "errors": trust_result["errors"],
                "message": trust_result["errors"][0],
                "error_code": trust_result.get("error_code"),
                "status_code": trust_result.get("status_code", 400),
                "trust_level": trust_result.get("trust_level", "standard"),
                "package_id": trust_result.get("package_id"),
            }
        if not merge_mode:
            overwrite_error = self._verify_overwrite_requirements(
                manifest, allow_privileged, trust_result
            )
            if overwrite_error is not None:
                return trust_result, overwrite_error
            if not trust_result.get("trusted"):
                return trust_result, {
                    "success": False,
                    "errors": ["该权限包为普通信任（未签名/非本机默认空间受信签名），仅允许以合并模式（mode=merge）导入；如需完全替换，请使用平台受信签名并加密的权限包"],
                    "message": "普通信任权限包仅允许合并导入（mode=merge），已拒绝覆盖式导入",
                    "error_code": "trusted_required_for_overwrite",
                    "status_code": 403,
                    "trust_level": trust_result.get("trust_level", "standard"),
                    "package_id": trust_result.get("package_id"),
                }
        grant_check = _ppt.validate_grant_boundaries(
            trust_result=trust_result,
            roles_data=roles_data,
            user_roles_data=user_roles_data,
            user_permissions_data=user_permissions_data,
            user_legacy_data=user_legacy_data,
            allow_privileged=bool(allow_privileged and bool(trust_result.get("trusted"))),
            apply_legacy_privileges=bool(apply_legacy_privileges),
        )
        if grant_check.errors:
            return trust_result, {
                "success": False,
                "errors": list(grant_check.errors),
                "message": _ppt.source_permission_denied_message(list(grant_check.errors)),
                "error_code": "grant_boundary_violation",
                "status_code": 403,
                "trust_level": trust_result.get("trust_level", "standard"),
                "package_id": trust_result.get("package_id"),
            }
        return trust_result, None

    def confirm_import(
        self,
        file_path: str,
        overwrite_existing: bool = True,
        mode: Optional[str] = None,
        allow_privileged: bool = True,
        caller: Any = None,
        apply_legacy_privileges: bool = False,
    ) -> Dict[str, Any]:
        """确认导入权限配置包。

        mode: "overwrite"=完全替换（默认，mirror）；"merge"=合并保留目标机既有配置。
        兼容旧调用：mode 为 None 时按 overwrite_existing 判断。

        allow_privileged（SEC-1，2026-10-31）：调用者是否有权授予超管级权限。
        只有「超级管理员」或「空库离线首装（本机来源）」可传 True；部门级 admin
        导入时传 False，包内的 super_admin / data_scope=all 会被收敛为
        admin / org —— 否则 admin 可自造权限包把任意账号（含自己）提成 super_admin。

        apply_legacy_privileges（产品边界，2026-11-28）：是否把包内 user_legacy
        的 role / data_scope / permissions 写回 users 表。默认 False —— RBAC
        权限包只管理细粒度角色/权限，不得静默改动账号级角色与数据范围；此时
        组织归属仍会恢复，跳过数量写入 stats['legacy_privileges_skipped'] 并在
        返回值 warnings 中显式提示。传 True 恢复 1.0 的全量恢复行为（同样受
        allow_privileged 收敛约束）。
        """
        if not os.path.exists(file_path) or not zipfile.is_zipfile(file_path):
            return {"success": False, "errors": ["无效的文件"], "message": "无效的文件"}

        merge_mode = (mode == "merge") or (
            mode is None and not overwrite_existing
        )

        # 审计 P1（2026-11-08）：完全替换会重建全库 RBAC，仅允许超管/离线首装执行；
        # 部门级 admin 只能走 merge（只补空、不清理），且用户组织变更受子树校验。
        if not merge_mode and not allow_privileged:
            return {
                "success": False,
                "errors": ["仅超级管理员可执行完全替换导入，请改用「合并模式」"],
                "message": "仅超级管理员可执行完全替换导入，请改用「合并模式」",
            }

        self._missing_usernames.clear()
        parsed = self._parse_import_zip(file_path)
        if not parsed:
            return {"success": False, "errors": ["解析 ZIP 失败"], "message": "解析失败"}

        roles_data, user_roles_data, user_permissions_data, \
            user_menus_data, user_legacy_data, organizations_data = parsed

        # S4：确认阶段复验内容校验和（与预览同一算法），不匹配则拒绝落库。
        # 必须在 _clear_existing_data() 破坏性清空既有权限之前完成，杜绝
        # 绕过预览直接 POST /confirm/{file_name} 把篡改数据落库的红线缺陷。
        integrity_error = self._verify_content_checksum(file_path, {
            "roles": roles_data,
            "user_roles": user_roles_data,
            "user_permissions": user_permissions_data,
            "user_menus": user_menus_data,
            "user_legacy": user_legacy_data,
            "organizations": organizations_data,
        })
        if integrity_error is not None:
            logger.warning("权限包确认导入校验和不匹配，拒绝落库: %s", file_path)
            return {
                "success": False,
                "errors": [integrity_error],
                "message": "内容校验失败，权限包已损坏或被篡改，拒绝导入",
                "integrity_failed": True,
                "status_code": 422,
            }

        errors: list[Any] = []
        stats = self._init_import_stats()

        try:
            # v1.19.12：确认阶段独立复验信任/签名（不能只信预览结果，防绕过
            # /import 直接 POST /confirm 或预览后替换上传文件）。所有写库之前完成。
            trust_result, trust_error = self._verify_confirm_trust(
                file_path=file_path,
                merge_mode=merge_mode,
                allow_privileged=allow_privileged,
                apply_legacy_privileges=apply_legacy_privileges,
                roles_data=roles_data,
                user_roles_data=user_roles_data,
                user_permissions_data=user_permissions_data,
                user_legacy_data=user_legacy_data,
            )
            if trust_error is not None:
                return trust_error
            trusted = bool(trust_result.get("trusted"))

            if not merge_mode:
                self._clear_existing_data()

            role_id_map, stats, errors = self._import_roles(roles_data, stats, errors)
            self.db.flush()

            # 先导入组织信息（用户导入时需要匹配组织）
            stats, errors = self._import_organizations(organizations_data, stats, errors)
            self.db.flush()

            if merge_mode:
                existing_bindings = {
                    (ur.user_id, ur.role_id)
                    for ur in self.db.query(UserRole).all()
                }
                existing_direct = {
                    (up.user_id, up.permission)
                    for up in self.db.query(UserPermission).all()
                }
            else:
                existing_bindings = set()
                existing_direct = set()

            stats, errors = self._import_user_roles(
                user_roles_data, role_id_map, stats, errors,
                existing_bindings=existing_bindings,
            )
            stats, errors = self._import_user_permissions(
                user_permissions_data, stats, errors,
                existing_direct=existing_direct,
            )
            stats, errors = self._import_user_menus(
                user_menus_data, stats, errors, merge_mode=merge_mode
            )
            stats, errors = self._import_user_legacy(
                user_legacy_data, stats, errors,
                merge_mode=merge_mode, allow_privileged=allow_privileged,
                caller=caller,
                apply_legacy_privileges=apply_legacy_privileges,
            )

            self.db.commit()
            self._log_import_result(stats)
            skipped = sorted(self._missing_usernames)
            warnings: list[str] = []
            if skipped:
                warnings.append(
                    f"以下 {len(skipped)} 个用户在目标系统中不存在，个人权限/菜单已跳过: "
                    + ", ".join(skipped[:20])
                    + ("..." if len(skipped) > 20 else "")
                )
            skipped_legacy = stats.get("legacy_privileges_skipped", 0)
            if skipped_legacy:
                warnings.append(
                    f"已跳过 {skipped_legacy} 个用户的账号级遗留权限（role/data_scope/"
                    "permissions）：权限包默认不修改账号角色与数据范围；如需按 1.0 "
                    "行为恢复，请由管理员显式传 apply_legacy_privileges=true"
                )
            response = self._build_import_response(stats, errors, warnings=warnings)
            response.update({
                "trust_level": trust_result.get("trust_level", "standard"),
                "package_id": trust_result.get("package_id"),
                "trusted": trusted,
                "source_space_id": (trust_result.get("source") or {}).get("space_id"),
                "source_username": (trust_result.get("source") or {}).get("username"),
            })
            return response
        except Exception:
            self.db.rollback()
            # 安全：异常原文经 API 层 result.get("message") 直达 HTTPException detail，
            # 会泄露 SQLAlchemy 错误/表名/服务器路径，故只回泛化文案（W1 不变量 #6）
            logger.error("权限配置包导入失败", exc_info=True)
            return {"success": False, "errors": ["导入失败"], "message": "导入失败，请稍后重试或联系管理员"}

    @staticmethod
    def _load_manifest(file_path: str) -> Optional[Dict[str, Any]]:
        """读取 ZIP 内 manifest.json；任何异常返回 None（由调用方 fail-closed）。"""
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                ensure_zip_within_limit(zf)
                if "manifest.json" not in zf.namelist():
                    return None
                manifest = json.loads(read_zip_member(zf, "manifest.json").decode("utf-8"))
            return manifest if isinstance(manifest, dict) else None
        except Exception:  # noqa: BLE001 - 损坏包按无法验证处理
            logger.warning("读取权限包 manifest 失败，按验证失败处理", exc_info=True)
            return None

    def _parse_import_zip(self, file_path: str):
        """解析 ZIP 导入包，返回各数据段。"""
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                ensure_zip_within_limit(zf)  # R2 第三层：配置包为外部导入 zip
                roles_data = json.loads(read_zip_member(zf, "data/roles.json").decode("utf-8"))
                user_roles_data = (
                    json.loads(read_zip_member(zf, "data/user_roles.json").decode("utf-8"))
                    if "data/user_roles.json" in zf.namelist() else []
                )
                user_permissions_data = (
                    json.loads(read_zip_member(zf, "data/user_permissions.json").decode("utf-8"))
                    if "data/user_permissions.json" in zf.namelist() else []
                )
                user_menus_data = (
                    json.loads(read_zip_member(zf, "data/user_menus.json").decode("utf-8"))
                    if "data/user_menus.json" in zf.namelist() else []
                )
                user_legacy_data = json.loads(read_zip_member(zf, "data/user_legacy.json").decode("utf-8"))
                organizations_data = (
                    json.loads(read_zip_member(zf, "data/organizations.json").decode("utf-8"))
                    if "data/organizations.json" in zf.namelist() else []
                )
            return (roles_data, user_roles_data, user_permissions_data,
                    user_menus_data, user_legacy_data, organizations_data)
        except Exception as e:  # pragma: no cover - 权限包内容异常兜底：逐条收集错误、不中断整包导入
            logger.error("解析权限配置包 JSON 数据失败: %s", e)
            return None

    def _init_import_stats(self) -> Dict[str, int]:
        return {
            "roles_created": 0, "roles_updated": 0,
            "user_roles_assigned": 0, "user_permissions_assigned": 0,
            "user_roles_skipped": 0, "user_permissions_skipped": 0,
            "user_menus_updated": 0, "user_legacy_updated": 0,
            "organizations_created": 0, "organizations_updated": 0,
            "legacy_privileges_skipped": 0,
        }

    def _clear_existing_data(self):
        """完全替换模式：删除现有非系统角色和权限关联。"""
        system_role_ids = {
            r.id for r in self.db.query(RbacRole)
            .filter(RbacRole.name.in_(SYSTEM_ROLE_NAMES))
            .all()
        }
        non_system_roles = (
            self.db.query(RbacRole)
            .filter(~RbacRole.name.in_(SYSTEM_ROLE_NAMES))
            .all()
        )
        for role in non_system_roles:
            self.db.execute(delete(RolePermission).where(RolePermission.role_id == role.id))
            self.db.delete(role)
        for sid in system_role_ids:
            self.db.execute(delete(RolePermission).where(RolePermission.role_id == sid))

        self.db.execute(delete(UserRole))
        self.db.execute(delete(UserPermission))
        self.db.flush()

    def _import_organizations(self, organizations_data, stats, errors):
        """匹配本机既有组织并更新非身份元数据（v1.19.12 收口）。

        权限包不是组织开通渠道：
        * 本机不存在的组织**绝不自动创建**——组织树只由管理员或上级授权包建立；
        * 组织的 ``code`` 是跨机唯一身份键，**绝不由权限包改写或补齐**；
        * ``level`` 由本机组织树（``path``）推导，不信任包内层级字段。

        旧实现会按包内容新建组织并回写 code/level，既能让普通权限包在目标机
        悄悄造出组织，也能篡改既有组织编码。现在匹配不到/编码不一致的条目
        收集到 ``errors``（可操作提示）并跳过，其余字段的兼容更新保持原样。
        """
        from app.models.organization import Organization

        source_map: Dict[Any, Organization] = {}

        for org_data in organizations_data:
            try:
                if not isinstance(org_data, dict):
                    continue
                code = str(org_data.get("code") or "").strip()
                name = org_data.get("name", "")
                if not name:
                    continue

                # 优先按 code 匹配，其次按 name 匹配
                existing = None
                if code:
                    existing = (
                        self.db.query(Organization)
                        .filter(Organization.code == code)
                        .first()
                    )
                if not existing:
                    existing = (
                        self.db.query(Organization)
                        .filter(Organization.name == name)
                        .first()
                    )

                if existing:
                    # 组织编码不可由权限包修改（含把空值“补齐”）；只允许管理员
                    # 走组织管理接口按权威行政区划规则维护。
                    existing_code = str(getattr(existing, "code", "") or "").strip()
                    if code and existing_code and existing_code != code:
                        errors.append(
                            f"组织「{name}」编码（{existing_code}）与权限包内编码（{code}）不一致；"
                            "组织编码不可修改，已跳过该组织，请在目标机组织管理中核对"
                        )
                        continue
                    if code and not existing_code:
                        errors.append(
                            f"组织「{name}」在本机缺少组织编码；权限包不能修改组织编码，"
                            "请管理员在组织管理中按 6 位行政区划代码补齐"
                        )
                        continue
                    # 兼容更新：仅非身份元数据；level 由本机组织树决定，不覆盖。
                    existing.org_type = org_data.get("org_type", existing.org_type)
                    existing.is_active = org_data.get("is_active", True)
                    existing.sort_order = org_data.get("sort_order", existing.sort_order or 0)
                    stats["organizations_updated"] += 1
                    target = existing
                else:
                    errors.append(
                        f"组织「{name}」{('（编码 ' + code + '）') if code else ''}在本机不存在；"
                        "权限包不会自动创建组织或账号，请先由管理员在组织管理中创建后重试"
                    )
                    continue

                source_id = org_data.get("id")
                if source_id is not None:
                    source_map[source_id] = target
            except Exception as e:  # pragma: no cover - 权限包内容异常兜底：逐条收集错误、不中断整包导入
                logger.warning('_import_organizations 兜底失败（已降级）: %s', e, exc_info=True)
                errors.append(f"组织「{org_data.get('name', '未知')}」导入失败: {e}")

        return stats, errors

    def _import_roles(self, roles_data, stats, errors):
        """导入角色及角色权限。"""
        role_id_map: Dict[str, str] = {}
        for role_data in roles_data:
            try:
                old_id, new_id = self._upsert_role(role_data, stats)
                role_id_map[old_id] = new_id
                for perm in role_data.get("permissions", []):
                    self.db.add(RolePermission(role_id=new_id, permission=perm))
            except Exception as e:  # pragma: no cover - 权限包内容异常兜底：逐条收集错误、不中断整包导入
                logger.warning('_import_roles 兜底失败（已降级）: %s', e, exc_info=True)
                errors.append(f"角色「{role_data.get('name', '未知')}」导入失败: {e}")
        return role_id_map, stats, errors

    @staticmethod
    def _derive_role_code(name: str) -> str:
        """由角色名派生 ASCII code（rbac_roles.code 唯一约束，不可为空）。"""
        base = re.sub(r"[^0-9A-Za-z]+", "_", (name or "").strip().upper()).strip("_")
        if not base:
            digest = hashlib.sha256((name or "").encode("utf-8")).hexdigest()[:8].upper()
            base = f"ROLE_{digest}"
        return base[:50]

    def _unique_role_code(self, base: str, exclude_id=None) -> str:
        """给候选 code 消重；冲突时追加确定性短哈希（最多 10 次有界探测）。"""
        base = (base or "ROLE")[:50]
        query = self.db.query(RbacRole.id).filter(RbacRole.code == base)
        if exclude_id is not None:
            query = query.filter(RbacRole.id != exclude_id)
        if query.first() is None:
            return base
        digest = hashlib.sha256(
            f"{base}:{exclude_id}".encode("utf-8")
        ).hexdigest()[:6].upper()
        candidate = f"{base[:43]}_{digest}"
        for suffix in range(2, 12):
            if self.db.query(RbacRole.id).filter(
                RbacRole.code == candidate
            ).first() is None:
                return candidate
            candidate = f"{base[:40]}_{digest}{suffix}"
        return candidate

    def _role_code(self, role_data, existing=None) -> str:
        """计算落库 code：绝不覆盖既有非空 code，缺省时由角色名派生。"""
        incoming = (role_data.get("code") or "").strip()[:50]
        if existing is not None:
            if existing.code:
                return existing.code
            if incoming:
                clash = (
                    self.db.query(RbacRole.id)
                    .filter(RbacRole.code == incoming, RbacRole.id != existing.id)
                    .first()
                )
                if clash is None:
                    return incoming
            return self._unique_role_code(
                self._derive_role_code(existing.name), exclude_id=existing.id
            )
        return self._unique_role_code(
            incoming or self._derive_role_code(role_data.get("name", ""))
        )

    def _upsert_role(self, role_data, stats):
        """创建或更新单个角色（code 非空且唯一；既有非空 code 不被空值覆盖）。"""
        name = role_data.get("name", "")
        existing = self.db.query(RbacRole).filter(RbacRole.name == name).first()
        if existing:
            existing.description = role_data.get("description", existing.description)
            existing.is_active = role_data.get("is_active", True)
            existing.priority = role_data.get("priority", 100)
            existing.code = self._role_code(role_data, existing=existing)
            stats["roles_updated"] += 1
            return role_data["id"], existing.id
        new_role = RbacRole(
            name=name,
            code=self._role_code(role_data),
            description=role_data.get("description"),
            is_system=role_data.get("is_system", False),
            is_active=role_data.get("is_active", True),
            priority=role_data.get("priority", 100),
        )
        self.db.add(new_role)
        self.db.flush()
        stats["roles_created"] += 1
        return role_data["id"], new_role.id

    def _note_missing_username(self, username: Any) -> None:
        if isinstance(username, str) and username:
            self._missing_usernames.add(username)

    def _import_user_roles(self, user_roles_data, role_id_map, stats, errors,
                           existing_bindings=None):
        """导入用户-角色关联（优先 username 匹配用户、role_name 兜底匹配角色）。

        merge 模式下 existing_bindings 非空时，已存在的绑定跳过不重复写入。
        """
        existing_bindings = existing_bindings or set()
        for ur_data in user_roles_data:
            try:
                user = self._resolve_user_by_username_or_id(
                    ur_data.get("username"), ur_data.get("user_id")
                )
                if not user:
                    self._note_missing_username(ur_data.get("username"))
                    stats["user_roles_skipped"] = stats.get("user_roles_skipped", 0) + 1
                    continue

                new_role_id = self._resolve_role_id(ur_data, role_id_map)
                if new_role_id is None:
                    stats["user_roles_skipped"] = stats.get("user_roles_skipped", 0) + 1
                    continue

                if (user.id, new_role_id) in existing_bindings:
                    stats["user_roles_duplicated"] = stats.get("user_roles_duplicated", 0) + 1
                    continue

                self.db.add(UserRole(
                    user_id=user.id,
                    role_id=new_role_id,
                    expires_at=(
                        datetime.fromisoformat(ur_data["expires_at"])
                        if ur_data.get("expires_at") else None
                    ),
                ))
                stats["user_roles_assigned"] += 1
            except Exception as e:  # pragma: no cover - 权限包内容异常兜底：逐条收集错误、不中断整包导入
                logger.warning('_import_user_roles 兜底失败（已降级）: %s', e, exc_info=True)
                errors.append(f"用户-角色关联导入失败: {e}")
        return stats, errors

    def _resolve_user_by_username_or_id(self, username, user_id):
        """跨机器安全匹配：优先 username，回退数字 ID（旧包兼容）。

        M27：username 命中/未命中均写入实例缓存，一次导入内同一用户名
        最多查库一次；导入过程不创建新用户，缓存不会过期。
        """
        if username:
            if username in self._user_name_cache:
                user = self._user_name_cache[username]
            else:
                user = self.db.query(User).filter(User.username == username).first()
                self._user_name_cache[username] = user
            if user:
                return user
        if user_id is not None:
            return self.db.query(User).filter(User.id == user_id).first()
        return None

    def _resolve_role_id(self, ur_data, role_id_map):
        """角色 ID 解析：优先本次导入建立的映射，其次按 role_name 匹配，
        最后校验原 ID 在本机是否存在；均未命中时原样回退（与旧版行为一致，
        由数据库外键约束兜底）。"""
        old_role_id = ur_data.get("role_id", "")
        if old_role_id in role_id_map and role_id_map[old_role_id] is not None:
            return role_id_map[old_role_id]
        role_name = ur_data.get("role_name")
        if role_name:
            # M27：角色名记忆化（同上，消除逐条绑定的 N+1）
            if role_name in self._role_name_cache:
                by_name = self._role_name_cache[role_name]
            else:
                by_name = (
                    self.db.query(RbacRole).filter(RbacRole.name == role_name).first()
                )
                self._role_name_cache[role_name] = by_name
            if by_name:
                return by_name.id
        exists = self.db.query(RbacRole).filter(RbacRole.id == old_role_id).first()
        return exists.id if exists else old_role_id

    def _import_user_permissions(self, user_permissions_data, stats, errors,
                                 existing_direct=None):
        """导入用户直接权限（优先 username 匹配；merge 模式去重）。"""
        existing_direct = existing_direct or set()
        for up_data in user_permissions_data:
            try:
                user = self._resolve_user_by_username_or_id(
                    up_data.get("username"), up_data.get("user_id")
                )
                if not user:
                    self._note_missing_username(up_data.get("username"))
                    stats["user_permissions_skipped"] = stats.get("user_permissions_skipped", 0) + 1
                    continue
                perm = up_data.get("permission", "")
                if (user.id, perm) in existing_direct:
                    stats["user_permissions_duplicated"] = stats.get("user_permissions_duplicated", 0) + 1
                    continue
                self.db.add(UserPermission(
                    user_id=user.id,
                    permission=up_data.get("permission", ""),
                    expires_at=(
                        datetime.fromisoformat(up_data["expires_at"])
                        if up_data.get("expires_at") else None
                    ),
                ))
                stats["user_permissions_assigned"] += 1
            except Exception as e:  # pragma: no cover - 权限包内容异常兜底：逐条收集错误、不中断整包导入
                logger.warning('_import_user_permissions 兜底失败（已降级）: %s', e, exc_info=True)
                errors.append(f"用户权限导入失败: {e}")
        return stats, errors

    def _import_user_menus(self, user_menus_data, stats, errors, merge_mode=False):
        """导入用户菜单覆盖。"""
        for menu_data in user_menus_data:
            username = ""
            try:
                if not isinstance(menu_data, dict):
                    raise ValueError(f"菜单数据格式错误（应为对象，实际 {type(menu_data).__name__}）")
                username = menu_data.get("username", "")
                # M27：走记忆化解析器，消除逐条菜单记录的用户名查询
                user = self._resolve_user_by_username_or_id(username, None)
                if not user:
                    self._note_missing_username(username)
                    continue
                incoming = menu_data.get("allowed_menus", [])
                if merge_mode and user.allowed_menus:
                    # merge 语义：菜单取并集，不丢目标机已有项
                    try:
                        existing = (
                            json.loads(user.allowed_menus)
                            if isinstance(user.allowed_menus, str)
                            else user.allowed_menus
                        )
                    except (json.JSONDecodeError, TypeError):
                        existing = []
                    merged = sorted(set(existing or []) | set(incoming or []))
                    user.allowed_menus = json.dumps(merged, ensure_ascii=False)
                else:
                    user.allowed_menus = json.dumps(incoming, ensure_ascii=False)
                stats["user_menus_updated"] += 1
            except Exception as e:  # pragma: no cover - 权限包内容异常兜底：逐条收集错误、不中断整包导入
                logger.warning('_import_user_menus 兜底失败（已降级）: %s', e, exc_info=True)
                errors.append(f"用户菜单「{username}」导入失败: {e}")
        return stats, errors

    #: 权限包内允许落库的角色/数据范围（SEC-1；与 core.constants 单一源对齐）
    _IMPORTABLE_ROLES = ("super_admin", "admin", "user", "viewer")
    #: 系统规范四值（core.constants.DATA_SCOPES）；旧包 "own" 归一为 "self"
    _IMPORTABLE_DATA_SCOPES = ("all", "org_children", "org", "self")
    _LEGACY_DATA_SCOPE_ALIASES = {"own": "self"}

    def _sanitize_legacy_privilege(self, legacy_data, allow_privileged, stats):
        """归一化并收敛权限包内的 role / data_scope（SEC-1，2026-10-31）。

        - 未知角色/范围一律回落最小权限（user / org），防脏包破坏判权；
        - 数据范围使用系统规范四值（all/org_children/org/self），
          self / org_children 不再被静默降级为 org；旧包 "own" 归一为 "self"；
        - 非特权导入（部门级 admin）不得经包授予 super_admin 或 data_scope=all，
          否则 admin 可自造权限包把任意账号（含自己）提成超管。
        """
        from app.core.constants import normalize_role

        role = normalize_role(legacy_data.get("role") or "user")
        if role not in self._IMPORTABLE_ROLES:
            role = "user"
        raw_scope = str(legacy_data.get("data_scope") or "org").strip().lower()
        data_scope = self._LEGACY_DATA_SCOPE_ALIASES.get(raw_scope, raw_scope)
        if data_scope not in self._IMPORTABLE_DATA_SCOPES:
            data_scope = "org"
        if not allow_privileged:
            clamped = False
            if role == "super_admin":
                role, clamped = "admin", True
            if data_scope == "all":
                data_scope, clamped = "org", True
            if clamped:
                stats["privileged_values_downgraded"] = (
                    stats.get("privileged_values_downgraded", 0) + 1
                )
                logger.warning(
                    "权限包导入：调用者非超管，已把 username=%s 的 super_admin/all 收敛为 admin/org",
                    legacy_data.get("username", ""),
                )
        return role, data_scope

    # C901：权限包导入的越权边界必须集中在一处审计
    def _import_user_legacy(  # noqa: C901
        self, user_legacy_data, stats, errors, merge_mode=False, allow_privileged=True,
        caller=None, apply_legacy_privileges=False,
    ):
        """导入遗留权限字段。

        审计 P1（2026-11-08）：非超管导入时强制三项边界——
        1) 目标用户的新组织必须在调用者子树内（跨组织跳过并记错）；
        2) 不允许修改调用者自身的组织/角色/权限（防自提权）；
        3) 权限串含 ``*:*`` 等通配符时清空（非超管不得授予通配权限）。

        产品边界（2026-11-28）：``apply_legacy_privileges=False``（默认）时
        **不写** users.role / users.data_scope / users.permissions，只恢复组织
        归属；每条跳过计入 ``stats['legacy_privileges_skipped']``。
        """
        allowed_org_ids = None
        if not allow_privileged:
            # fail-closed：调用方没有组织归属时，旧实现让 allowed_org_ids 保持 None，
            # 下游 `is not None and ...` 守卫被整体跳过 = 可把用户改到任意组织。
            # 这里先置空集（拒绝一切跨组织归属），解析出子树后再放宽。
            allowed_org_ids = set()
            if caller is not None:
                try:
                    from app.core.data_permission import _get_org_subtree

                    caller_org = getattr(caller, "organization_id", None)
                    if caller_org:
                        allowed_org_ids, _ = _get_org_subtree(self.db, caller_org)
                        allowed_org_ids = set(allowed_org_ids or [])
                except Exception:  # noqa: BLE001 - 子树解析失败按最严处理（空集）
                    logger.warning("权限包导入：调用者组织子树解析失败，按跨组织拒绝", exc_info=True)
                    allowed_org_ids = set()
        for legacy_data in user_legacy_data:
            username = ""
            try:
                if not isinstance(legacy_data, dict):
                    raise ValueError(f"遗留权限数据格式错误（应为对象，实际 {type(legacy_data).__name__}）")
                username = legacy_data.get("username", "")
                # M27：走记忆化解析器，消除逐条遗留记录的查询
                user = self._resolve_user_by_username_or_id(username, None)
                if not user:
                    self._note_missing_username(username)
                    continue
                # 审计 P1：非超管不得修改调用者自身（防自提权/自换组织）
                if (
                    not allow_privileged
                    and caller is not None
                    and getattr(user, "id", None) == getattr(caller, "id", None)
                ):
                    errors.append(f"用户遗留权限「{username}」：不允许导入时修改调用者自身")
                    continue
                if apply_legacy_privileges:
                    role, data_scope = self._sanitize_legacy_privilege(
                        legacy_data, allow_privileged, stats
                    )
                    permissions_value = legacy_data.get("permissions", "")
                    if not allow_privileged and "*" in str(permissions_value or ""):
                        permissions_value = ""
                        errors.append(
                            f"用户遗留权限「{username}」：非超管导入已忽略通配权限"
                        )
                    if merge_mode:
                        # merge 语义：目标字段为空/默认时才填充，不覆盖既有配置
                        if not getattr(user, "permissions", ""):
                            user.permissions = permissions_value
                        if getattr(user, "data_scope", "org") in (None, "", "org"):
                            user.data_scope = data_scope
                        if (getattr(user, "role", "user") or "user") == "user":
                            user.role = role
                    else:
                        user.role = role
                        user.permissions = permissions_value
                        user.data_scope = data_scope
                else:
                    # 产品边界：权限包只管理 RBAC 细粒度权限，默认不改账号级角色/数据范围
                    stats["legacy_privileges_skipped"] = (
                        stats.get("legacy_privileges_skipped", 0) + 1
                    )
                    logger.info(
                        "权限包导入：已跳过 username=%s 的账号级遗留权限"
                        "（role/data_scope/permissions）；如需恢复请显式启用 "
                        "apply_legacy_privileges",
                        username,
                    )
                # 恢复组织关联：优先按组织编码匹配（跨机器稳定），
                # 回退按导出机原始 ID，均失败则置空（用户可通过界面重新指定）
                org_id = legacy_data.get("organization_id")
                if org_id:
                    from app.models.organization import Organization

                    org = None
                    org_code = legacy_data.get("organization_code")
                    if org_code:
                        org = (
                            self.db.query(Organization)
                            .filter(Organization.code == org_code)
                            .first()
                        )
                    if not org:
                        org = (
                            self.db.query(Organization)
                            .filter(Organization.id == org_id)
                            .first()
                        )
                    if org:
                        # 审计 P1：非超管只能把用户放到调用者子树内的组织
                        if allowed_org_ids is not None and org.id not in allowed_org_ids:
                            errors.append(
                                f"用户遗留权限「{username}」：目标组织 {org.id} 不在调用者管辖范围内，已跳过"
                            )
                            continue
                        user.organization_id = org.id
                    elif merge_mode and getattr(user, "organization_id", None):
                        # merge 模式：目标机已有组织归属且包内找不到匹配 → 保留原值
                        pass
                    else:
                        user.organization_id = None
                stats["user_legacy_updated"] += 1
            except Exception as e:  # pragma: no cover - 权限包内容异常兜底：逐条收集错误、不中断整包导入
                logger.warning('_import_user_legacy 兜底失败（已降级）: %s', e, exc_info=True)
                errors.append(f"用户遗留权限「{username}」导入失败: {e}")
        return stats, errors

    def _log_import_result(self, stats):
        logger.info(
            "权限配置包导入完成: 角色创建%d/更新%d, 组织创建%d/更新%d, "
            "用户角色%d, 用户权限%d, 菜单%d, 遗留%d, 遗留权限跳过%d",
            stats["roles_created"], stats["roles_updated"],
            stats["organizations_created"], stats["organizations_updated"],
            stats["user_roles_assigned"], stats["user_permissions_assigned"],
            stats["user_menus_updated"], stats["user_legacy_updated"],
            stats.get("legacy_privileges_skipped", 0),
        )

    def _build_import_response(self, stats, errors, warnings=None):
        warnings = warnings or []
        skipped = sorted(self._missing_usernames)
        skipped_legacy = stats.get("legacy_privileges_skipped", 0)
        return {
            "success": True,
            "partial": bool(warnings or errors),
            "warnings": warnings,
            "skipped_usernames": skipped[:20],
            "skipped_user_count": len(skipped),
            "roles_created": stats["roles_created"],
            "roles_updated": stats["roles_updated"],
            "organizations_created": stats["organizations_created"],
            "organizations_updated": stats["organizations_updated"],
            "user_roles_assigned": stats["user_roles_assigned"],
            "user_permissions_assigned": stats["user_permissions_assigned"],
            "user_roles_skipped": stats.get("user_roles_skipped", 0),
            "user_permissions_skipped": stats.get("user_permissions_skipped", 0),
            "user_menus_updated": stats["user_menus_updated"],
            "user_legacy_updated": stats["user_legacy_updated"],
            "legacy_privileges_skipped": skipped_legacy,
            "errors": errors,
            "message": (
                f"导入完成: 角色 {stats['roles_created']}新建/{stats['roles_updated']}更新, "
                f"组织 {stats['organizations_created']}新建/{stats['organizations_updated']}更新, "
                f"用户角色关联 {stats['user_roles_assigned']}, "
                f"用户权限 {stats['user_permissions_assigned']}, "
                f"菜单覆盖 {stats['user_menus_updated']}, "
                f"遗留字段 {stats['user_legacy_updated']}"
                + (
                    f"，账号级遗留权限跳过 {skipped_legacy}（默认不修改账号角色/数据范围）"
                    if skipped_legacy else ""
                )
            ),
        }

    # ================================================================
    # 工具方法
    # ================================================================

    def _signature_error(self, manifest) -> Optional[str]:
        """校验权限包**来源签名**；失败返回错误文案，通过返回 None。

        W27 第 12 轮：从 `import_package` 内联 try/except 抽出 —— 该失败分支是当时
        覆盖率门禁的最后一处缺口（只有把 PACKAGE_PUBKEY 配上 + 构造一个未签名包
        + 完整跑一次导入才能命中）。抽出后可直接单测，且 `import_package` 更短。

        语义（详见 `core/package_integrity.verify_optional_signature`）：
        未配置 `PACKAGE_PUBKEY` → 不校验（保留旧包与无密钥基建可用性）；
        已配置 → 签名必须存在且验签通过，否则拒绝（fail-closed）。
        """
        from app.core.config import settings as _settings
        from app.core.package_integrity import PackageIntegrityError, verify_optional_signature

        try:
            verify_optional_signature(
                manifest,
                public_key_hex=_settings.PACKAGE_PUBKEY,
                package_label="权限配置包",
            )
        except PackageIntegrityError as exc:
            return str(exc)
        return None

    def _calculate_checksum(self, file_path: str) -> str:
        """计算文件的 SHA-256 校验和"""
        sha256 = hashlib.sha256()
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(8192)
                if not chunk:
                    break
                sha256.update(chunk)
        return f"sha256:{sha256.hexdigest()}"

    @staticmethod
    def _calculate_content_checksum(segments: Dict[str, Any]) -> str:
        """对包内数据段计算规范化 SHA-256（键排序，稳定序列化）"""
        canonical = json.dumps(segments, ensure_ascii=False, sort_keys=True, default=str)
        return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"

    def _verify_content_checksum(
        self,
        file_path: str,
        segments: Dict[str, Any],
        *,
        mode: str = "write",
    ) -> Optional[str]:
        """复验包内容校验和（与预览阶段同一算法）。

        Args:
            mode: ``"write"``（默认，确认导入写库）要求 manifest 与
                ``content_checksum`` 必须存在且匹配；``"preview"`` 允许旧包
                缺少 manifest/校验和（只读预览）。

        Returns:
            * ``None``  -- 校验通过（或 preview 模式下的旧包兼容放行）；
            * ``str``   -- 拒绝原因（调用方据此拒绝落库）。
        """
        require_checksum = mode != "preview"
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                ensure_zip_within_limit(zf)  # R2 第三层：校验和比对前先卡总量
                if "manifest.json" not in zf.namelist():
                    if require_checksum:
                        return "内容校验失败：权限包缺少 manifest.json，拒绝导入"
                    return None
                manifest = json.loads(read_zip_member(zf, "manifest.json").decode("utf-8"))
        except Exception as exc:
            # fail-closed：损坏 ZIP、无法解码的 manifest、解压超限都不能被当作
            # “旧包无校验和”放行——调用方随后会执行 _clear_existing_data()。
            logger.warning("权限包完整性校验无法完成，拒绝导入: %s", exc, exc_info=True)
            return "内容校验失败：权限包无法读取或 manifest 已损坏"
        if not isinstance(manifest, dict):
            return "内容校验失败：manifest 结构非法"
        expected = manifest.get("content_checksum")
        if not expected:
            if require_checksum:
                return "内容校验失败：权限包缺少内容校验和（content_checksum），拒绝导入"
            return None
        actual = self._calculate_content_checksum(segments)
        if actual != expected:
            return "内容校验和不匹配：权限包已损坏或被篡改"
        return None
