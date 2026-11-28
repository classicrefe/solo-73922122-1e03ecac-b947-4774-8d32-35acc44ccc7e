#!/usr/bin/env python3
"""One-shot demo of the copy API against a running instance.

Usage:
    python demo/seed.py [BASE_URL]

Default BASE_URL is http://127.0.0.1:8000.  The script only uses the public
HTTP API, so it can also be replayed step by step from /docs.
Start from an empty database for the expected release ids.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")


def call(method: str, path: str, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read()
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as error:
        body = error.read()
        return error.code, json.loads(body) if body else None


def show(title: str, status: int, body, limit: int = 900) -> None:
    print(f"\n=== {title} -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2)[:limit])


PAGES = ["welcome", "tickets", "visit"]

COPY_V1 = {
    "pages": PAGES,
    "fallback_order": {
        "zh": ["en"],
        "en": ["zh"],
        "fr": ["en", "zh"],
        "ja": ["en", "zh"],
    },
    "copy": {
        "welcome": {
            "zh": "欢迎，{visitor_name}！请在屏幕上选择您要办理的业务。",
            "en": "Welcome, {visitor_name}! Please choose a service.",
        },
        "tickets": {
            "zh": "您预约的 {ticket_type} 票，参观日期 {visit_date}，共 {group_size} 人。",
            "en": "Your {ticket_type} ticket for {visit_date}, party of {group_size}.",
            "ja": "{visit_date} の {ticket_type} チケット、{group_size} 名様。",
        },
        "visit": {
            "zh": "今日展览：{exhibit_name}，位于 {floor} 层。",
            "en": "Today's exhibition: {exhibit_name}, floor {floor}.",
            "ja": "本日の展覧会：{exhibit_name}、{floor} 階。",
        },
    },
    "note": "2026 春季文案",
}

# A revision that introduces {gallery}: no kiosk declares that parameter,
# so the release can serve none of the enabled model's languages.
COPY_V2_BAD = {
    **COPY_V1,
    "note": "改稿：新增展厅参数 {gallery}",
    "copy": {
        **COPY_V1["copy"],
        "visit": {
            "zh": "今日展览：{exhibit_name}（{gallery}），位于 {floor} 层。",
            "en": "Today's exhibition: {exhibit_name} ({gallery}), floor {floor}.",
            "ja": "本日の展覧会：{exhibit_name}（{gallery}）、{floor} 階。",
        },
    },
}

# The revised draft drops {gallery} *and* drops {floor} from the Chinese /
# English visit page, so the old kiosk (which cannot supply {floor}) becomes
# serviceable and can be enabled after this version is published.
COPY_V2_GOOD = {
    **COPY_V1,
    "note": "改稿完成：zh/en 的 visit 页去掉楼层参数，老机型也能服务",
    "copy": {
        **COPY_V1["copy"],
        "visit": {
            "zh": "今日展览：{exhibit_name}，请按现场指引前往。",
            "en": "Today's exhibition: {exhibit_name}. Please follow the signs.",
            "ja": "本日の展覧会：{exhibit_name}、{floor} 階。",
        },
    },
}

# v3: the "visit" page is renamed to "exhibit" (no placeholders, so every
# enabled kiosk keeps serving).  The fixed link minted against "visit" is
# redirected explicitly when v3 is published.
COPY_V3_RENAME = {
    **COPY_V1,
    "note": "v3：visit 页改名为 exhibit",
    "pages": ["welcome", "tickets", "exhibit"],
    "copy": {
        "welcome": COPY_V1["copy"]["welcome"],
        "tickets": COPY_V1["copy"]["tickets"],
        "exhibit": {
            "zh": "今日展览，请按现场指引前往。",
            "en": "Today's exhibition. Please follow the signs.",
            "ja": "本日の展覧会のご案内。",
        },
    },
}

# v4: exhibit is retired; welcome/tickets remain.  A link landing on a
# missing page without an explicit plan is retired implicitly.
COPY_V4_DROP_EXHIBIT = {
    **COPY_V1,
    "note": "v4：撤下展览页",
    "pages": ["welcome", "tickets"],
    "copy": {
        "welcome": COPY_V1["copy"]["welcome"],
        "tickets": COPY_V1["copy"]["tickets"],
    },
}

# v5: a same-named "exhibit" page reappears.  Retirement on the chain is
# sticky, so a link retired at v4 must not be revived by this page.
COPY_V5_REAPPEAR = {
    **COPY_V1,
    "note": "v5：展览页同名重现（停用的链接不复活）",
    "pages": ["welcome", "tickets", "exhibit"],
    "copy": {
        "welcome": COPY_V1["copy"]["welcome"],
        "tickets": COPY_V1["copy"]["tickets"],
        "exhibit": {
            "zh": "重现的展览页，请按现场指引前往。",
            "en": "The exhibition page is back. Please follow the signs.",
            "ja": "展覧会ページが再開しました。",
        },
    },
}

# v6, published after a rollback to v1: continues v1's chain and renames
# visit -> showcase.
COPY_V6_AFTER_ROLLBACK = {
    **COPY_V1,
    "note": "v6：退回到 v1 后另发新版，visit 改名 showcase",
    "pages": ["welcome", "tickets", "showcase"],
    "copy": {
        "welcome": COPY_V1["copy"]["welcome"],
        "tickets": COPY_V1["copy"]["tickets"],
        "showcase": {
            "zh": "参观指引，请按现场标识前往。",
            "en": "Visit guide. Please follow the signs.",
            "ja": "館内のご案内。",
        },
    },
}

MODEL_2024 = {
    "key": "kiosk-2024",
    "name": "2024 款自助机",
    "required_languages": ["zh", "en", "fr"],
    "page_params": {
        "welcome": ["visitor_name", "member_id"],
        "tickets": ["visit_date", "ticket_type", "group_size"],
        "visit": ["exhibit_name", "floor"],
    },
}

MODEL_2019 = {
    "key": "kiosk-2019",
    "name": "2019 款自助机（无楼层数据）",
    "required_languages": ["zh", "en"],
    "page_params": {
        "welcome": ["visitor_name"],
        "tickets": ["visit_date", "ticket_type", "group_size"],
        "visit": ["exhibit_name"],  # cannot fill {floor}
    },
}


def main() -> int:
    print(f"demo against {BASE}")

    show("1. 申报新老两种机型", *call("PUT", "/api/models/kiosk-2024", MODEL_2024), limit=200)
    show("   老机型 visit 页只保证 exhibit_name，无 floor", *call("PUT", "/api/models/kiosk-2019", MODEL_2019), limit=200)

    status, body = call("POST", "/api/releases", COPY_V1)
    show("2. 提交文案 v1（草稿 + 服务能力预览）", status, body)
    v1 = body["release"]["id"]

    show("3. 发布 v1", *call("POST", f"/api/releases/{v1}/publish"), limit=300)

    show("4. 启用新机型 kiosk-2024（fr 回退到 en）", *call("POST", "/api/models/kiosk-2024/enable"))
    show("5. 启用老机型 kiosk-2019：该版 zh/en 都用 floor，报出不能服务的语种，暂不启用", *call("POST", "/api/models/kiosk-2019/enable"), limit=1400)

    show("6. 终端 kiosk-2024 取 zh", *call("GET", "/api/kiosk/kiosk-2024/copy?language=zh"))
    show("7. 终端 kiosk-2024 取 fr（整套使用 en）", *call("GET", "/api/kiosk/kiosk-2024/copy?language=fr"))
    show("8. 未启用的 kiosk-2019 取文案被拒", *call("GET", "/api/kiosk/kiosk-2019/copy?language=zh"), limit=300)

    status, body = call("POST", "/api/releases", COPY_V2_BAD)
    show("9. 提交改稿 v2（新增 {gallery}，预览指出现役机型不可服务）", status, body)
    v2 = body["release"]["id"]

    show("10. 发布 v2：拒绝并指出机型与语种，v1 继续生效", *call("POST", f"/api/releases/{v2}/publish"), limit=2200)
    show("   当前生效版本仍是 v1", *call("GET", "/api/releases/active"), limit=300)

    show("11. 修改草稿 v2（去掉 {gallery}）", *call("PUT", f"/api/releases/{v2}", COPY_V2_GOOD), limit=400)
    show("12. 再次发布 v2", *call("POST", f"/api/releases/{v2}/publish"), limit=300)
    show("13. 终端 kiosk-2024 取 fr（新版本，仍整套使用 en）", *call("GET", "/api/kiosk/kiosk-2024/copy?language=fr"))

    show("14. 改稿发布后启用老机型 kiosk-2019（zh/en 的 visit 页已不再需要 floor）", *call("POST", "/api/models/kiosk-2019/enable"), limit=700)
    show("15. 终端 kiosk-2019 取 zh（整套可用）", *call("GET", "/api/kiosk/kiosk-2019/copy?language=zh"), limit=700)

    show("16. 退回 v1：v1 的 zh/en 需要 floor，会弄停老机型，应被拒绝", *call("POST", f"/api/releases/{v1}/rollback"), limit=1200)
    show("   当前生效版本仍是 v2，老机型仍可取文案", *call("GET", "/api/kiosk/kiosk-2019/copy?language=en"), limit=400)

    # ------------------------------------------------- 固定页链接（二维码）
    status, body = call("POST", "/api/links", {"page": "visit", "note": "办事页 visit 的牌子二维码"})
    show("17. 馆员给生效版 v2 的 visit 页领取固定链接", status, body, limit=400)
    visit_link = body["link"]["id"]

    show("18. 扫码（kiosk-2024，目标语种 fr）：选语规则同整套文案，回退 en，返回 visit 页", *call("GET", f"/api/links/{visit_link}/resolve?model=kiosk-2024&language=fr"))

    status, body = call("POST", "/api/releases", COPY_V3_RENAME)
    show("19. 提交 v3 草稿（visit 改名为 exhibit）", status, body, limit=200)
    v3 = body["release"]["id"]
    status, body = call(
        "POST",
        f"/api/releases/{v3}/publish",
        {"base_release_id": 999, "page_destinations": {"visit": {"destination": "exhibit"}}},
    )
    show("20. 所据版号 999 与生效版 v2 不符：拒绝发布，草稿与生效版照留", status, body, limit=400)
    status, body = call(
        "POST",
        f"/api/releases/{v3}/publish",
        {"base_release_id": v2, "page_destinations": {"ghost": {"destination": "exhibit"}}},
    )
    show("21. 填了所据版上不存在的页 ghost：同样拒绝发布", status, body, limit=400)
    show("22. 用正确的所据版号与去向发布 v3：visit -> exhibit", *call(
        "POST",
        f"/api/releases/{v3}/publish",
        {"base_release_id": v2, "page_destinations": {"visit": {"destination": "exhibit"}}},
    ), limit=500)
    show("23. 再扫同一二维码：自动跳到 v3 的 exhibit 页（链接没变，牌子不用重印）", *call("GET", f"/api/links/{visit_link}/resolve?model=kiosk-2024&language=zh"))

    # 在 v3 生效期间给 exhibit 再领一个链接：它属于 v3 这条侧支
    status, body = call("POST", "/api/links", {"page": "exhibit", "note": "v3 生效期间领的 exhibit 链接"})
    show("24. v3 生效期间给 exhibit 页再领一个固定链接", status, body, limit=300)
    branch_link = body["link"]["id"]

    status, body = call("POST", "/api/releases", COPY_V4_DROP_EXHIBIT)
    show("25. 提交 v4 草稿（撤下展览页）", status, body, limit=200)
    v4 = body["release"]["id"]
    show("26. 不提交去向直接发布：未指定去向的旧页同名沿用，找不到（exhibit）则停用", *call("POST", f"/api/releases/{v4}/publish"), limit=400)
    show("27. 扫 visit 老链接：已随发布链停用（retired）", *call("GET", f"/api/links/{visit_link}/resolve?model=kiosk-2024&language=zh"), limit=300)

    status, body = call("POST", "/api/releases", COPY_V5_REAPPEAR)
    show("28. 提交 v5 草稿（exhibit 同名重现）", status, body, limit=200)
    v5 = body["release"]["id"]
    show("29. 发布 v5", *call("POST", f"/api/releases/{v5}/publish"), limit=300)
    show("30. 再扫 visit 老链接：沿同一发布链停用的链接遇到同名页重现也保持停用", *call("GET", f"/api/links/{visit_link}/resolve?model=kiosk-2024&language=zh"), limit=300)
    show("    查看该链接的当前链上状态（state=retired）", *call("GET", f"/api/links/{visit_link}"), limit=300)

    # 退回到 v2 后另发新版，从 v2 的发布链接续
    show("31. 退回到 v2（两种机型都能服务 v2）", *call("POST", f"/api/releases/{v2}/rollback"), limit=300)
    show("    退回后扫 visit 链接：按 v2 自己的发布链找回 visit 页", *call("GET", f"/api/links/{visit_link}/resolve?model=kiosk-2024&language=zh"))
    show("    v3 上领的 exhibit 链接因 v3 不在 v2 的发布链上：提示无对应页（not_on_chain）", *call("GET", f"/api/links/{branch_link}/resolve?model=kiosk-2024&language=zh"), limit=300)

    status, body = call("POST", "/api/releases", COPY_V6_AFTER_ROLLBACK)
    show("32. 退回后提交 v6 草稿（visit 改名 showcase）", status, body, limit=200)
    v6 = body["release"]["id"]
    show("33. 发布 v6（所据版号为当前生效的 v2，从该版接续发布链）", *call(
        "POST",
        f"/api/releases/{v6}/publish",
        {"base_release_id": v2, "page_destinations": {"visit": {"destination": "showcase"}}},
    ), limit=400)
    show("34. 扫 visit 链接：沿 v2 -> v6 续到 showcase 页", *call("GET", f"/api/links/{visit_link}/resolve?model=kiosk-2024&language=zh"))
    show("    侧支链接仍不在当前发布链上（v6 接续的是 v2，不含 v3/v4/v5）", *call("GET", f"/api/links/{branch_link}/resolve?model=kiosk-2024&language=zh"), limit=300)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
