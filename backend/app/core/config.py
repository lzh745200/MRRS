"""
应用配置管理
从环境变量读取配置
完全离线单机版 - 无外部服务依赖
"""

import json as _json
import sys
from pathlib import Path
from typing import List, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


def _get_default_data_dir() -> str:
    """获取默认数据目录（解决 Windows 安装版权限问题）"""
    # 使用统一的路径工具模块
    from app.utils.paths import get_app_data_dir

    data_dir = get_app_data_dir() / "data"
    return str(data_dir).replace("\\", "/")


def _get_default_database_url() -> str:
    """获取默认数据库 URL"""
    from app.utils.paths import get_database_path

    db_path = get_database_path()
    # 转换为绝对路径字符串，确保使用正斜杠
    abs_path = str(db_path.absolute()).replace("\\", "/")
    return f"sqlite:///{abs_path}"


def _absolutize_sqlite_url(url: str, data_dir: str) -> str:
    """把 ``sqlite:///./x`` 形式的相对 URL 解析为 *data_dir* 下的绝对路径。

    只剥离**开头**的 ``data/`` 目录分量：``str.replace`` 会移除全部出现，
    把 ``sqlite:///./data/mydata/app.db`` 误算成 ``myapp.db``（静默指向空库）。
    抽成独立函数同时避免 ``Settings.model_post_init`` 触发 C901 复杂度门禁。
    """
    db_name = url.replace("sqlite:///./", "")
    if db_name.startswith("data/"):
        db_name = db_name[len("data/"):]
    return f"sqlite:///{data_dir}/{db_name}"


def _get_default_cache_dir() -> str:
    """获取默认缓存目录"""
    from app.utils.paths import get_cache_path

    cache_dir = get_cache_path()
    return str(cache_dir).replace("\\", "/")


def _get_default_uploads_dir() -> str:
    from app.utils.paths import get_uploads_path

    return str(get_uploads_path()).replace("\\", "/")


def _get_default_exports_dir() -> str:
    from app.utils.paths import get_app_data_dir

    return str(get_app_data_dir() / "exports").replace("\\", "/")


def _get_default_control_dir() -> str:
    from app.utils.paths import get_app_data_dir

    return str(get_app_data_dir() / "control").replace("\\", "/")


def _get_default_spaces_dir() -> str:
    from app.utils.paths import get_app_data_dir

    return str(get_app_data_dir() / "spaces").replace("\\", "/")


def _get_default_pii_import_tmp_dir() -> str:
    from app.utils.paths import get_app_data_dir

    return str(get_app_data_dir() / "control" / "import-tmp").replace("\\", "/")


class Settings(BaseSettings):
    """应用设置 - 离线单机版"""

    model_config = SettingsConfigDict(
        env_file=("backend/.env", ".env", "../.env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # 基础配置
    PROJECT_NAME: str = "帮扶管理信息系统"
    # 优先从环境变量 PROJECT_VERSION 读取（Electron 从 package.json 注入），
    # 未设置时使用硬编码默认值
    PROJECT_VERSION: str = "1.19.14"
    API_PREFIX: str = "/api/v1"
    SECRET_KEY: str = ""  # 自动生成并持久化到 runtime_secrets.json（无需手动配置）
    ALGORITHM: str = "HS256"
    DEBUG: bool = False
    ENVIRONMENT: str = "production"

    # 加密密钥配置
    USE_ENCRYPTED_SECRETS: bool = False
    SECRETS_FILE_PATH: str = "./backend/secrets/encrypted_config.json"
    MASTER_KEY_PATH: str = "./backend/secrets/master.key"

    # 数据库配置 - 仅使用SQLite本地数据库
    # 动态计算默认路径以支持 Windows 安装版（使用 %APPDATA%）
    DATABASE_URL: str = ""  # 空字符串表示使用动态默认值，见 model_post_init

    # 数据库加密配置
    DB_ENCRYPTION_ENABLED: bool = False  # 默认关闭，需配合 sqlcipher3 使用
    DB_ENCRYPTION_KEY_PATH: str = "./config/db.key"

    # 安装控制面与多数据空间（独立部署一期）
    # 控制面独立 SQLite：空间注册表 / 恢复作业 / 预授权 / 复核 / 影子映射 / 密钥元数据
    CONTROL_DATABASE_URL: str = ""
    SPACES_DIR: str = ""
    # 权限包解密预览私有临时区（0700，文件 0600）
    PII_IMPORT_TMP_DIR: str = ""
    # 麒麟离线重置通知文件（root 包装脚本写入 /opt，后端只写 consumed 标记）
    RESET_PASSWORD_NOTICE_FILE: str = ""
    RESET_PASSWORD_NOTICE_META: str = ""
    RESET_PASSWORD_CONSUMED_MARKER: str = ""
    RESET_PASSWORD_STAGING_FILE: str = ""

    # 字段加密密钥（用于 encrypt_field/decrypt_field）
    ENCRYPTION_KEY: str = ""  # 空字符串表示使用默认测试密钥
    # PII 密钥漂移策略：warn（默认，预检仅告警，读取侧降级返回密文）/
    # fail（启动同步预检发现既有密文无法用当前密钥解密时拒绝启动，避免带病运行）。
    PII_KEY_MISMATCH_POLICY: str = "warn"
    # 加密后端: "aes256" (AES-256-GCM, 高安全推荐) | "fernet" (Fernet/AES-128-CBC, 兼容旧版)
    ENCRYPTION_BACKEND: str = "aes256"
    # 密钥派生方式: "pbkdf2" (PBKDF2-SHA256, 200000迭代, 推荐) | "raw" (直接使用密钥)
    ENCRYPTION_KEY_DERIVATION: str = "pbkdf2"

    # 通行码 HMAC 自验证密钥（跨机器通行码校验，ADR-0004 / W1 不变量 #5）。
    # 多实例部署若需「管理员在 A 机为 B 机签发通行码、B 机校验通行码并绑定机器码」，
    # 必须在所有实例配置同一密钥。与 ENCRYPTION_KEY 不同，此密钥不可每机自动生成
    # （跨机验证要求共享同一秘密），故仅提供配置入口，缺失时启动告警而不自动派生。
    #
    # 留空时回退到随安装包分发的内置常量密钥（仅够单机使用，掌握安装包者可离线
    # 计算通行码）；多机 / 上下级 / 介质传输部署应在所有实例显式配置同一随机密钥。
    PASS_CODE_SECRET: str = ""

    # 数据库连接池配置
    # SQLite 走 QueuePool（见 core/database.py），WAL 模式支持多读者并发；
    # 压测表明 30 连接（20+10）在 50+ 并发时排队耗尽，扩大至 60 以留余量。
    DB_POOL_SIZE: int = 40
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 3600
    DB_POOL_PRE_PING: bool = True
    DB_ECHO: bool = False
    SLOW_QUERY_THRESHOLD_MS: float = 200.0  # 降低到 200ms

    # 服务器配置（默认仅监听本机回环地址，Electron 生产模式会强制注入 HOST=127.0.0.1）
    HOST: str = "127.0.0.1"
    PORT: int = 8000
    # 是否信任 X-Forwarded-For / X-Real-IP 代理头。
    # 默认 False：桌面直连场景下这些头可被客户端任意伪造（限流键可被轮换绕过）；
    # 仅在部署于可信反向代理（如 Kylin 单机版 nginx）之后时置 true。
    TRUST_PROXY_HEADERS: bool = False

    # 本地缓存配置（替代Redis）
    # 注：原 CACHE_SIZE_LIMIT（MB）已于 R28 删除——全仓零消费，且磁盘缓存
    # 消费方（api/map.py 10MB、api/dashboard.py 50MB）各自持有专属容量，
    # 与"100MB 全局上限"语义不符，接线会改变既有缓存容量。env 中残留该
    # 变量无害（pydantic extra="ignore"）。
    CACHE_DIR: str = "./data/cache"

    # Redis配置（可选）
    REDIS_ENABLED: bool = False
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0
    REDIS_PASSWORD: Optional[str] = None
    REDIS_MAX_CONNECTIONS: int = 50

    # 安全配置
    # 单机版 token 有效期收窄至 8 小时（安全基线要求 ≤8h）。
    # 结合 token_version 强制下线可进一步缓解会话泄露风险。
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 480  # 8小时
    # 2026-11-21：单机/离线值守场景需要长期免登录，刷新令牌统一为 30 天。
    # 这是**唯一默认值来源**；security.py、token_manager.py、.env.example 必须与之
    # 保持一致（test_refresh_token_ttl.py 守护）。ACCESS 仍为 8 小时。
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30  # 30 天（长期会话）
    BCRYPT_ROUNDS: int = 12  # OWASP 建议 12 轮以上
    PASSWORD_EXPIRE_DAYS: int = 90  # 密码有效期（天）
    CONFIRM_PASSWORD_ENFORCED: bool = True  # 高风险操作二次确认（测试环境跳过，生产默认开启）
    MAX_FAILED_LOGIN_ATTEMPTS: int = 5  # 最大登录失败次数
    ACCOUNT_LOCKOUT_MINUTES: int = 30  # 账户锁定时长（分钟）

    # CORS配置
    # 生产环境仅允许本机回环地址
    # 开发环境额外允许 Vite dev server (5173)
    CORS_ORIGINS: str = (
        "http://127.0.0.1:8000,http://localhost:8000,"
        "http://127.0.0.1:5173,http://localhost:5173"
    )

    CORS_ALLOW_CREDENTIALS: bool = True
    CORS_ALLOW_METHODS: str = "GET,POST,PUT,DELETE,OPTIONS,PATCH"
    CORS_ALLOW_HEADERS: str = "Content-Type,Authorization,X-Requested-With,X-CSRF-Token"

    # CSRF配置
    # 启用后，所有状态变更请求（POST/PUT/DELETE/PATCH）需要携带有效的 CSRF token
    # 前端需先调用 /api/v1/auth/csrf-token 获取 token，并在请求头 X-CSRF-Token 中携带
    # 安全基线要求：即使单机部署也应启用 CSRF 保护，防止同源跨站请求攻击
    # 默认开启；如需临时关闭（如调试），可设置环境变量 CSRF_ENABLED=false
    CSRF_ENABLED: bool = True  # 安全基线：默认开启 CSRF 保护
    CSRF_SECRET_KEY: str = ""  # 留空时自动生成（与 SECRET_KEY 类似持久化到 runtime_secrets.json）

    # 速率限制配置
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_PER_MINUTE: int = 60
    RATE_LIMIT_PER_HOUR: int = 1000

    # R33 单位授权守卫模式：off-关闭(默认) / shadow-只记日志 / enforce-越权 403。
    # 默认 off 保证升级零行为变化；上线时先切 shadow 收集"将被拦"清单，确认后再 enforce。
    GRANT_GUARD_MODE: str = "off"

    # 动作权限守卫（按钮级/接口级；见 app/core/perm_modes.py）：
    #   off / shadow（默认，只记日志不拦截）/ enforce；PERM_ENFORCE_MODULES 可按模块灰度。
    ACTION_GUARD_MODE: str = "shadow"
    # 读接口跨模块观察守卫：off（默认）/ shadow（只记日志）/ enforce，按模块灰度同上。
    READ_GUARD_MODE: str = "off"
    # 模块级灰度清单（逗号/分号分隔）：shadow 模式下命中的模块直接 enforce。
    PERM_ENFORCE_MODULES: str = ""
    # 环境级紧急回退开关：true 时三个权限守卫（写/动作/读）一律降级为 off，
    # 用于 enforce 期间出现异常拦截时的紧急止血（改环境变量/重启生效，不改代码）。
    GUARD_EMERGENCY_DISABLED: bool = False

    # 组织模块策略执行模式（短期改进第 5 项，2026-10-31 全面审查报告）：
    # 按 org_module_policies.edit_mode 对写接口（POST/PUT/PATCH/DELETE）收窄：
    #   off     - 不拦截（零额外行为）；
    #   shadow  - 只记 WARNING 并加响应头 X-Org-Module-Policy: would-block，不拦截
    #             （默认；上线观察期用，不改变现有行为）；
    #   enforce - 403，detail 说明模块与组织。
    # 合法值校验在 app/middleware/org_module_policy_gate.py::current_mode()，
    # 非法/空值回退 shadow（与默认值一致，避免配置笔误把全站写接口锁死）。
    ORG_MODULE_POLICY_MODE: str = "shadow"

    # R48 组织级 data_scope 影子观测：off-关闭（默认）/ shadow-只记日志。
    # 仅比较「组织配置或层级推导出的范围」与「角色范围」，绝不改变任何查询结果。
    # 观察期收集差异后再评估是否进入 enforce（本轮不做）。
    ORG_DATA_SCOPE_MODE: str = "off"

    # 授权策略门面：off-沿用 legacy（默认）/ shadow-只记录差异 / enforce-按新策略。
    # 先 shadow 观察，不改变任何 403 行为；见 app/core/authorize.py。
    AUTHORIZE_MODE: str = "off"

    # 审计链：默认关；开启后 audit_logs 写入 prev_hash/payload_hash。
    # 只做“可检测篡改”，不能阻止本机高权限用户删库；物理删除仍需改逻辑封存。
    AUDIT_CHAIN_ENABLED: bool = False

    # B3 旧审计/日志表清理冻结（默认开启）：旧 6 表按 legacy 只读保留期保留，
    # 定时清理跳过不删；显式设 false 才恢复按 retention_days 清理。
    AUDIT_LEGACY_CLEANUP_FROZEN: bool = True

    # R33 授权包签名（Ed25519，32 字节 hex）。
    # 上级配置 GRANT_SIGNING_KEY（签发），下级配置 GRANT_PUBKEY（验签）；
    # 下级只配公钥，即使被提取也无法伪造签名。
    GRANT_SIGNING_KEY: str = ""
    GRANT_PUBKEY: str = ""
    # 是否允许导入未签名的授权包（v1.19.8 起默认关闭，安全基线）。
    # 设计：默认强制验签 —— 未签名包一律拒收；确需兼容无密钥基建的离线摆渡时，
    # 显式设置 GRANT_ALLOW_UNSIGNED=true（会在日志留痕：授权矩阵的"无来源证明"入口）。
    # 配置 GRANT_PUBKEY（验签公钥）后，无论本项如何设置，未签名包都不会被接受。
    GRANT_ALLOW_UNSIGNED: bool = False

    # W27 三类包（管控配置包 / 系统配置包 / 权限包）完整性校验。
    # 分层策略（详见 app/core/package_integrity.py 模块文档）：
    #   * checksum（SHA-256）**始终强制**，无需任何密钥基建；
    #   * 配置 PACKAGE_PUBKEY 后才**强制要求 Ed25519 签名**（fail-closed）；
    #     未配置时仅记录提示，仍做 checksum 校验 —— 避免"应用内刚生成、
    #     另一台机器带回"的常见现场流程被默认拒收。
    # 需要防"U 盘载体被替换"的部署：生成方配 PACKAGE_SIGNING_KEY，导入方配 PACKAGE_PUBKEY。
    PACKAGE_SIGNING_KEY: str = ""
    PACKAGE_PUBKEY: str = ""

    # 跨机 .rrs 数据包来源签名（独立于四类“人带包”的 PACKAGE_* 语义）：
    # 生成方配 SYNC_PACKAGE_SIGNING_KEY，导入方配 SYNC_PACKAGE_PUBKEY。
    # v1.19.8 起过渡期结束：默认拒绝未签名包；确需兼容旧链路时显式设 true。
    SYNC_PACKAGE_SIGNING_KEY: str = ""
    SYNC_PACKAGE_PUBKEY: str = ""
    SYNC_PACKAGE_ALLOW_UNSIGNED: bool = False

    # 账号开通包（P1）：开箱即用。
    # 默认开启；签发私钥在首次使用时自动生成并持久化到 runtime_secrets.json，
    # 不再要求现场配置环境变量（环境变量仍可覆盖，供高级部署托管密钥）。
    # 导入端默认不信任任何来源：包内嵌公钥只做完整性验签，来源信任由
    # “核对签发机指纹 + 确认导入”建立，成功后写入本机信任列表。
    ACCOUNT_PACKAGE_ENABLED: bool = True
    ACCOUNT_PACKAGE_SIGNING_KEY: str = ""
    ACCOUNT_PACKAGE_PUBKEY: str = ""
    ACCOUNT_PACKAGE_TTL_DAYS: int = 7
    ACCOUNT_PACKAGE_KDF_ITERATIONS: int = 600_000
    ACCOUNT_PACKAGE_MAX_ATTEMPTS: int = 5
    ACCOUNT_PACKAGE_MIN_PASSWORD: int = 12
    ACCOUNT_PACKAGE_CREDENTIAL_VALID_DAYS: int = 30
    # P4：失败尝试台账。MAX_ATTEMPTS<=0 关闭锁定；INTERVAL=0 关闭速率闸门。
    # 速率闸门只惩罚**连续失败**（成功即清零），不打断正常操作节奏。
    ACCOUNT_PACKAGE_LOCKOUT_MINUTES: int = 15
    ACCOUNT_PACKAGE_ATTEMPT_INTERVAL_SECONDS: float = 1.0

    # W27 P1：经费「不能自批」。
    # 默认 False = 禁止创建人审批自己创建的经费记录（财务内控 / 审计要求）。
    # 例外：超级管理员（单机部署的最终审核人）。
    # 若某部署确实只有一名操作员且必须自批，显式设为 True 并在审计说明中登记。
    FUND_ALLOW_SELF_APPROVAL: bool = False

    # 日志配置
    LOG_LEVEL: str = "INFO"
    LOG_FILE: str = "./logs/app.log"
    LOG_FORMAT: str = "json"
    LOG_ROTATION: str = "10 days"
    LOG_RETENTION: str = "30 days"
    LOG_MAX_SIZE_MB: int = 50  # 单个日志文件最大大小（MB）
    LOG_BACKUP_COUNT: int = 5  # 保留的日志备份文件数量
    # 自动/即时备份默认包含 uploads：否则恢复后数据库已回退、附件仍是新版本，
    # 会造成附件错挂/404。超大附件部署可显式设为 false 并自行做文件级备份。
    AUTO_BACKUP_INCLUDE_UPLOADS: bool = True

    # 文件上传配置
    UPLOAD_DIR: str = "./uploads"
    EXPORT_DIR: str = "./exports"  # 导出文件目录（cleanup.py 等模块使用）
    LOG_DIR: str = "./logs"  # 日志目录（cleanup.py 使用；与 LOG_FILE 同级目录）
    MAX_FILE_SIZE: int = 52428800  # 50MB
    ALLOWED_FILE_TYPES: str = "xlsx,xls,csv,pdf,jpg,jpeg,png,doc,docx,pptx"

    # 应用名称别名（email.py 等模块使用）
    APP_NAME: str = "帮扶管理信息系统"

    # 缓存配置
    CACHE_ENABLED: bool = True
    CACHE_DEFAULT_TTL: int = 3600
    CACHE_MAX_SIZE: int = 10000

    # 监控配置
    METRICS_ENABLED: bool = True
    METRICS_PORT: int = 9090
    HEALTH_CHECK_ENABLED: bool = True

    # 慢请求 / 慢 SQL 阈值（毫秒）—— P2-3 可观测性：
    # 超过阈值即记 WARNING 并进入环形缓冲，供 /metrics/performance-dashboard 暴露。
    # 可通过环境变量调优（运维排障时可临时下调以捕获长尾）。
    SLOW_API_MS: float = 500.0
    SLOW_SQL_MS: float = 200.0

    # ── 其余慢判定阈值统一收敛到 settings（P2-3 收尾）──
    # 默认值严格等于各模块此前的硬编码值，保证行为零变化；均可经同名环境变量调优。
    # RequestIDMiddleware：单请求耗时 > 该值（毫秒）即记 WARNING 慢请求日志。
    SLOW_REQUEST_THRESHOLD_MS: float = 2000.0
    # MetricsMiddleware：单请求耗时 > 该值（**秒**，注意单位）即计入慢请求列表，
    # 经 /system/monitor/api-stats 的 slow_requests / slow_threshold_seconds 暴露。
    SLOW_METRICS_THRESHOLD_SECONDS: float = 1.0

    # ── 离线模式总开关（默认开启＝完全离线单机部署）──
    # 为真时，所有外部通道（SMTP 邮件告警 / Webhook 告警）在入口处短路：
    # 不解析 DNS、不建连、不发 HTTP，仅记 INFO 日志并返回 False。
    # 现场若确需接入内网邮件/钉钉，显式设环境变量 OFFLINE_MODE=false 才放行。
    OFFLINE_MODE: bool = True

    # 告警配置
    ALERT_EMAIL_RECIPIENTS: Optional[List[str]] = None
    SMTP_HOST: Optional[str] = None
    SMTP_PORT: int = 587
    SMTP_USER: Optional[str] = None
    SMTP_PASSWORD: Optional[str] = None
    SMTP_FROM: Optional[str] = None
    # SMTP 连接/读写超时（秒）：邮件服务器挂起时避免无限阻塞（深审 #69）
    SMTP_TIMEOUT: int = 10
    ALERT_WEBHOOK_URL: Optional[str] = None
    ALERT_WEBHOOK_TYPE: str = "generic"  # generic, dingtalk, wecom

    # 启动时自动迁移（ALTER TABLE ADD COLUMN）
    # F1 迁移单轨化（架构评估 2026-09-12）：默认 False，schema 变更统一走
    # Alembic（编程式 upgrade head 在生产环境 fail-loud，见 main._run_alembic_upgrade）。
    # 历史背景：曾默认 True 作为旧库兜底，但与 Alembic 双轨并行已发生过
    # MultipleHeads 真实事故（commit 4c1ea8a0），双轨制是当前最大技术债。
    # 如遇极旧库升级兼容问题，可临时设 ENABLE_AUTO_MIGRATION=true 应急，
    # 并在完成 Alembic 补齐后立即关闭（勿长期双轨）。
    ENABLE_AUTO_MIGRATION: bool = False

    @property
    def CORS_ALLOWED_ORIGINS(self) -> List[str]:
        """获取CORS允许的源列表"""
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",")]

    @property
    def cors_origins_list(self) -> List[str]:
        """获取CORS允许的源列表 (别名)"""
        return self.CORS_ALLOWED_ORIGINS

    @property
    def CORS_ALLOWED_METHODS(self) -> List[str]:
        """获取CORS允许的方法列表"""
        return [method.strip().upper() for method in self.CORS_ALLOW_METHODS.split(",")]

    @property
    def cors_allow_methods_list(self) -> List[str]:
        """获取CORS允许的方法列表 (别名)"""
        return self.CORS_ALLOWED_METHODS

    @property
    def CORS_ALLOWED_HEADERS(self) -> List[str]:
        """获取CORS允许的头部列表"""
        return [header.strip() for header in self.CORS_ALLOW_HEADERS.split(",")]

    @property
    def cors_allow_headers_list(self) -> List[str]:
        """获取CORS允许的头部列表 (别名)"""
        return self.CORS_ALLOWED_HEADERS

    @property
    def allowed_file_types_list(self) -> List[str]:
        """获取允许的文件类型列表"""
        return [ftype.strip().lower() for ftype in self.ALLOWED_FILE_TYPES.split(",")]

    def _load_encrypted_secrets(self) -> None:
        """从加密文件加载密钥"""
        try:
            secrets_file = Path(self.SECRETS_FILE_PATH)
            master_key_file = Path(self.MASTER_KEY_PATH)

            if not secrets_file.exists() or not master_key_file.exists():
                import logging

                logging.getLogger(__name__).warning(
                    f"加密密钥文件不存在: {secrets_file} 或 {master_key_file}，回退到环境变量"
                )
                return

            # 读取主密钥
            with open(master_key_file, "r", encoding="utf-8") as f:
                master_key = f.read().strip()

            # 读取加密配置
            with open(secrets_file, "r", encoding="utf-8") as f:
                encrypted_config = _json.load(f)

            # 解密配置
            from app.utils.encryption import DataPackageEncryption

            encryptor = DataPackageEncryption.from_key_string(master_key)

            for key, encrypted_value in encrypted_config.items():
                try:
                    decrypted_value = encryptor.decrypt_data(encrypted_value.encode())
                    decrypted_str = decrypted_value.decode("utf-8")

                    # 覆盖配置值
                    if key == "SECRET_KEY":
                        self.SECRET_KEY = decrypted_str
                    elif key == "CSRF_SECRET_KEY":
                        self.CSRF_SECRET_KEY = decrypted_str
                    elif key == "SMTP_PASSWORD":
                        # 如果有 SMTP 配置，解密后设置
                        setattr(self, key, decrypted_str)
                    elif key == "DB_ENCRYPTION_KEY":
                        setattr(self, key, decrypted_str)

                except Exception as e:
                    import logging

                    logging.getLogger(__name__).error(f"解密密钥 {key} 失败: {e}")

        except Exception as e:
            import logging

            logging.getLogger(__name__).error(f"加载加密密钥失败: {e}，回退到环境变量")

    def _warn_missing_pass_code_secret(self) -> None:
        """ADR-0004：未配置 PASS_CODE_SECRET 的部署告警（启动期，仅 production）。

        PASS_CODE_SECRET 仍用于跨机器通行码的 HMAC 自验证（machine_code_service）。
        留空时回退到随安装包分发的内置常量密钥：单机可用，但多机 / 上下级 /
        介质传输部署应显式配置同一随机密钥，否则签发的通行码无法跨机校验。
        """
        if self.ENVIRONMENT == "production" and not self.PASS_CODE_SECRET:
            import logging

            logging.getLogger(__name__).warning(
                "PASS_CODE_SECRET 未配置：跨机器通行码校验将回退到内置常量密钥；"
                "多机 / 上下级 / 介质传输部署请在所有实例统一配置同一随机 PASS_CODE_SECRET。"
                "单机桌面开箱不受影响。"
            )

    def model_post_init(self, __context) -> None:
        """模型初始化后的钩子"""
        if self.USE_ENCRYPTED_SECRETS:
            self._load_encrypted_secrets()

        self._apply_production_security_baseline()
        self._warn_missing_pass_code_secret()
        self._resolve_runtime_paths()

    def _apply_production_security_baseline(self) -> None:
        """生产环境安全基线：强制关闭 SQL echo + 确保字段加密密钥可用。

        拆为独立方法：``model_post_init`` 决策点已达 C901 阈值（与
        ``_absolutize_sqlite_url`` 同理），两条基线各自独立。
        """
        # 安全基线：生产环境强制关闭 SQL echo，避免敏感数据（身份证/手机号/资金）
        # 落入日志。即使 .env 误配 DB_ECHO=true，生产环境也强制降级为 False。
        if self.ENVIRONMENT == "production" and self.DB_ECHO:
            import logging

            logging.getLogger(__name__).warning(
                "DB_ECHO 在生产环境被强制关闭（防止敏感信息泄露到日志）"
            )
            self.DB_ECHO = False

        # 安全基线：生产环境检查字段加密密钥是否为空（使用默认测试密钥是安全风险）
        if self.ENVIRONMENT == "production" and not self.ENCRYPTION_KEY:
            # 自动从运行时密钥存储加载或生成持久化密钥（每台机器独立随机生成，
            # 跨重启保持，位于用户数据目录），避免使用任何硬编码默认密钥。
            try:
                from app.utils.runtime_secrets import get_or_create_secret

                self.ENCRYPTION_KEY = get_or_create_secret(
                    "ENCRYPTION_FERNET_KEY",
                    generate=lambda: _generate_fernet_key(),
                    # 静态数据加密密钥必须真实落盘：拿一次性进程内密钥顶替，
                    # 重启后历史密文全部不可解（深审 critical）。
                    require_persisted=True,
                )
            except Exception as exc:
                import logging

                logging.getLogger(__name__).warning(
                    "ENCRYPTION_KEY 未配置且自动生成失败（%s），字段加密将使用进程内随机密钥——"
                    "重启后历史密文可能无法解密，请尽快通过环境变量或 .env 配置 ENCRYPTION_KEY",
                    exc,
                )

    def _resolve_control_plane_paths(self, data_dir: str) -> None:
        """控制面/空间目录：空值按数据目录派生；相对 sqlite URL 归一到数据目录。"""
        import os as _os

        if not self.CONTROL_DATABASE_URL:
            self.CONTROL_DATABASE_URL = (
                "sqlite:///" + _get_default_control_dir().replace("\\", "/") + "/control.db"
            )
        elif self.CONTROL_DATABASE_URL.startswith("sqlite:///./"):
            self.CONTROL_DATABASE_URL = _absolutize_sqlite_url(
                self.CONTROL_DATABASE_URL, data_dir
            )
        if not self.SPACES_DIR or not _os.path.isabs(self.SPACES_DIR):
            self.SPACES_DIR = _get_default_spaces_dir()
        if not self.PII_IMPORT_TMP_DIR or not _os.path.isabs(self.PII_IMPORT_TMP_DIR):
            self.PII_IMPORT_TMP_DIR = _get_default_pii_import_tmp_dir()
        # 麒麟离线重置通知路径：部署模板（kylin.env）显式覆盖为 /opt 与
        # /var/lib 固定路径；开发/桌面/测试环境回落到用户数据目录，避免
        # 默认指向只读或他机固定路径。
        if not self.RESET_PASSWORD_NOTICE_FILE or not _os.path.isabs(
            self.RESET_PASSWORD_NOTICE_FILE
        ):
            self.RESET_PASSWORD_NOTICE_FILE = f"{data_dir}/reset-password.txt"
        if not self.RESET_PASSWORD_NOTICE_META or not _os.path.isabs(
            self.RESET_PASSWORD_NOTICE_META
        ):
            self.RESET_PASSWORD_NOTICE_META = f"{data_dir}/reset-password.meta"
        if not self.RESET_PASSWORD_CONSUMED_MARKER or not _os.path.isabs(
            self.RESET_PASSWORD_CONSUMED_MARKER
        ):
            self.RESET_PASSWORD_CONSUMED_MARKER = f"{data_dir}/reset-password.consumed"
        if not self.RESET_PASSWORD_STAGING_FILE or not _os.path.isabs(
            self.RESET_PASSWORD_STAGING_FILE
        ):
            self.RESET_PASSWORD_STAGING_FILE = f"{data_dir}/reset-password.staging"

    def _resolve_runtime_paths(self) -> None:
        """把相对默认路径归一到用户数据目录（Windows 安装版 Program Files 只读）。"""
        # 动态设置数据目录路径（解决 Windows 安装版权限问题）
        # 首先获取默认数据目录，供后续使用
        data_dir = _get_default_data_dir()

        # 如果 DATABASE_URL 为空或相对路径，使用动态计算的数据目录
        if not self.DATABASE_URL:
            self.DATABASE_URL = _get_default_database_url()
        elif self.DATABASE_URL.startswith("sqlite:///./"):
            # 替换相对路径为绝对路径（剥离规则见 _absolutize_sqlite_url）
            self.DATABASE_URL = _absolutize_sqlite_url(self.DATABASE_URL, data_dir)

        self._resolve_control_plane_paths(data_dir)

        # 动态设置其他路径（如果不是绝对路径或环境变量已设置）
        if self.CACHE_DIR.startswith("./"):
            self.CACHE_DIR = f"{data_dir}/cache"
        if self.LOG_DIR.startswith("./"):
            # 日志也放在用户数据目录下
            if getattr(sys, "frozen", False):
                self.LOG_DIR = f"{data_dir}/logs"
                # W18-offline P0-1：仅当 LOG_FILE 也仍是相对默认值时才改写。
                # 历史缺陷：打包态无条件覆盖 LOG_FILE —— Electron 主进程经环境变量
                # 注入的真实日志路径（userData/logs/app.log）被这里改写到
                # LOCALAPPDATA/bumofu-assistance/data/logs，导致诊断包、修复引导页、
                # 文档四处全部指向不存在的文件（现场首次装机失败时唯一的自助通道失效）。
                # Electron 注入时 LOG_FILE 是绝对路径，不会进入本分支。
                if self.LOG_FILE.startswith("./"):
                    self.LOG_FILE = f"{data_dir}/logs/app.log"
        if self.UPLOAD_DIR.startswith("./"):
            self.UPLOAD_DIR = _get_default_uploads_dir()
        if self.EXPORT_DIR.startswith("./"):
            self.EXPORT_DIR = _get_default_exports_dir()
        # 额外安全网：如果 UPLOAD_DIR 仍然是相对路径（如 env var 设为 "uploads"），
        # 转换为绝对路径，避免在 Program Files 等只读目录下创建文件夹失败
        import os as _os
        if self.UPLOAD_DIR and not _os.path.isabs(self.UPLOAD_DIR):
            self.UPLOAD_DIR = _get_default_uploads_dir()
        if self.EXPORT_DIR and not _os.path.isabs(self.EXPORT_DIR):
            self.EXPORT_DIR = _get_default_exports_dir()
        if self.CACHE_DIR and not _os.path.isabs(self.CACHE_DIR):
            self.CACHE_DIR = _get_default_cache_dir()


# SECRET_KEY 安全校验：
# 无论 production 还是 dev，如果 SECRET_KEY 为空则自动生成并持久化到 runtime_secrets.json。
# 这避免了因 .env 文件路径不匹配（如从 backend/ 目录启动时找不到根目录 .env）导致启动崩溃。
from app.utils.runtime_secrets import ensure_runtime_secrets  # noqa: E402


def _generate_fernet_key() -> str:
    """生成 Fernet 格式密钥（延迟导入 cryptography，避免模块加载顺序问题）"""
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode()


ensure_runtime_secrets()

# 全局设置实例（在 ensure_runtime_secrets 之后实例化，确保能读取到环境变量）
settings = Settings()
