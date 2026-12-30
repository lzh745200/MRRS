"""统一文件上传/下载工具 — 消除各模块重复的附件处理逻辑。

所有模块（经费、学校、帮扶村、政策、通用上传等）的附件上传下载统一使用
此模块，确保安全校验、路径处理、审计日志、内容去重的一致性。

三套历史实现已收口到本模块（P2-2）：
1. ``app/api/v1/files.py``（``POST /files/upload``）：分块流式 + 413 + 图片
   magic 嗅探 + 扩展名白名单；
2. 本模块 ``save_upload_file``：一次性读全量 + 400；
3. ``app/api/v1/policy.py``（``POST /policies/{id}/upload``）：一次性读全量。

统一后的核心能力（``save_upload_file``）：
- **分块流式落盘**（默认 8MB/块）：超大文件不会先把内存吃满再被拒；
- **滚动大小校验**：超限立即停写并删除残片（零磁盘残留）；
- **图片 magic 头嗅探**（可选，``enforce_image_magic``）：防改名绕过；
- **路径安全**：``sub_dir`` 归一化，禁止 ``..`` 路径穿越；
- **内容去重**（可选，传 ``db`` 时启用）：边写边算 SHA-256，命中
  ``FileBlob`` 则复用物理文件并累加引用计数。

使用方式：
    from app.utils.upload_helper import save_upload_file, get_attachment_response

    # 上传（无业务绑定，仅落盘）
    file_info = await save_upload_file(
        file=upload_file,
        sub_dir="funds/123",
        allowed_extensions=["pdf", "doc", "docx"],
    )
    # file_info = {"file_name", "file_path", "file_size", "file_type", "url", "sha256"}

    # 上传（启用内容去重，需传入 DB 会话）
    file_info = await save_upload_file(file, "funds/1", db=db)

    # 删除（引用计数感知；无 db 时维持原有直接删除语义）
    delete_attachment_file(file_info["file_path"], db=db)

    # 下载
    return get_attachment_response(file_path=file_info["file_path"], filename=file_info["file_name"])
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import uuid
from typing import Callable, Iterable, Optional, Set, cast

from fastapi import HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.async_utils import run_in_thread
from app.core.config import settings
from app.core.transaction import safe_commit
from app.models.file_blob import FileBlob

logger = logging.getLogger(__name__)

# ── 分块落盘粒度（8MB，与 backup upload-restore / files.py 约定一致）──
UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024

# ── R2 第二层：内存内读取的分块粒度（1MB）──
# 端点需要"整包入内存"（解析 xlsx/zip/JSON）时，用 read_upload_with_limit 替代
# 一次性 `await file.read()`——后者先物化全量再校验，峰值不可控（单请求 OOM）。
MEMORY_READ_CHUNK_SIZE = 1024 * 1024

# ── R2 第三层：ZIP 解压体积上限（防高压缩比"压缩炸弹"）──
# 1MB 的 deflate 包可膨胀到数十 GB；容器体积合规不等于解压后合规，
# 故对 ZipInfo.file_size 求和设上限（与 data 包 200MB 业务口径一致）。
ZIP_MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024

# ── 默认允许的文件扩展名 ──
DEFAULT_ALLOWED_EXTENSIONS: Set[str] = {
    "pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx",
    "txt", "zip", "rar", "jpg", "jpeg", "png", "gif", "bmp",
}

# ── 图片 magic 头（防改名绕过；取自历史 files.py，逐字节等价）──
# 注意: svg 不在白名单（可含脚本导致存储型 XSS），故此处不含 svg 规则。
_IMAGE_MAGIC = {
    # jpeg/jpe 与 jpg 同族（同一 magic），DEFAULT_ALLOWED_EXTENSIONS 同时放行
    # jpg 与 jpeg —— 漏登记 jpeg 会让 .jpeg 跳过嗅探（深审 #7）。
    "jpg": [b"\xff\xd8\xff"],
    "jpeg": [b"\xff\xd8\xff"],
    "jpe": [b"\xff\xd8\xff"],
    "png": [b"\x89PNG\r\n\x1a\n"],
    "gif": [b"GIF87a", b"GIF89a"],
    "bmp": [b"BM"],
    "webp": [b"RIFF"],
}


def _validate_upload_extension(ext: str, allowed: Iterable[str], status_code: int) -> None:
    """扩展名必填 + 白名单校验（2026-11-07 深审 P1）。

    历史行为在 ``ext == ""`` 时直接跳过白名单，配合 Windows 的尾点规范化
    （``payload.`` → ``payload``，或 ``payload.js.`` → ``payload.js``）可把
    HTML/JS 送进公开的 ``/uploads`` 静态目录。这里改为显式拒绝无扩展名。
    """
    ext = (ext or "").lower().lstrip(".")
    allowed_set = {e.lower().lstrip(".") for e in allowed}
    if not ext:
        raise HTTPException(status_code=status_code, detail="文件必须包含扩展名")
    if ext not in allowed_set:
        raise HTTPException(status_code=status_code, detail=f"不支持的文件类型: .{ext}")


def _safe_extension(filename: str) -> str:
    """提取文件扩展名（小写、去点）；无扩展名返回空串。"""
    if not filename or "." not in filename:
        return ""
    return filename.rsplit(".", 1)[-1].lower()


def _remove_quietly(path: str) -> None:
    """尽力删除拒绝路径上已写出的文件残片（零磁盘残留）。"""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:  # pragma: no cover - 删除失败不影响拒绝语义
        logger.warning("清理上传残片失败: %s", path, exc_info=True)


def _sanitize_sub_dir(sub_dir: str) -> str:
    """归一化上传子目录，禁止路径穿越（``..``）。

    逐段清洗：丢弃空段、``.``、``..``，仅保留字母/数字/下划线/连字符/点。
    """
    parts = []
    for seg in (sub_dir or "").replace("\\", "/").split("/"):
        seg = seg.strip()
        if not seg or seg in (".", ".."):
            continue
        cleaned = "".join(c for c in seg if c.isalnum() or c in "-_.")
        if cleaned and cleaned not in (".", ".."):
            parts.append(cleaned)
    return "/".join(parts)


def _sanitize_file_name(name: str, fallback: str = "upload") -> str:
    """净化客户端提供的文件名，禁止路径穿越。

    multipart 的 filename 完全由客户端控制，可能含目录分隔符、盘符或 .. 段
    （如 "x/../../../etc/cron.d/evil"）。直接拼进 os.path.join 会逃出上传目录，
    因此这里只保留基名，并过滤分隔符与控制字符；结果为空时回退 fallback。
    """
    base = (name or "").replace("\\", "/").split("/")[-1].strip()
    cleaned = "".join(c for c in base if c.isprintable() and c not in "\x00/\\:")
    cleaned = cleaned.lstrip(".").strip()
    # 2026-11-07 深审 P1：Windows 会规范化尾点/尾空格（payload.js. → payload.js），
    # 若不在入口剥掉，白名单校验的扩展名与实际落盘/静态托管的扩展名会不一致，
    # 形成「无扩展名放行 → 实际以 .js/.html 提供」的绕过链。
    cleaned = cleaned.rstrip(". ").strip()
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


def _normalize_path(path: str) -> str:
    """归一化为绝对路径（用于 FileBlob 路径比对）。"""
    return os.path.normpath(os.path.abspath(path))


def _register_or_reuse_blob(
    db: Session,
    sha256: str,
    file_path: str,
    size: int,
) -> Optional[FileBlob]:
    """登记或复用 ``FileBlob`` 记录，返回权威 blob。

    行为：
    - 命中且物理文件仍存在 → ``ref_count += 1``，返回既有记录（调用方复用其 path）；
    - 命中但物理文件缺失 → 以本次写入为准修复 ``path``/``size`` 并 ``ref_count += 1``；
    - 未命中 → 插入新记录（``ref_count=1``）；
    - 并发插入冲突（唯一约束） → 回滚后重查复用；
    - DB 异常 → 返回 ``None``（调用方保留本次写入的文件，不因去重失败而整体失败）。

    Returns:
        命中/新建的 ``FileBlob``；无法登记时返回 ``None``。
    """
    try:
        existing = db.query(FileBlob).filter(FileBlob.sha256 == sha256).first()
    except Exception:  # pragma: no cover - 防御性兜底（正常 SQLAlchemy 不抛）
        logger.warning("查询 FileBlob 失败，跳过去重: sha256=%s", sha256, exc_info=True)
        return None

    if isinstance(existing, FileBlob):
        # 命中：物理文件仍在 → 复用既有路径；缺失 → 以本次写入为准修复路径
        if not (existing.path and os.path.exists(existing.path)):
            existing.path = file_path
            existing.size = size
        existing.ref_count = (existing.ref_count or 0) + 1
        safe_commit(db)
        return existing

    blob = FileBlob(sha256=sha256, path=file_path, size=size, ref_count=1)
    db.add(blob)
    try:
        safe_commit(db)
        return blob
    except IntegrityError:
        # 并发插入同一内容：safe_commit 已 rollback，重查复用已存在记录
        winner = db.query(FileBlob).filter(FileBlob.sha256 == sha256).first()
        if isinstance(winner, FileBlob):
            return winner
        return None


async def read_upload_with_limit(
    file: UploadFile,
    max_bytes: int,
    *,
    chunk_size: int = MEMORY_READ_CHUNK_SIZE,
    status_code: int = status.HTTP_413_CONTENT_TOO_LARGE,
    limit_label: Optional[str] = None,
    error_detail: Optional[str] = None,
) -> bytes:
    """分块读取上传文件并按**累计字节**限长（R2 第二层）。

    背景：端点侧历史写法 ``await file.read()`` 先把整个 SpooledTemporaryFile
    物化进内存，再比较 ``len(content)`` —— 校验只能"拒绝请求"，无法阻止内存
    峰值（单机离线部署下单请求即可 OOM，整个应用不可用）。

    本函数边读边累计，一旦超限立即停止读取并抛异常，峰值约为 ``max_bytes``
    量级而非"文件真实大小"。

    Args:
        file: FastAPI ``UploadFile``
        max_bytes: 允许的最大字节数（含）
        chunk_size: 单次读取粒度（默认 1MB）
        status_code: 超限状态码（默认 413）
        limit_label: 超限提示中的业务名（如 ``"导入文件"``），缺省时按 MB 描述
        error_detail: 超限时**原样使用**的 detail 文案（用于保持既有接口
            语义与错误码，例如头像 400「头像文件不能超过 2MB」）

    Returns:
        完整文件内容（``bytes``）

    Raises:
        HTTPException: 累计字节超过 ``max_bytes``（``status_code``，默认 413）
    """
    total = 0
    chunks: list = []
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            detail = error_detail or (
                f"{limit_label or '文件'}超过大小限制（{max_bytes // (1024 * 1024)}MB）"
            )
            raise HTTPException(status_code=status_code, detail=detail)
        chunks.append(chunk)
        if len(chunk) < chunk_size:
            # 短读即 EOF：FastAPI 的 UploadFile 背后是已落盘的 SpooledTemporaryFile，
            # 除末块外 read(n) 必返回 n 字节。此判断同时让"固定返回值"的测试替身
            # （AsyncMock(return_value=...)）不会被视为无限流而误报超限。
            break
    return b"".join(chunks)


def zip_total_uncompressed_size(zf) -> int:
    """累加 ZIP 内所有成员的**解压后**大小（R2 第三层）。

    用于在真正解压前识别"压缩炸弹"：deflate 高压缩比样本容器体积合规，
    解压后可达数十 GB，直接 ``zf.read`` / ``load_workbook`` 会耗尽内存与磁盘。

    Args:
        zf: 已打开的 ``zipfile.ZipFile``

    Returns:
        所有成员 ``ZipInfo.file_size`` 之和（字节）
    """
    return sum(int(getattr(info, "file_size", 0) or 0) for info in zf.infolist())


def ensure_zip_within_limit(zf, max_bytes: Optional[int] = None) -> int:
    """校验 ZIP 解压后总体积；超限抛 413（R2 第三层）。

    Args:
        max_bytes: 上限；``None`` 时读取模块常量 ``ZIP_MAX_UNCOMPRESSED_BYTES``
            （运行期解析而非默认参数绑定，便于测试注入小阈值）

    Returns:
        解压后总体积（字节），便于调用方记录日志。
    """
    if max_bytes is None:
        max_bytes = ZIP_MAX_UNCOMPRESSED_BYTES
    total = zip_total_uncompressed_size(zf)
    if total > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"压缩包解压后体积超过限制（{max_bytes // (1024 * 1024)}MB）",
        )
    return total


def read_zip_member(
    zf, name: str, max_bytes: Optional[int] = None
) -> bytes:
    """限长读取单个 ZIP 成员（R2 第三层）。

    ``zf.read(name)`` 会把成员**解压后**完整物化进内存，高压缩比成员单条即可
    撑爆进程；此处先按 ``ZipInfo.file_size`` 预检再读取（声明值不可信时
    由 ``ensure_zip_within_limit`` 的总量闸门兜底）。

    Raises:
        KeyError: 成员不存在（保持 ``ZipFile.read`` 的既有语义）
        HTTPException: 成员解压后体积超限（413）
    """
    if max_bytes is None:
        max_bytes = ZIP_MAX_UNCOMPRESSED_BYTES
    info = zf.getinfo(name)  # 成员缺失时抛 KeyError，与 zf.read 行为一致
    size = int(getattr(info, "file_size", 0) or 0)
    if size > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"压缩包成员 {name} 解压后超过限制（{max_bytes // (1024 * 1024)}MB）",
        )
    # R61: 中央目录声明的 file_size 不可信（可伪造），必须按实际解压字节数逐块计数。
    chunks: list[bytes] = []
    total = 0
    with zf.open(name) as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not isinstance(chunk, (bytes, bytearray)):
                # 测试替身/非真实文件对象的兼容：其 read() 可能返回 Mock（真值且
                # len()==0），逐块循环会永不终止（R61 实测曾把 pytest 拖到 11GB）。
                # 此时回退到一次性读取，保持 ``zf.read`` 的既有语义。
                return zf.read(name)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail=f"压缩包成员 {name} 实际解压后超过限制（{max_bytes // (1024 * 1024)}MB）",
                )
            chunks.append(chunk)
    return b"".join(chunks)


async def save_upload_file(
    file: UploadFile,
    sub_dir: str,
    *,
    allowed_extensions: Optional[Iterable[str]] = None,
    max_size: Optional[int] = None,
    size_status_code: int = status.HTTP_400_BAD_REQUEST,
    type_status_code: int = status.HTTP_400_BAD_REQUEST,
    enforce_image_magic: bool = False,
    chunk_size: Optional[int] = None,
    name_generator: Optional[Callable[[str, str], str]] = None,
    db: Optional[Session] = None,
) -> dict:
    """统一的文件上传保存逻辑（分块流式 + 去重）。

    Args:
        file: FastAPI ``UploadFile`` 对象
        sub_dir: 上传子目录（如 ``"funds/123"``、``"generic/policies"``、``"policies"``）
        allowed_extensions: 允许的扩展名集合；``None`` 则使用
            ``settings.allowed_file_types_list + DEFAULT_ALLOWED_EXTENSIONS``
        max_size: 最大文件大小（字节）；``None`` 则使用 ``settings.MAX_FILE_SIZE``
        size_status_code: 大小超限时返回的状态码（默认 400；``/files/upload`` 传 413）
        type_status_code: 类型不允许 / magic 不匹配时的状态码（默认 400）
        enforce_image_magic: 是否对图片扩展名做真实文件头嗅探（默认关闭以兼容历史调用方）
        chunk_size: 分块粒度；``None`` 则使用本模块 ``UPLOAD_CHUNK_SIZE``
        name_generator: 自定义唯一文件名生成器 ``(原始文件名, 扩展名) -> 文件名``；
            ``None`` 则使用 ``"{uuid12}_{原始文件名}"``
        db: DB 会话。提供时启用内容去重（``FileBlob`` 登记 / 复用）；``None`` 时仅落盘

    Returns:
        dict: ``{"file_name", "file_path", "file_size", "file_type", "url", "sha256"}``

    Raises:
        HTTPException: 文件大小超限 / 类型不允许 / 内容与扩展名不匹配 / 写入失败
    """
    _max_size = max_size if max_size is not None else settings.MAX_FILE_SIZE
    _chunk = chunk_size if chunk_size else UPLOAD_CHUNK_SIZE

    orig_name = _sanitize_file_name(file.filename or "unknown")
    ext = _safe_extension(orig_name)

    # 1. 类型校验（先校验再落盘，避免无谓写盘）——无扩展名时跳过（向后兼容）
    if allowed_extensions is None:
        _allowed = list(settings.allowed_file_types_list) + list(DEFAULT_ALLOWED_EXTENSIONS)
    else:
        _allowed = list(allowed_extensions)
    _validate_upload_extension(ext, _allowed, type_status_code)

    # 2. 存储目录（归一化 + 绝对路径，防路径遍历）
    # 恢复空间必须写入自己的 uploads；默认空间保留读取本模块 settings 的旧行为，
    # 兼容既有单测对 uh.settings 的局部替换。
    from app.core.space_context import get_current_space_id

    if get_current_space_id() != "default":
        from app.utils.paths import get_runtime_uploads_path

        base_upload = os.path.abspath(str(get_runtime_uploads_path()))
    else:
        base_upload = os.path.abspath(settings.UPLOAD_DIR)
    safe_dir = _sanitize_sub_dir(sub_dir)
    upload_dir = os.path.join(base_upload, safe_dir) if safe_dir else base_upload
    os.makedirs(upload_dir, exist_ok=True)

    # 3. 唯一文件名（保留原始扩展名 / 允许调用方自定义命名）
    if name_generator is not None:
        unique_name = name_generator(orig_name, ext)
    else:
        unique_name = f"{uuid.uuid4().hex[:12]}_{orig_name}"
    file_path = os.path.join(upload_dir, _sanitize_file_name(unique_name))
    # 纵深防御：任何情况下落盘路径都必须位于上传根目录内
    if os.path.commonpath([_normalize_path(file_path), base_upload]) != _normalize_path(base_upload):
        raise HTTPException(status_code=type_status_code, detail="非法的文件名")

    # 4. 分块流式落盘 + 滚动大小校验 + 边写边算 sha256
    written = 0
    head = b""
    digest = hashlib.sha256()
    try:
        with open(file_path, "wb") as fh:
            while True:
                chunk = await file.read(_chunk)
                if not chunk:
                    break
                if not head:
                    head = chunk[:16]
                written += len(chunk)
                if written > _max_size:
                    raise HTTPException(
                        status_code=size_status_code,
                        detail=f"文件大小超过限制({_max_size // 1048576}MB)",
                    )
                digest.update(chunk)
                await run_in_thread(fh.write, chunk)
    except HTTPException:
        _remove_quietly(file_path)
        raise
    except OSError as e:
        _remove_quietly(file_path)
        logger.error("文件写入失败: %s, 原因: %s", file_path, e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="文件上传失败，请重试",
        )

    # 5. 内容嗅探: 图片扩展名必须匹配真实文件头(防改名绕过)
    if enforce_image_magic and ext in _IMAGE_MAGIC:
        if not any(head.startswith(magic) for magic in _IMAGE_MAGIC[ext]):
            _remove_quietly(file_path)
            raise HTTPException(
                status_code=type_status_code,
                detail=f"文件内容与扩展名 .{ext} 不匹配",
            )

    sha256 = digest.hexdigest()

    # 6. 内容去重（仅在提供 DB 会话时启用）
    if db is not None:
        reused = _register_or_reuse_blob(db, sha256, file_path, written)
        if reused is not None and _normalize_path(cast(str, reused.path)) != _normalize_path(file_path):
            # 命中已有内容：丢弃本次写入的副本，复用既有物理文件
            _remove_quietly(file_path)
            file_path = cast(str, reused.path)
            written = reused.size if reused.size is not None else written

    # 7. 相对 URL（静态挂载在 /uploads 下）
    rel_path = os.path.relpath(file_path, base_upload).replace(os.sep, "/")
    url = f"/uploads/{rel_path}"

    return {
        "file_name": orig_name,
        "file_path": file_path,
        "file_size": written,
        # 2026-11-07 深审 P1：MIME 由服务端按落盘扩展名判定，不再信任客户端
        # content_type（客户端可声明 text/html 让公开 /uploads 以 HTML 执行）。
        "file_type": mimetypes.guess_type(orig_name)[0] or "application/octet-stream",
        "url": url,
        "sha256": sha256,
    }


def get_attachment_response(
    file_path: str,
    filename: str,
    media_type: Optional[str] = None,
    *,
    inline: bool = False,
) -> FileResponse:
    """统一的文件下载响应。

    Args:
        file_path: 文件绝对路径
        filename: 下载时显示的文件名
        media_type: MIME 类型，None 则自动推断
        inline: True 则使用 inline 模式（浏览器内预览），False 则 attachment 下载

    Returns:
        FileResponse

    Raises:
        HTTPException: 文件不存在
    """
    if not os.path.exists(file_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="附件文件不存在",
        )

    import mimetypes
    if not media_type:
        media_type, _ = mimetypes.guess_type(file_path)
        if not media_type:
            media_type = "application/octet-stream"

    headers = {}
    if inline:
        headers["Content-Disposition"] = f"inline; filename*=UTF-8''{filename}"

    return FileResponse(
        path=file_path,
        filename=filename,
        media_type=media_type,
        headers=headers if headers else None,
    )


def _lookup_blob(db: Session, file_path: str) -> Optional[FileBlob]:
    """按物理路径查 ``FileBlob``（精确匹配优先，归一化路径兜底）。"""
    blob = db.query(FileBlob).filter(FileBlob.path == file_path).first()
    if not isinstance(blob, FileBlob):
        # 兼容存储路径归一化差异（绝对/相对、分隔符）
        blob = db.query(FileBlob).filter(FileBlob.path == _normalize_path(file_path)).first()
    return blob if isinstance(blob, FileBlob) else None


def delete_attachment_file(file_path: str, db: Optional[Session] = None) -> bool:
    """安全删除磁盘文件（引用计数感知）。

    放在 DB commit 之后调用，即使文件删除失败也不影响数据库操作。

    引用计数语义（``db`` 提供且命中 ``FileBlob`` 时）：
    - ``ref_count > 0``（仍有引用）→ 仅递减并提交，物理文件保留，返回 ``False``；
    - ``ref_count == 0`` → 删除 ``FileBlob`` 行 + 物理文件，返回删除结果。

    未命中 ``FileBlob``（历史文件 / 未提供 ``db``）→ 维持原有「直接删物理文件」
    语义，行为与改造前完全一致。

    Args:
        file_path: 物理文件路径
        db: 可选的 DB 会话（提供时启用引用计数）

    Returns:
        True 如果物理文件被删除，False 如果文件不存在 / 保留 / 删除失败
    """
    if not file_path or not os.path.exists(file_path):
        return False

    if db is not None:
        try:
            blob = _lookup_blob(db, file_path)
        except Exception:  # pragma: no cover - 防御性兜底（DB 异常不阻塞删除）
            logger.warning("查询 FileBlob 失败，按直接删除处理: %s", file_path, exc_info=True)
            blob = None
        if blob is not None:
            blob.ref_count = (blob.ref_count or 0) - 1
            if blob.ref_count > 0:
                safe_commit(db)
                return False
            db.delete(blob)
            safe_commit(db)

    try:
        os.remove(file_path)
        return True
    except OSError as e:
        logger.warning("删除文件失败: %s, 原因: %s", file_path, e)
        return False
