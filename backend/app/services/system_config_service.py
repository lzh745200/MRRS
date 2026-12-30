"""
系统配置服务
"""

import json
from typing import Any, Dict, Optional, cast

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.system_config import SystemConfig
from app.core.transaction import safe_commit

# 配置键类型
ConfigKey = str


# 配置值类型
ConfigValue = str


# 全局服务实例（可选注入；未注入时全局函数使用独立短会话）
_global_config_service: Optional["SystemConfigService"] = None


def _config_session():
    """创建独立短会话（全局函数自行管理生命周期，不依赖全局实例注入）"""
    from app.core.space_context import get_current_space_id

    if get_current_space_id() == "default":
        from app.core.database import SessionLocal

        return SessionLocal()

    from app.core.space_registry import new_space_session

    return new_space_session()


def get_config(key: str, default: Any = None) -> Optional[str]:
    """获取配置值（全局函数）"""
    if _global_config_service is not None:
        return _global_config_service.get(key, default)
    db = _config_session()
    try:
        return SystemConfigService(db).get(key, default)
    finally:
        db.close()


def get_int_config(key: str, default: int, getter=None) -> int:
    """读取配置并转为 ``int``；缺失/非数字/类型异常一律回退 ``default``。

    通用配置端点（``PUT /config/{key}``）与控制包导入都能写入**任意字符串**，因此
    ``int(get_config(key, ...))`` 是活的可炸点：库里存了非数字时，未加保护的调用点
    会直接抛 ``ValueError`` → 接口 500。

    Args:
        key: 配置键
        default: 缺失或非法时的默认值
        getter: 可选的取值函数（签名同 ``get_config``）。调用方模块通常以
            ``from ... import get_config`` 引入并在测试中被 patch —— 此时必须把
            **该模块自己的** ``get_config`` 传进来（``getter=get_config``），否则
            本函数内部走模块级 ``get_config`` 会绕过 patch，导致测试看似通过却
            没测到真实分支（弱 mock）。
    """
    read = getter or get_config
    try:
        return int(read(key, str(default)) or default)
    except (TypeError, ValueError):
        return default


def set_config(key: str, value: Any, description: str = ""):
    """设置配置值（全局函数）"""
    if _global_config_service is not None:
        _global_config_service.set(key, value, description)
        return
    db = _config_session()
    try:
        SystemConfigService(db).set(key, value, description)
    finally:
        db.close()


def delete_config(key: str):
    """删除配置（全局函数）"""
    if _global_config_service is not None:
        _global_config_service.delete(key)
        return
    db = _config_session()
    try:
        SystemConfigService(db).delete(key)
    finally:
        db.close()


class SystemConfigService:
    """系统配置服务"""

    # 默认配置
    DEFAULT_CONFIGS = {
        "system_id": {"value": "", "description": "系统唯一标识"},
        "organization_id": {"value": "", "description": "当前组织ID"},
        "initialized": {"value": "false", "description": "系统是否已初始化"},
        "data_package_encryption": {"value": "false", "description": "是否加密数据包"},
        "auto_backup": {"value": "true", "description": "是否自动备份（默认开启，由后端调度统一执行，保留 backup_retention_days 天）"},
        "backup_retention_days": {"value": "7", "description": "备份保留天数（超过自动清理）"},
        # 备份间隔（天）。2026-10-06：由 30 改为 1 —— 与桌面端实际生效的节奏对齐。
        # 此前默认 30 天，而 Electron 侧固定每 24h 直调备份端点且不读本配置，
        # 使本项长期与实际行为矛盾（配置说 30 天、实际每天备）。改为 1 天后
        # 「配置 = 行为」，调整节奏只需改这里（Electron 不再自带节奏）。
        "backup_interval_days": {"value": "1", "description": "备份间隔（天）"},
        "max_backup_count": {"value": "3", "description": "最大备份数量"},
        "backup_target_dir": {"value": "", "description": "备份目标目录（留空=应用数据目录；可填U盘/移动硬盘路径）"},
        "backup_encrypt": {"value": "false", "description": "自动备份默认加密（AES-256）"},
        "backup_reminder_days": {"value": "7", "description": "距上次备份超过该天数时提醒"},
        "auto_package_enabled": {"value": "false", "description": "定期自动打包数据包（防丢失）"},
        "auto_package_interval_months": {"value": "1", "description": "自动打包间隔（月）"},
        "auto_package_dir": {"value": "", "description": "自动打包目标目录（U盘/共享盘，留空=不启用）"},
        "last_package_time": {"value": "", "description": "最近自动打包时间"},
        "data_retention_days": {"value": "365", "description": "数据保留天数"},
        # W5-T8：审计/日志大表保留期（天），由 backup_scheduler.audit_log_cleanup_job
        # 读取；0 或负数 = 禁用该表自动清理（默认值见 audit_retention_service）。
        "audit_log_retention_days": {"value": "180", "description": "审计日志（audit_logs）保留天数，0=不清理"},
        "api_access_log_retention_days": {"value": "180", "description": "接口访问日志（api_access_logs）保留天数，0=不清理"},
        "login_attempt_retention_days": {"value": "90", "description": "登录尝试（login_attempts）保留天数，0=不清理"},
        "security_event_retention_days": {"value": "365", "description": "安全事件（security_events）保留天数，0=不清理"},
        "data_export_log_retention_days": {"value": "365", "description": "数据导出日志（data_export_logs）保留天数，0=不清理"},
        "package_max_size_mb": {"value": "100", "description": "数据包最大大小（MB）"},
        "last_backup_time": {"value": "", "description": "最后备份时间"},
        "system_version": {"value": settings.PROJECT_VERSION, "description": "系统版本"},
        "anomaly_zscore_threshold": {"value": "3.0", "description": "异常检测 Z-Score 阈值"},
        "anomaly_overspend_threshold_pct": {"value": "20", "description": "超预算检测阈值（百分比）"},
        "anomaly_detection_enabled": {"value": "true", "description": "是否启用异常检测"},
    }

    def __init__(self, db: Optional[Session] = None):
        self.db = db

    def get(self, key: str, default: Any = None) -> Optional[str]:
        """
        获取配置值

        Args:
            key: 配置键
            default: 默认值

        Returns:
            配置值
        """
        if self.db is None:
            # 如果db为None，返回默认值或预设默认值
            if key in self.DEFAULT_CONFIGS:
                return self.DEFAULT_CONFIGS[key]["value"]
            return default

        config = self.db.query(SystemConfig).filter(SystemConfig.key == key).first()

        if config:
            return config.value

        # 如果配置不存在，返回默认值
        if key in self.DEFAULT_CONFIGS:
            return self.DEFAULT_CONFIGS[key]["value"]

        return default

    def get_int(self, key: str, default: int = 0) -> int:
        """获取整数配置值"""
        value = self.get(key)
        if value is None:
            return default
        try:
            return int(value)
        except (ValueError, TypeError):
            return default

    def get_bool(self, key: str, default: bool = False) -> bool:
        """获取布尔配置值"""
        value = self.get(key)
        if value is None:
            return default
        return value.lower() in ("true", "1", "yes", "on")

    def get_json(self, key: str, default: Any = None) -> Any:
        """获取JSON配置值"""
        value = self.get(key)
        if value is None:
            return default
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return default

    def set(self, key: str, value: Any, description: str = None):
        """
        设置配置值

        Args:
            key: 配置键
            value: 配置值
            description: 配置说明
        """
        if self.db is None:
            return

        self._set_no_commit(key, value, description)
        safe_commit(self.db)

    def get_all(self) -> Dict[str, str]:
        """
        获取所有配置

        Returns:
            配置字典
        """
        if self.db is None:
            return {k: v["value"] for k, v in self.DEFAULT_CONFIGS.items()}
        configs = self.db.query(SystemConfig).all()
        return {cast(str, config.key): cast(str, config.value) for config in configs}

    def initialize_defaults(self):
        """初始化默认配置"""
        if self.db is None:
            return
        for key, config_data in self.DEFAULT_CONFIGS.items():
            # 检查配置是否已存在
            existing = self.db.query(SystemConfig).filter(SystemConfig.key == key).first()
            if not existing:
                config = SystemConfig(
                    key=key,
                    value=config_data["value"],
                    description=config_data["description"],
                )
                self.db.add(config)

        safe_commit(self.db)

    def is_initialized(self) -> bool:
        """检查系统是否已初始化"""
        return self.get_bool("initialized", False)

    def set_initialized(self, org_id: int, system_id: str = None):
        """设置系统已初始化。

        M27（R27 低危）：旧实现连续调用三次 set()（每次内部 safe_commit），
        中途失败会留下 "initialized=true 但 organization_id/system_id 未写入"
        的半初始化状态。改为三次写入内存后**单次提交**，保证原子性。
        """
        import uuid

        if self.db is None:
            return
        if not system_id:
            system_id = f"SYS-{uuid.uuid4().hex[:8].upper()}"

        self._set_no_commit("initialized", "true")
        self._set_no_commit("organization_id", str(org_id))
        self._set_no_commit("system_id", system_id)
        safe_commit(self.db)

    def delete(self, key: str) -> bool:
        """删除配置"""
        if self.db is None:
            return False
        config = self.db.query(SystemConfig).filter(SystemConfig.key == key).first()
        if config:
            self.db.delete(config)
            safe_commit(self.db)
            return True
        return False

    def reload(self):
        """重新加载配置"""
        # 清除缓存并重新加载
        if self.db:
            self.db.expire_all()

    def export_config(self) -> str:
        """导出配置为JSON字符串"""
        configs = self.get_all()
        return json.dumps(configs, ensure_ascii=False, indent=2)

    def import_config(self, config_json: str) -> bool:
        """从JSON字符串导入配置.

        深审 #57：
        - 仅接受 JSON **对象**。列表/字符串/数字解析成功但 .items() 抛 AttributeError，
          不被下方 except 覆盖 → 500。
        - 逐键写入后只提交一次：原实现每个 set() 内部 safe_commit，
          半途失败会留下"部分导入"状态，导入不具备原子性。
        """
        try:
            configs = json.loads(config_json)
        except (json.JSONDecodeError, TypeError):
            return False

        if not isinstance(configs, dict):
            return False

        if self.db is None:
            # 无会话（只读实例）：保持既有语义，逐键调用 set
            for key, value in configs.items():
                self.set(key, value)
            return True

        for key, value in configs.items():
            self._set_no_commit(key, value)
        safe_commit(self.db)
        return True

    def _set_no_commit(self, key: str, value: Any, description: str = None) -> None:
        """set() 的无提交变体（批量导入用，事务由调用方统一提交）。"""
        # 静态收窄：set()/set_many() 调用方保证会话存在（同 rbac_service 手法）
        db = cast(Session, self.db)
        if isinstance(value, bool):
            value = "true" if value else "false"
        elif isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        else:
            value = str(value)

        config = db.query(SystemConfig).filter(SystemConfig.key == key).first()

        if config:
            config.value = value
            if description:
                config.description = description
        else:
            config = SystemConfig(
                key=key,
                value=value,
                description=description or self.DEFAULT_CONFIGS.get(key, {}).get("description", ""),
            )
            db.add(config)
