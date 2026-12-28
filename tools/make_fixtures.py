"""合成账单 fixtures 生成器（红线 §1.7：测试与 fixtures 永不使用真实账单）。

确定性要求：同参同输出（固定 LCG 种子，零随机不确定性）。
stdlib zipfile 不能写加密 zip，故内置最小 ZipCrypto（PKWARE 传统加密）writer——
只用于造测试数据，导入侧仍用 stdlib zipfile 解密。

覆盖已知坑：GBK、¥/千分位、引号转义（含逗号商品名）、退款负数、跨年账单、
密码 zip、微信 xlsx+CSV 双格式、24h 内同商户同金额重复扣费、逐月涨价序列、
monthly+annual 订阅、transfer 噪声。
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import struct
import sys
import zipfile
import zlib
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

PASSWORD = "999999"

# xlsx 的 docProps/core.xml 时间戳（固定值：同参同输出是生成器的契约）。
# 注意 openpyxl 的 save() 会用当前时间覆盖 properties.modified，所以必须在字节层改。
_FIXED_TIMESTAMP = datetime(2026, 1, 1, 0, 0, 0)
_FIXED_W3CDTF = _FIXED_TIMESTAMP.strftime("%Y-%m-%dT%H:%M:%SZ")
_MODIFIED_XML = re.compile(rb"(<dcterms:modified[^>]*>)[^<]*(</dcterms:modified>)")


def _pin_xlsx_timestamps(data: bytes) -> bytes:
    """固定 xlsx 内的 docProps/core.xml 时间戳，其余成员与顺序原样保留。"""
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():  # ZipInfo 复用 → date_time/权限/压缩方式不变
            payload = src.read(info.filename)
            if info.filename == "docProps/core.xml":
                payload = _MODIFIED_XML.sub(rb"\g<1>" + _FIXED_W3CDTF.encode() + rb"\g<2>", payload)
            dst.writestr(info, payload)
    return out.getvalue()


ALIPAY_HEADER = [
    "交易时间",
    "交易分类",
    "交易对方",
    "对方账号",
    "商品说明",
    "收/支",
    "金额",
    "收付款方式",
    "交易状态",
    "交易订单号",
    "商家订单号",
    "备注",
]

WECHAT_HEADER = [
    "交易时间",
    "交易类型",
    "交易对方",
    "商品",
    "收/支",
    "金额(元)",
    "支付方式",
    "当前状态",
    "交易单号",
    "商户单号",
    "备注",
]

# 16 行元信息：模拟新版微信导出（表头第 17 行起，但解析靠扫描不靠行号）
WECHAT_META = [
    "微信支付账单明细（合成测试数据，非真实账单）",
    "账号：测试用户",
    "起始时间：[2025-10-01 00:00:00]    终止时间：[2026-09-30 23:59:59]",
    "导出类型：[全部]",
    "币种：[人民币]",
] + [f"元信息行 {i}（合成）" for i in range(6, 17)]


def _lcg_bytes(seed: int, n: int) -> bytes:
    """固定种子 LCG：加密头 11 字节伪随机，保证输出确定。"""
    state = seed & 0xFFFFFFFF
    out = bytearray()
    for _ in range(n):
        state = (state * 1103515245 + 12345) & 0xFFFFFFFF
        out.append((state >> 16) & 0xFF)
    return bytes(out)


_CRCTAB = None


def _crctab() -> list[int]:
    """CRC-32 单字节表（PKWARE 加密的 key 更新用的是表项原语，非 zlib.crc32）。"""
    global _CRCTAB
    if _CRCTAB is None:
        table = []
        for c in range(256):
            crc = c
            for _ in range(8):
                crc = (crc >> 1) ^ (0xEDB88320 if crc & 1 else 0)
            table.append(crc)
        _CRCTAB = table
    return _CRCTAB


def _zipcrypto(data: bytes, password: str, crc: int) -> bytes:
    """PKWARE 传统加密（与 stdlib zipfile 解密器互补，仅用于造数）。"""
    table = _crctab()
    keys = [0x12345678, 0x23456789, 0x34567890]

    def crc_step(ch: int, crc: int) -> int:
        return (crc >> 8) ^ table[(crc ^ ch) & 0xFF]

    def update(c: int) -> None:
        keys[0] = crc_step(c, keys[0])
        keys[1] = ((keys[1] + (keys[0] & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        keys[2] = crc_step((keys[1] >> 24) & 0xFF, keys[2])

    for ch in password.encode("utf-8"):
        update(ch)

    header = bytearray(_lcg_bytes(0xC0FFEE, 11))
    header.append((crc >> 24) & 0xFF)  # 校验字节：stdlib 依此判密码对错

    out = bytearray()
    for b in bytes(header) + data:
        temp = keys[2] | 2
        out.append(b ^ (((temp * (temp ^ 1)) >> 8) & 0xFF))
        update(b)
    return bytes(out)


def encrypted_zip(entries: list[tuple[str, bytes]], password: str = PASSWORD) -> bytes:
    """手工拼装密码 zip（stored + ZipCrypto + UTF-8 文件名）。"""
    blob = bytearray()
    central = bytearray()
    dos_date = ((2026 - 1980) << 9) | (10 << 5) | 19
    for name, data in entries:
        name_b = name.encode("utf-8")
        crc = zlib.crc32(data) & 0xFFFFFFFF
        enc = _zipcrypto(data, password, crc)
        offset = len(blob)
        # local file header：flag 0x0801 = 加密(bit0) + UTF-8 名(bit11)
        blob += struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50,
            20,
            0x0801,
            0,
            0x2C00,
            dos_date,
            crc,
            len(enc),
            len(data),
            len(name_b),
            0,
        )
        blob += name_b + enc
        central += struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50,
            20,
            20,
            0x0801,
            0,
            0x2C00,
            dos_date,
            crc,
            len(enc),
            len(data),
            len(name_b),
            0,
            0,
            0,
            0,
            0,
            offset,
        )
        central += name_b
    eocd_off = len(blob)
    blob += central
    blob += struct.pack(
        "<IHHHHIIH", 0x06054B50, 0, 0, len(entries), len(entries), len(central), eocd_off, 0
    )
    return bytes(blob)


def _month(d: str, k: int) -> str:
    """YYYY-MM-DD 起步跨月推进（覆盖跨年：12→1 正确进位）。"""
    y, m = int(d[:4]), int(d[5:7])
    t = (y * 12 + m - 1) + k
    return f"{t // 12:04d}-{t % 12 + 1:02d}-{d[8:10]}"


_seq = 0


def _tid(prefix: str) -> str:
    global _seq
    _seq += 1
    return f"{prefix}{_seq:08d}"


def _ali_row(
    time_: str,
    cat: str,
    counterparty: str,
    goods: str,
    direction: str,
    amount: str,
    method: str,
    status: str,
    memo: str = "",
) -> list[str]:
    return [
        time_,
        cat,
        counterparty,
        "test@example.com",
        goods,
        direction,
        amount,
        method,
        status,
        _tid("ALI"),
        _tid("MCH"),
        memo,
    ]


def _wx_row(
    time_: str,
    typ: str,
    counterparty: str,
    goods: str,
    direction: str,
    amount: str,
    method: str,
    status: str,
    memo: str = "",
) -> list[str]:
    return [
        time_,
        typ,
        counterparty,
        goods,
        direction,
        amount,
        method,
        status,
        _tid("420000"),
        _tid("M"),
        memo,
    ]


def build_alipay_rows() -> list[list[str]]:
    """合成支付宝数据行（含会被跳过的状态行与跨年/涨价/重复/退款/噪声）。"""
    rows: list[list[str]] = []
    # 逐月涨价序列：网易云音乐 11→15 元
    for k, (amt, months) in enumerate([("￥11.00", 5), ("￥15.00", 5)]):
        for j in range(months):
            d = _month("2025-09-05", k * 5 + j)
            rows.append(
                _ali_row(
                    f"{d} 08:03:11",
                    "文化休闲",
                    "网易云音乐",
                    "网易云音乐黑胶VIP",
                    "支出",
                    amt,
                    "余额宝",
                    "交易成功",
                )
            )
    # annual 订阅
    rows.append(
        _ali_row(
            "2025-09-01 10:00:00",
            "生活服务",
            "百度网盘",
            "百度网盘超级会员年卡",
            "支出",
            "￥1,280.00",
            "招商银行(1234)",
            "交易成功",
        )
    )
    # 引号转义：商品名含逗号
    for k in range(4):
        d = _month("2026-05-03", k)
        rows.append(
            _ali_row(
                f"{d} 21:14:00",
                "数码电器",
                "OpenAI",
                "OpenAI,ChatGPT Plus订阅",
                "支出",
                "￥145.00",
                "支付宝余额",
                "交易成功",
            )
        )
    # monthly 订阅
    for k in range(6):
        d = _month("2025-11-10", k)
        rows.append(
            _ali_row(
                f"{d} 07:00:00",
                "生活服务",
                "Apple",
                "iCloud储存空间8GB",
                "支出",
                "￥8.00",
                "支付宝余额",
                "交易成功",
            )
        )
    # 同日同一固定产品等额付款；只有日期证据时不宣称精确24小时窗口。
    for t in ("2026-09-10 10:00:00", "2026-09-10 22:00:00"):
        rows.append(
            _ali_row(
                t,
                "数码电器",
                "JetBrains",
                "JetBrains All Products Pack",
                "支出",
                "￥248.00",
                "支付宝余额",
                "交易成功",
            )
        )
    # 退款负数 + 涨价：Claude Pro 140→155，期间全额退款一次
    rows.append(
        _ali_row(
            "2026-08-01 09:30:00",
            "数码电器",
            "Anthropic",
            "Claude Pro月度订阅",
            "支出",
            "￥140.00",
            "支付宝余额",
            "交易成功",
        )
    )
    rows.append(
        _ali_row(
            "2026-08-02 15:00:00",
            "数码电器",
            "Anthropic",
            "Claude Pro月度订阅退款",
            "收入",
            "￥140.00",
            "支付宝余额",
            "退款成功",
        )
    )
    rows.append(
        _ali_row(
            "2026-09-01 09:30:00",
            "数码电器",
            "Anthropic",
            "Claude Pro月度订阅",
            "支出",
            "￥155.00",
            "支付宝余额",
            "交易成功",
        )
    )
    # 跨年 monthly 订阅
    for d in ("2025-11-30", "2025-12-31", "2026-01-31"):
        rows.append(
            _ali_row(
                f"{d} 23:59:00",
                "数码电器",
                "Anysphere",
                "Cursor Pro月度订阅",
                "支出",
                "￥199.00",
                "支付宝余额",
                "交易成功",
            )
        )
    # GitHub 年费（千分位）
    rows.append(
        _ali_row(
            "2026-02-15 12:00:00",
            "数码电器",
            "GitHub",
            "GitHub Copilot年费",
            "支出",
            "￥1,299.00",
            "支付宝余额",
            "交易成功",
        )
    )
    # transfer 噪声（确定性关键词命中）
    noise = [
        ("投资理财", "余额宝", "余额宝-自动转入", "￥500.00"),
        ("转账", "张三", "转账", "￥66.00"),
        ("还款", "招商银行", "信用卡还款", "￥2,000.00"),
        ("充值", "零钱", "零钱充值", "￥100.00"),
        ("红包", "微信红包", "红包", "￥8.80"),
        ("亲友关系", "亲属卡", "亲属卡消费", "￥25.00"),
        ("公益", "公益基金会", "公益捐赠", "￥1.00"),
    ]
    for cat, cp, goods, amt in noise:
        rows.append(
            _ali_row("2026-03-03 12:00:00", cat, cp, goods, "支出", amt, "支付宝余额", "交易成功")
        )
    # 备注含手机号形态 → 验证落库前脱敏
    rows.append(
        _ali_row(
            "2026-04-01 09:00:00",
            "文化休闲",
            "某视频平台",
            "视频月卡",
            "支出",
            "￥30.00",
            "支付宝余额",
            "交易成功",
            "联系客服13800001234",
        )
    )
    # 应被跳过的状态行
    rows.append(
        _ali_row(
            "2026-05-20 10:00:00",
            "购物",
            "某商城",
            "已关闭订单",
            "支出",
            "￥99.00",
            "支付宝余额",
            "交易关闭",
        )
    )
    rows.append(
        _ali_row(
            "2026-05-21 10:00:00",
            "购物",
            "某商城",
            "冻结订单",
            "支出",
            "￥77.00",
            "支付宝余额",
            "冻结成功",
        )
    )
    return rows


def build_wechat_xlsx_rows() -> list[list[str]]:
    rows: list[list[str]] = []
    for k in range(4):
        d = _month("2026-01-10", k)
        rows.append(
            _wx_row(
                f"{d} 09:00:00",
                "商户消费",
                "OpenAI",
                "ChatGPT Plus",
                "支出",
                "￥145.00",
                "零钱",
                "支付成功",
            )
        )
    # 同日同一固定产品重复付款候选。
    for t in ("2026-07-20 09:00:00", "2026-07-20 20:00:00"):
        rows.append(
            _wx_row(
                t, "商户消费", "腾讯视频", "腾讯视频VIP月卡", "支出", "￥30.00", "零钱", "支付成功"
            )
        )
    # 涨价序列
    for d, amt in (
        ("2026-06-01 09:00:00", "￥140.00"),
        ("2026-07-01 09:00:00", "￥155.00"),
        ("2026-08-01 09:00:00", "￥155.00"),
    ):
        rows.append(
            _wx_row(d, "商户消费", "Anthropic", "Claude Pro", "支出", amt, "零钱", "支付成功")
        )
    # 全额退款（收入 → 负数）
    rows.append(
        _wx_row(
            "2026-05-11 10:00:00",
            "退款",
            "GitHub",
            "GitHub Copilot月度退款",
            "收入",
            "￥35.00",
            "/",
            "已全额退款",
        )
    )
    # monthly + annual 订阅
    for k in range(6):
        d = _month("2025-12-08", k)
        rows.append(
            _wx_row(
                f"{d} 06:30:00",
                "商户消费",
                "Apple",
                "iCloud 50GB",
                "支出",
                "￥6.00",
                "零钱",
                "支付成功",
            )
        )
    rows.append(
        _wx_row(
            "2026-02-18 11:00:00",
            "商户消费",
            "慕课网",
            "慕课网年费",
            "支出",
            "￥199.00",
            "零钱",
            "支付成功",
        )
    )
    # transfer 噪声
    noise = [
        ("零钱通申购", "零钱通", "零钱通-转入", "￥1,000.00"),
        ("转账", "母亲", "转账-给母亲", "￥500.00"),
        ("红包", "微信红包", "发出的红包", "￥88.00"),
        ("亲属卡消费", "亲属卡", "亲属卡付款", "￥36.00"),
        ("信用卡还款", "招商银行", "信用卡还款", "￥1,200.00"),
        ("理财购买", "理财通", "理财通买入", "￥1,000.00"),
        ("零钱充值", "零钱", "零钱充值", "￥200.00"),
        ("提现", "银行卡", "提现到银行卡", "￥300.00"),
    ]
    for typ, cp, goods, amt in noise:
        rows.append(_wx_row("2026-06-15 12:00:00", typ, cp, goods, "支出", amt, "零钱", "支付成功"))
    # 备注含长数字串 → 脱敏
    rows.append(
        _wx_row(
            "2026-04-02 10:00:00",
            "商户消费",
            "某云服务",
            "对象存储月费",
            "支出",
            "￥12.00",
            "零钱",
            "支付成功",
            "工单12345678",
        )
    )
    # 应被跳过的状态行（白名单外）
    rows.append(
        _wx_row(
            "2026-05-30 10:00:00",
            "商户消费",
            "某商户",
            "退款失败订单",
            "支出",
            "￥50.00",
            "零钱",
            "退款失败",
        )
    )
    rows.append(
        _wx_row(
            "2026-05-31 10:00:00",
            "商户消费",
            "某商户",
            "待确认订单",
            "支出",
            "￥60.00",
            "零钱",
            "/",
        )
    )
    return rows


def build_wechat_csv_rows() -> list[list[str]]:
    rows: list[list[str]] = []
    for k in range(3):
        d = _month("2026-01-20", k)
        rows.append(
            _wx_row(
                f"{d} 08:00:00",
                "商户消费",
                "腾讯云",
                "轻量服务器月费",
                "支出",
                "￥50.00",
                "零钱",
                "支付成功",
            )
        )
    for k in range(2):
        d = _month("2026-03-15", k)
        rows.append(
            _wx_row(
                f"{d} 09:00:00",
                "商户消费",
                "微信读书",
                "微信读书无限卡",
                "支出",
                "￥19.00",
                "零钱",
                "支付成功",
            )
        )
    rows.append(
        _wx_row(
            "2026-06-20 10:00:00", "退款", "B站", "大会员退款", "收入", "￥25.00", "/", "已退款"
        )
    )
    rows.append(
        _wx_row(
            "2026-06-21 10:00:00",
            "零钱通申购",
            "零钱通",
            "零钱通-转入",
            "支出",
            "￥400.00",
            "零钱",
            "支付成功",
        )
    )
    rows.append(
        _wx_row(
            "2026-06-22 10:00:00",
            "红包",
            "微信红包",
            "发出的红包",
            "支出",
            "￥6.60",
            "零钱",
            "支付成功",
        )
    )
    rows.append(
        _wx_row(
            "2026-06-23 10:00:00",
            "商户消费",
            "某商户",
            "退款失败订单",
            "支出",
            "￥40.00",
            "零钱",
            "退款失败",
        )
    )
    return rows


def build_demo_wechat_rows() -> list[list[str]]:
    """面向导入体验的独立样本；所有金额为 int 分，套餐和价格仅作合成示意。"""
    rows: list[list[str]] = []
    memo = "合成演示；金额仅为示意，不代表现价"
    # 每个固定产品三期真实日期证据；年付为观察周期保留到 2024 年的历史。
    # 同品牌 API 与固定套餐会被现有台账按 canonical 合并，故按量另用独立品牌。
    plans = [
        ("OpenAI", "ChatGPT Plus月度订阅", 14600, "2026-08-03", 1),
        ("Anthropic", "Claude Pro月度订阅", 15800, "2026-08-05", 1),
        ("Anysphere", "Cursor Pro月度订阅", 14900, "2026-08-07", 1),
        ("GitHub", "GitHub Copilot Pro月度订阅", 7200, "2026-08-09", 1),
        ("月之暗面", "Kimi会员月度订阅", 4900, "2026-08-11", 1),
        ("字节跳动", "豆包专业版月度订阅", 3900, "2026-08-13", 1),
        ("腾讯云", "腾讯云轻量服务器月度订阅", 5500, "2026-08-15", 1),
        ("Vercel", "Vercel Pro月度订阅", 13800, "2026-08-17", 1),
        ("网易云音乐", "网易云音乐黑胶VIP月度订阅", 1800, "2026-08-04", 1),
        ("QQ音乐", "QQ音乐绿钻月度订阅", 1600, "2026-08-06", 1),
        ("腾讯视频", "腾讯视频VIP季度订阅", 6800, "2026-04-08", 3),
        ("爱奇艺", "爱奇艺会员月度订阅", 2600, "2026-08-10", 1),
        ("百度网盘", "百度网盘超级会员年度订阅", 26800, "2024-10-12", 12),
        ("Apple", "iCloud 200GB月度订阅", 2100, "2026-08-14", 1),
        ("Notion", "Notion Plus月度订阅", 6900, "2026-08-16", 1),
        ("金山办公", "WPS超级会员季度订阅", 7900, "2026-04-18", 3),
        ("JetBrains", "JetBrains All Products Pack年度订阅", 188000, "2024-10-20", 12),
        ("微信读书", "微信读书无限卡月度订阅", 2200, "2026-08-22", 1),
        ("得到", "得到听书会员年度订阅", 19800, "2024-10-24", 12),
    ]
    for counterparty, goods, amount_cents, start, step in plans:
        for k in range(3):
            rows.append(
                _wx_row(
                    f"{_month(start, k * step)} 09:00:00",
                    "商户消费",
                    counterparty,
                    goods,
                    "支出",
                    f"￥{amount_cents // 100}.{amount_cents % 100:02d}",
                    "零钱",
                    "支付成功",
                    memo,
                )
            )

    # 按量即使恰巧每月结算、甚至等额，也不能因为频率稳定进入固定订阅台账。
    usage = [
        ("深度求索", "DeepSeek API按量用量结算", (1260, 3280, 1890)),
        ("智谱AI", "智谱GLM API按量结算", (1500, 1500, 1500)),
        ("阿里云", "阿里云对象存储按量流量费", (860, 1240, 980)),
        ("Cloudflare", "Cloudflare Workers按量用量结算", (2300, 3100, 2700)),
    ]
    ordinary = [
        ("合成咖啡店", "咖啡与三明治早餐", (2850, 2850, 2850)),
        ("合成地铁", "地铁乘车", (600, 600, 600)),
        ("合成超市", "超市日用百货购物", (6890, 4390, 8590)),
    ]
    for counterparty, goods, amounts in [*usage, *ordinary]:
        for k, amount_cents in enumerate(amounts):
            rows.append(
                _wx_row(
                    f"{_month('2026-08-25', k)} 12:00:00",
                    "商户消费",
                    counterparty,
                    goods,
                    "支出",
                    f"￥{amount_cents // 100}.{amount_cents % 100:02d}",
                    "零钱",
                    "支付成功",
                    memo,
                )
            )
    rows.extend(
        [
            _wx_row(
                "2026-10-26 15:00:00",
                "退款",
                "合成超市",
                "超市日用百货购物",
                "收入",
                "￥12.90",
                "零钱",
                "已全额退款",
                memo,
            ),
            _wx_row(
                "2026-10-27 10:00:00",
                "转账",
                "合成朋友",
                "转账给合成朋友",
                "支出",
                "￥88.00",
                "零钱",
                "已转账",
                memo,
            ),
            _wx_row(
                "2026-10-28 10:00:00",
                "转账",
                "合成朋友",
                "收到合成朋友转账",
                "收入",
                "￥66.00",
                "零钱",
                "已收钱",
                memo,
            ),
        ]
    )
    # 单独命名空间：与 golden 微信账单同时导入时不会误去重或修正旧交易。
    for index, row in enumerate(rows, start=1):
        row[8] = f"DEMOWX202610{index:06d}"
        row[9] = f"DEMOM202610{index:06d}"
    return sorted(rows, key=lambda row: (row[0], row[8]))


def build_defense_alipay_rows(start_month: str, months: int = 3) -> list[list[str]]:
    """生成答辩演示用支付宝账单（包含更多AI token服务）。"""
    rows: list[list[str]] = []

    # 固定订阅服务
    plans = [
        ("OpenAI", "ChatGPT Plus月度订阅", "￥146.00", 1),
        ("Anthropic", "Claude Pro月度订阅", "￥158.00", 1),
        ("Anysphere", "Cursor Pro月度订阅", "￥149.00", 1),
        ("GitHub", "GitHub Copilot Pro月度订阅", "￥72.00", 1),
        ("月之暗面", "Kimi会员月度订阅", "￥49.00", 1),
        ("网易云音乐", "网易云音乐黑胶VIP月度订阅", "￥18.00", 1),
        ("Apple", "iCloud 200GB月度订阅", "￥21.00", 1),
        ("百度网盘", "百度网盘超级会员年度订阅", "￥268.00", 12),
    ]

    for counterparty, goods, amount, step in plans:
        for k in range(months // step + (1 if months % step else 0)):
            if k * step < months:
                d = _month(start_month, k * step)
                day = int(start_month.split("-")[2])
                rows.append(
                    _ali_row(
                        f"{d} {(day + hash(counterparty)) % 24:02d}:00:00",
                        "数码电器",
                        counterparty,
                        goods,
                        "支出",
                        amount,
                        "支付宝余额",
                        "交易成功",
                    )
                )

    # AI token按量服务
    token_services = [
        ("深度求索", "DeepSeek API按量用量结算", ["￥12.60", "￥32.80", "￥18.90"]),
        ("智谱AI", "智谱GLM API按量结算", ["￥15.00", "￥15.00", "￥15.00"]),
        ("月之暗面", "Kimi API按量用量结算", ["￥28.50", "￥41.20", "￥35.80"]),
        ("字节跳动", "扣子Coze按量用量结算", ["￥19.80", "￥26.40", "￥22.30"]),
    ]

    for counterparty, goods, amounts in token_services:
        for k in range(min(len(amounts), months)):
            d = _month(start_month, k)
            rows.append(
                _ali_row(
                    f"{d[:-2]}25 18:00:00",
                    "数码电器",
                    counterparty,
                    goods,
                    "支出",
                    amounts[k],
                    "支付宝余额",
                    "交易成功",
                )
            )

    # 普通消费
    ordinary = [
        ("合成便利店", "便利店购物", ["￥18.50", "￥22.00", "￥19.80"]),
        ("合成咖啡店", "咖啡拿铁", ["￥32.00", "￥32.00", "￥32.00"]),
    ]

    for counterparty, goods, amounts in ordinary:
        for k in range(min(len(amounts), months)):
            d = _month(start_month, k)
            rows.append(
                _ali_row(
                    f"{d[:-2]}15 12:30:00",
                    "餐饮美食",
                    counterparty,
                    goods,
                    "支出",
                    amounts[k],
                    "支付宝余额",
                    "交易成功",
                )
            )

    # 单独命名空间
    for index, row in enumerate(rows, start=1):
        row[0] = f"DEMOALI{start_month.replace('-', '')}{index:06d}"
        row[1] = f"DEMOM{start_month.replace('-', '')}{index:06d}"

    return sorted(rows, key=lambda row: (row[2], row[0]))


def build_defense_wechat_rows(start_month: str, months: int = 3) -> list[list[str]]:
    """生成答辩演示用微信账单（包含更多AI token服务）。"""
    rows: list[list[str]] = []
    memo = "合成演示；金额仅为示意"

    # 固定订阅服务
    plans = [
        ("OpenAI", "ChatGPT Plus月度订阅", 14600, 1),
        ("Anthropic", "Claude Pro月度订阅", 15800, 1),
        ("Anysphere", "Cursor Pro月度订阅", 14900, 1),
        ("GitHub", "GitHub Copilot Pro月度订阅", 7200, 1),
        ("月之暗面", "Kimi会员月度订阅", 4900, 1),
        ("字节跳动", "豆包专业版月度订阅", 3900, 1),
        ("腾讯视频", "腾讯视频VIP月度订阅", 2800, 1),
        ("QQ音乐", "QQ音乐绿钻月度订阅", 1600, 1),
    ]

    for counterparty, goods, amount_cents, step in plans:
        for k in range(months // step + (1 if months % step else 0)):
            if k * step < months:
                d = _month(start_month, k * step)
                day = int(start_month.split("-")[2])
                rows.append(
                    _wx_row(
                        f"{d} {(day + hash(counterparty)) % 24:02d}:00:00",
                        "商户消费",
                        counterparty,
                        goods,
                        "支出",
                        f"￥{amount_cents // 100}.{amount_cents % 100:02d}",
                        "零钱",
                        "支付成功",
                        memo,
                    )
                )

    # AI token按量服务
    token_services = [
        ("深度求索", "DeepSeek API按量用量结算", (1260, 3280, 1890)),
        ("智谱AI", "智谱GLM API按量结算", (1500, 1500, 1500)),
        ("月之暗面", "Kimi API按量用量结算", (2850, 4120, 3580)),
        ("字节跳动", "扣子Coze按量用量结算", (1980, 2640, 2230)),
        ("阿里云", "通义千问API按量结算", (2180, 2860, 2420)),
    ]

    for counterparty, goods, amounts in token_services:
        for k in range(min(len(amounts), months)):
            amount_cents = amounts[k]
            d = _month(start_month, k)
            rows.append(
                _wx_row(
                    f"{d[:-2]}26 19:00:00",
                    "商户消费",
                    counterparty,
                    goods,
                    "支出",
                    f"￥{amount_cents // 100}.{amount_cents % 100:02d}",
                    "零钱",
                    "支付成功",
                    memo,
                )
            )

    # 普通消费
    ordinary = [
        ("合成超市", "超市购物", (5680, 4390, 6890)),
        ("合成地铁", "地铁乘车", (600, 600, 600)),
        ("合成餐厅", "午餐", (3850, 4200, 3680)),
    ]

    for counterparty, goods, amounts in ordinary:
        for k in range(min(len(amounts), months)):
            amount_cents = amounts[k]
            d = _month(start_month, k)
            rows.append(
                _wx_row(
                    f"{d[:-2]}18 12:00:00",
                    "商户消费",
                    counterparty,
                    goods,
                    "支出",
                    f"￥{amount_cents // 100}.{amount_cents % 100:02d}",
                    "零钱",
                    "支付成功",
                    memo,
                )
            )

    # 单独命名空间
    for index, row in enumerate(rows, start=1):
        row[8] = f"DEMOWX{start_month.replace('-', '')}{index:06d}"
        row[9] = f"DEMOM{start_month.replace('-', '')}{index:06d}"

    return sorted(rows, key=lambda row: (row[0], row[8]))


def make_defense_demos(out_dir: Path) -> dict[str, Path]:
    """生成4份答辩演示账单，返回路径字典。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {}

    demos = [
        ("alipay_demo1.zip", "2026-08-15", 3, build_defense_alipay_rows, _alipay_csv_bytes),
        ("alipay_demo2.zip", "2026-09-15", 3, build_defense_alipay_rows, _alipay_csv_bytes),
        ("wechat_demo1.zip", "2026-08-15", 3, build_defense_wechat_rows, _wechat_csv_bytes),
        ("wechat_demo2.zip", "2026-09-15", 3, build_defense_wechat_rows, _wechat_csv_bytes),
    ]

    for filename, start_month, months, row_builder, csv_builder in demos:
        rows = row_builder(start_month, months)
        if "alipay" in filename:
            csv_data = csv_builder(rows)
            csv_name = "alipay_record.csv"
        else:
            csv_data = csv_builder(rows, meta=WECHAT_META)
            csv_name = "wechat_record.csv"

        zip_data = encrypted_zip([(csv_name, csv_data)], PASSWORD)
        path = out_dir / filename
        path.write_bytes(zip_data)
        paths[filename] = path

    return paths


def _pad_ali(
    rows: list[list[str]], target: int, merchant_fmt: str, status: str = "交易成功"
) -> list[list[str]]:
    """确定性补齐支付宝行数；补齐商户名避开 transfer 关键词。"""
    out = list(rows)
    i = 0
    while len(out) < target:
        name = merchant_fmt.format(i=i)
        out.append(
            _ali_row(
                f"{_month('2025-06-07', i % 16)} 10:00:00",
                "文化休闲",
                name,
                name,
                "支出",
                "￥9.90",
                "支付宝余额",
                status,
            )
        )
        i += 1
    return out


def _pad_wx(
    rows: list[list[str]], target: int, merchant_fmt: str, status: str = "支付成功"
) -> list[list[str]]:
    """确定性补齐微信行数；补齐商户名避开 transfer 关键词。"""
    out = list(rows)
    i = 0
    while len(out) < target:
        name = merchant_fmt.format(i=i)
        out.append(
            _wx_row(
                f"{_month('2025-06-07', i % 16)} 10:00:00",
                "商户消费",
                name,
                name,
                "支出",
                "￥9.90",
                "零钱",
                status,
            )
        )
        i += 1
    return out


def _alipay_csv_bytes(rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["支付宝交易流水证明（合成测试数据，非真实账单）"])
    w.writerow(["起始时间：[2025-09-01 00:00:00]    终止时间：[2026-09-30 23:59:59]"])
    w.writerow(
        ["---------------------------------交易记录明细列表------------------------------------"]
    )
    w.writerow(ALIPAY_HEADER)
    w.writerows(rows)
    w.writerow(["------------------------------------------------------------------------------"])
    w.writerow(["支付宝（中国）网络技术有限公司  电子凭证仅供参考（合成）"])
    return buf.getvalue().encode("gbk")


def _wechat_csv_bytes(rows: list[list[str]], *, meta: list[str] | None = None) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for m in (WECHAT_META if meta is None else meta)[:16]:
        w.writerow([m])
    w.writerow(WECHAT_HEADER)
    w.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def _wechat_xlsx_bytes(rows: list[list[str]]) -> bytes:
    wb = Workbook()
    # openpyxl 默认把当前时间写进 docProps/core.xml（秒级），两次生成会差字节。
    # 固定时间戳，保住「同参同输出」的确定性承诺（测试与 fixtures 依赖它）。
    wb.properties.created = _FIXED_TIMESTAMP
    wb.properties.modified = _FIXED_TIMESTAMP
    ws = wb.active
    assert ws is not None
    ws.title = "微信支付账单(合成)"
    for i, m in enumerate(WECHAT_META[:16], start=1):
        ws.cell(row=i, column=1, value=m)
    ws.append([])
    ws.append(WECHAT_HEADER)
    for r in rows:
        ws.append(r)
    bio = io.BytesIO()
    wb.save(bio)
    return _pin_xlsx_timestamps(bio.getvalue())


def make_all(out_dir: Path, count_alipay: int = 60, count_wechat: int = 50) -> dict[str, Path]:
    """生成三份合成账单（密码统一 999999），返回路径字典。同参同输出。"""
    global _seq
    out_dir.mkdir(parents=True, exist_ok=True)

    _seq = 0
    ali_rows = _pad_ali(build_alipay_rows(), count_alipay, "合成订阅服务{i:02d}")
    alipay_zip = out_dir / "alipay_fixture.zip"
    alipay_zip.write_bytes(
        encrypted_zip([("支付宝交易流水证明(合成).csv", _alipay_csv_bytes(ali_rows))])
    )

    _seq = 0
    wx_rows = build_wechat_xlsx_rows()
    target_xlsx = max(len(wx_rows), count_wechat - len(build_wechat_csv_rows()))
    wx_rows = _pad_wx(wx_rows, target_xlsx, "合成微信订阅{i:02d}")
    wechat_zip = out_dir / "wechat_fixture_xlsx.zip"
    wechat_zip.write_bytes(
        encrypted_zip([("微信支付账单明细(合成).xlsx", _wechat_xlsx_bytes(wx_rows))])
    )

    wx_csv_rows = _pad_wx(
        build_wechat_csv_rows(), count_wechat - len(wx_rows), "合成微信CSV订阅{i:02d}"
    )
    wechat_csv = out_dir / "wechat_fixture_csv.zip"
    wechat_csv.write_bytes(
        encrypted_zip([("微信支付账单明细(合成).csv", _wechat_csv_bytes(wx_csv_rows))])
    )

    return {"alipay_zip": alipay_zip, "wechat_zip": wechat_zip, "wechat_csv": wechat_csv}


def make_demo(out_dir: Path) -> dict[str, Path]:
    """仅写独立 UTF-8 BOM 微信 CSV，不连接数据库，不改变 golden fixture。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = build_demo_wechat_rows()
    meta = list(WECHAT_META)
    meta[0] = "微信支付账单明细（合成导入演示，非真实账单；金额不代表现价）"
    meta[2] = f"起始时间：[{rows[0][0]}]    终止时间：[{rows[-1][0]}]"
    path = out_dir / "demo_wechat_2026_10.csv"
    path.write_bytes(_wechat_csv_bytes(rows, meta=meta))
    return {"demo_csv": path}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="生成合成账单（golden ZIP 密码统一 999999）")
    p.add_argument("out_dir", type=Path)
    p.add_argument("--count-alipay", type=int, default=60)
    p.add_argument("--count-wechat", type=int, default=50)
    p.add_argument("--demo-only", action="store_true", help="仅生成可直接导入的综合演示 CSV")
    p.add_argument("--defense", action="store_true", help="生成答辩演示账单（4个独立样本）")
    args = p.parse_args(argv)
    if args.defense:
        paths = make_defense_demos(args.out_dir)
    elif args.demo_only:
        paths = make_demo(args.out_dir)
    else:
        paths = make_all(args.out_dir, args.count_alipay, args.count_wechat)
    for k, v in paths.items():
        print(f"{k}: {v} ({v.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
