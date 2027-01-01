#!/usr/bin/env python3
"""生成只向 HomeKit 桥暴露指定零跑实体的 YAML。

仅列出 include_entities，避免 include_domains 将同域的其他实体也加入桥。
默认从实体注册表推断前缀，亦可按 lock.<slug>_che_men_suo 手动指定。

    python tools/make_homekit_yaml.py --slug ling_pao_c10_123456 --port 21065 --name 零跑汽车
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# 域、实体 ID 中 slug 后的部分、名称。
RECOMMENDED: list[tuple[str, str, str]] = [
    ("lock", "che_men_suo", "车门锁"),
    ("climate", "kong_diao", "空调"),
    ("switch", "jian_kang_chong_dian", "健康充电"),
    ("switch", "yu_yue_chong_dian", "预约充电"),
    ("switch", "hou_bei_xiang", "后备箱(开关, 由两个按钮合并而来)"),
    ("switch", "zhe_yang_lian", "遮阳帘(开关, 同上)"),
    ("switch", "fang_xiang_pan_jia_re", "方向盘加热"),
    ("switch", "hou_shi_jing_jia_re", "后视镜加热"),
    ("button", "xun_che_ming_di", "寻车鸣笛"),
    ("button", "che_chuang_kai", "车窗-全开"),
    ("button", "che_chuang_wei_kai", "车窗-微开"),
    ("button", "che_chuang_ban_kai", "车窗-半开"),
    ("button", "che_chuang_guan", "车窗-关"),
    ("button", "dian_chi_yu_re_kai", "电池预热-开"),
    ("button", "dian_chi_yu_re_guan", "电池预热-关"),
    ("button", "shua_xin_che_kuang", "刷新车况"),
    ("sensor", "che_nei_wen_du", "车内温度(temperature, HomeKit 支持)"),
]

# 老安装可能沿用更名前的实体 ID，以 HA 注册表为准。

UNSUPPORTED_DOMAINS = {
    "device_tracker": "车辆位置(界面里能选, 但 HomeKit 没有对应配件类型)",
    "time": "预约充电起止时间",
    "image": "驻车照片",
    "text": "原始指令",
    "number": "充电上限 / 座椅加热通风 —— HomeKit **不支持 number 域**",
}
UNSUPPORTED_SENSORS = [
    ("sensor", "dian_liang", "电量 —— battery 类传感器在 HomeKit 里只作\"关联电池\", 不单独成配件"),
    ("sensor", "xu_hang", "续航(distance, HomeKit 无对应类型)"),
    ("sensor", "tai_ya_zuo_qian", "胎压(pressure, HomeKit 无对应类型)"),
    ("sensor", "zong_li_cheng", "总里程(distance)"),
]


def detect_slug(registry: Path | None = None) -> str | None:
    """从实体注册表里猜出零跑实体的 slug(有权限读 .storage 时用)。"""
    if registry and registry.exists():
        import json

        try:
            data = json.loads(registry.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
        for ent in data.get("data", {}).get("entities", []):
            if ent.get("platform") in ("leapmotor", "leapmotor_cn"):
                eid = str(ent.get("entity_id", ""))
                m = re.match(r"[a-z_]+\\.(.+)_che_men_suo$", eid)
                if m:
                    return m.group(1)
    return None


def build(slug: str, name: str, port: int) -> str:
    lines = [
        "# ── 零跑汽车 → HomeKit(独立桥: 只暴露车相关的实体) ──",
        "# 由 tools/make_homekit_yaml.py 生成; 改完重启 HA 生效。",
        "# 注意: YAML 配置的桥在界面上不可编辑, 这是刻意的 ——",
        "#       界面里的\"实体\"列表按\"域\"过滤, 做不到\"只暴露这几个\"。",
        "homekit:",
        f"  - name: {name}",
        f"    port: {port}",
        "    filter:",
        "      include_entities:",
    ]
    for domain, key, label in RECOMMENDED:
        lines.append(f"        - {domain}.{slug}_{key}")
    lines.append("")
    lines.append("# 下面这些**不会**出现在家庭 App(HomeKit 的限制, 不是配置错):")
    for domain, key, label in UNSUPPORTED_SENSORS:
        lines.append(f"#   - {domain}.{slug}_{key}   # {label}")
    for domain, why in UNSUPPORTED_DOMAINS.items():
        lines.append(f"#   {domain}: {why}")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slug", help="实体 ID 中间那段, 例如 ling_pao_c10_123456")
    ap.add_argument("--name", default="零跑汽车", help="桥的名字(默认 零跑汽车)")
    ap.add_argument("--port", type=int, default=21065,
                    help="桥端口(默认 21065; 要与其它桥不同, 常见桥用 21063/21064)")
    ap.add_argument("--registry", default="/config/.storage/core.entity_registry",
                    help="实体注册表路径(用于自动探测 slug; 读不到就手动传 --slug)")
    args = ap.parse_args()

    slug = args.slug or detect_slug(Path(args.registry))
    if not slug:
        print("! 没能自动探测到实体前缀 —— 请在 HA 里看一眼任意零跑实体的 entity_id,\n"
              "  形如 lock.<这一段>_che_men_suo, 然后用 --slug 传进来。", file=sys.stderr)
        return 2
    print(build(slug, args.name, args.port))
    print(f"# 共 {len(RECOMMENDED)} 个实体; 追加到 configuration.yaml 后重启 HA,"
          f" 再到 设置 → 设备与服务 → HomeKit Bridge({args.name}) 扫码配对。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
