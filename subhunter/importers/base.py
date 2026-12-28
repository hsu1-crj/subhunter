"""importer 公共入口：格式嗅探与分发。

为什么 sniff 基于内容特征而非文件后缀：导出文件名因平台版本而异，
而后缀（.zip/.csv/.xlsx）在支付宝与微信之间并不区分。
"""

from __future__ import annotations

import zipfile
from datetime import date, datetime
from io import BytesIO
from pathlib import Path

from subhunter import models

SUPPORTED_SOURCES: tuple[str, ...] = (models.SOURCE_ALIPAY, models.SOURCE_WECHAT)

# 内容/内部文件名特征词（嗅探依据，两个来源互斥）
_ALIPAY_MARKERS = ("支付宝交易记录明细查询", "开具交易流水证明", "交易订单号")
_WECHAT_MARKERS = ("微信支付账单明细", "交易单号")

SUPPORTED_FEATURES = (
    "  - alipay：支付宝「开具交易流水证明」密码 zip（内为 GBK CSV），"
    "或旧版桌面导出「支付宝交易记录明细查询」CSV/zip；\n"
    "  - wechat：微信支付密码 zip（内为 xlsx 或含「微信支付账单明细」的 CSV）；\n"
    "  - App Store 购买记录和邮件收据不支持直接导入；其他格式也不支持。"
)


def parse_charge_time(raw: str) -> tuple[date, datetime | None]:
    """解析账单中的本地日期与可选时间；仅日期的记录不推断为午夜。"""
    if " " not in raw:
        return datetime.strptime(raw, "%Y-%m-%d").date(), None
    if "." in raw:
        fmt = "%Y-%m-%d %H:%M:%S.%f"
    elif raw.count(":") == 1:
        fmt = "%Y-%m-%d %H:%M"
    else:
        fmt = "%Y-%m-%d %H:%M:%S"
    charged_at = datetime.strptime(raw, fmt)
    return charged_at.date(), charged_at


class InvalidTransactionIdError(Exception):
    """有效交易行缺少无损、稳定的文本单号，整文件拒绝导入。"""


def stable_txn_id(raw: str) -> str:
    try:
        return models.normalize_txn_id(raw)
    except ValueError as exc:
        raise InvalidTransactionIdError(str(exc)) from exc


class UnsupportedBillError(Exception):
    """无法识别的账单格式。报错必须可操作：列出支持的来源与特征（AGENTS.md §7.4）。"""

    def __init__(self, path: Path, detail: str = "") -> None:
        msg = f"无法识别账单格式：{path}\n{detail}\n支持的来源与特征：\n{SUPPORTED_FEATURES}"
        super().__init__(msg)


class ZipPasswordError(Exception):
    """ZIP 密码错误或缺失。提示回开具记录页查看（AGENTS.md §7.4：错误可操作）。"""

    MESSAGE = (
        "ZIP 密码错误或未提供。请检查密码后重试（subhunter import <文件> --password <密码>）：\n"
        "  - 支付宝账单：回支付宝 App → 我的 → 账单 → 开具记录 页查看解压密码；\n"
        "  - 微信账单：回微信 App → 我 → 服务 → 钱包 → 账单 → 开具记录 页查看解压密码。"
    )

    def __init__(self, path: Path | None = None) -> None:
        prefix = f"{path}：\n" if path else ""
        super().__init__(prefix + self.MESSAGE)


def _decode_sniff(data: bytes) -> str | None:
    for enc in ("utf-8-sig", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def is_xlsx_zip(data: bytes) -> bool:
    """判断 bytes 是否为 xlsx 本体（xlsx 本质是 zip，含 [Content_Types].xml / xl/ 成员）。"""
    if data[:2] != b"PK":
        return False
    try:
        with zipfile.ZipFile(BytesIO(data)) as zf:
            names = zf.namelist()
    except zipfile.BadZipFile:
        return False
    return "[Content_Types].xml" in names or any(n.startswith("xl/") for n in names)


def sniff(path: Path) -> str | None:
    """识别账单来源，返回 "alipay"/"wechat"/None（未知）。

    优先读内容特征；加密 zip 读不到内容时退化为内部文件名特征
    （zip 的文件名存储在加密区之外，无需密码即可读取）。
    """
    try:
        head = path.read_bytes()[:2]
    except OSError:
        return None
    if head == b"PK":
        return _sniff_zip(path)
    # 明文 CSV/xlsx：xlsx 无法逐字节解码，不在明文支持范围
    text = _decode_sniff(path.read_bytes()[:65536])
    if text is None:
        return None
    return _sniff_text(text)


def _sniff_text(text: str) -> str | None:
    if any(m in text for m in _WECHAT_MARKERS[:1]):  # 「微信支付账单明细」最稳
        return models.SOURCE_WECHAT
    if any(m in text for m in _ALIPAY_MARKERS):
        return models.SOURCE_ALIPAY
    # 微信 CSV 特征词兜底（避开与支付宝共有的「交易时间」）
    if "交易单号" in text and "微信支付" in text:
        return models.SOURCE_WECHAT
    return None


def _sniff_zip(path: Path) -> str | None:
    try:
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if not (info.flag_bits & 0x1):  # 未加密：读内容判定
                    text = _decode_sniff(zf.read(info)[:65536])
                    if text:
                        got = _sniff_text(text)
                        if got:
                            return got
                # 加密或内容无法判定：内部文件名特征（.xlsx 只出现在微信账单里）
                name = info.filename
                if "微信支付" in name or "微信" in name or name.lower().endswith(".xlsx"):
                    return models.SOURCE_WECHAT
                if "支付宝" in name or name.lower().endswith(".csv"):
                    return models.SOURCE_ALIPAY
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError):
        return None
    return None


def read_member(path: Path, password: str | None, predicate) -> bytes:
    """读取 zip 内第一个匹配 predicate(文件名) 的成员；统一转译密码/格式错误。

    支付宝与微信账单 zip 结构一致（单成员），差别只在成员格式，故共用此入口。
    """
    pwd = password.encode("utf-8") if password else None
    try:
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.is_dir() or not predicate(info.filename):
                    continue
                return zf.read(info, pwd=pwd)
    except zipfile.BadZipFile as e:
        raise UnsupportedBillError(path, f"不是合法的 zip 文件：{e}") from e
    except RuntimeError as e:
        # stdlib 对密码错/缺统一抛 RuntimeError("Bad password ..."/"... password required")
        if "password" in str(e):
            raise ZipPasswordError(path) from e
        raise UnsupportedBillError(path, str(e)) from e
    except NotImplementedError as e:  # AES 等不支持的传统加密变体
        raise UnsupportedBillError(path, str(e)) from e
    return b""


def load(path: Path, password: str | None = None) -> list:
    """嗅探后分发到具体导入器。未知格式抛 UnsupportedBillError。"""
    got = sniff(path)
    # 延迟 import：alipay/wechat 反向依赖本模块的异常类型
    from subhunter.importers import alipay, wechat

    if got == models.SOURCE_ALIPAY:
        return alipay.load(path, password)
    if got == models.SOURCE_WECHAT:
        return wechat.load(path, password)
    raise UnsupportedBillError(path)
