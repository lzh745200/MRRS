"""
Tests for help.py — static help articles API (no auth required, no DB needed).
"""

BASE = "/api/v1/system/help"


class TestGetCategories:
    def test_returns_categories(self, auth_client):
        resp = auth_client.get(f"{BASE}/categories")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        cats = data["data"]["categories"]
        assert len(cats) >= 5
        keys = {c["key"] for c in cats}
        assert "quick_start" in keys
        assert "faq" in keys
        for c in cats:
            assert c["count"] >= 1


class TestGetArticles:
    def test_all(self, auth_client):
        resp = auth_client.get(f"{BASE}/articles")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["data"]["total"] >= 31
        assert len(data["data"]["items"]) <= 50

    def test_one_pager_article_present(self, auth_client):
        """管理员一页纸（id=31）：七段齐全（含回填段与求助段）且有截图占位。"""
        resp = auth_client.get(f"{BASE}/articles/31")
        assert resp.status_code == 200
        article = resp.json()["data"]
        assert article["category"] == "admin"
        content = article["content"]
        for marker in ("【①", "【②", "【③", "【④", "【⑤", "【⑥ 回填工具使用与签字】", "【⑦ 出问题找谁】"):
            assert marker in content
        assert "〔截图占位：" in content
        assert "conflicts" in content

    def test_filter_by_category(self, auth_client):
        resp = auth_client.get(f"{BASE}/articles?category=faq")
        assert resp.status_code == 200
        items = resp.json()["data"]["items"]
        assert all(a["category"] == "faq" for a in items)

    def test_search_by_keyword(self, auth_client):
        resp = auth_client.get(f"{BASE}/articles?keyword=资金")
        assert resp.status_code == 200
        items = resp.json()["data"]["items"]
        assert len(items) >= 1

    def test_pagination(self, auth_client):
        resp = auth_client.get(f"{BASE}/articles?page=1&page_size=2")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert len(data["items"]) == 2
        assert data["total"] >= 6


class TestGetArticleDetail:
    def test_found(self, auth_client):
        resp = auth_client.get(f"{BASE}/articles/1")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["id"] == 1
        assert data["title"] == "系统快速入门指南"

    def test_not_found(self, auth_client):
        resp = auth_client.get(f"{BASE}/articles/999")
        assert resp.status_code == 404


class TestSearch:
    def test_empty_query_returns_empty(self, auth_client):
        resp = auth_client.get(f"{BASE}/search?q=")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["total"] == 0
        assert data["items"] == []

    def test_search_by_title(self, auth_client):
        resp = auth_client.get(f"{BASE}/search?q=资金管理")
        assert resp.status_code == 200
        items = resp.json()["data"]["items"]
        assert len(items) >= 1
        assert items[0]["relevance_score"] >= 5

    def test_search_by_content(self, auth_client):
        resp = auth_client.get(f"{BASE}/search?q=离线地图")
        assert resp.status_code == 200
        items = resp.json()["data"]["items"]
        assert len(items) >= 1

    def test_search_by_tag(self, auth_client):
        resp = auth_client.get(f"{BASE}/search?q=架构")
        assert resp.status_code == 200
        items = resp.json()["data"]["items"]
        assert len(items) >= 1

    def test_limit(self, auth_client):
        resp = auth_client.get(f"{BASE}/search?q=管理&limit=1")
        assert resp.status_code == 200
        items = resp.json()["data"]["items"]
        assert len(items) == 1

    def test_no_match(self, auth_client):
        resp = auth_client.get(f"{BASE}/search?q=zzzznonexistent")
        assert resp.status_code == 200
        assert resp.json()["data"]["total"] == 0


class TestHelpContentConsistency:
    def test_no_registration_guidance_in_help_articles(self):
        """系统已不提供注册功能，帮助中心不得再出现注册流程/入口文案。"""
        from app.api.v1.system.help import _HELP_ARTICLES

        for article in _HELP_ARTICLES:
            text = " ".join([
                article.get("title", ""),
                article.get("content", ""),
                " ".join(article.get("tags", [])),
            ])
            assert "注册" not in text, f"帮助文章仍含注册说明: {article['id']} {article['title']}"

    def test_help_never_exposes_factory_admin_password(self):
        """帮助中心是登录后所有角色都能打开的页面，不得出现超级管理员初始口令。"""
        from app.api.v1.system.help import _HELP_ARTICLES
        from app.core.constants import FACTORY_ADMIN_PASSWORD

        for article in _HELP_ARTICLES:
            text = article.get("content", "") + article.get("title", "")
            assert FACTORY_ADMIN_PASSWORD not in text, article["id"]

    def test_no_stale_four_digit_verification_code(self):
        """恢复码自 v1.18.48 起为 8 位随机数，帮助中心不得再出现 4 位校验码口径。"""
        from app.api.v1.system.help import _HELP_ARTICLES

        for article in _HELP_ARTICLES:
            text = article.get("content", "")
            assert "4 位校验码" not in text and "4位校验码" not in text, article["id"]
            assert "校验码" not in text, f"旧称「校验码」已统一为「恢复码」: {article['id']}"

    def test_console_paths_use_current_group_names(self):
        """菜单路径必须落在 v1.18.68 收敛后的 6 个聚合页上。

        历史文案大量引用「系统管理 → 用户与角色」等已不存在的层级，
        本用例把 6 个聚合页名作为白名单，防止再次漂移。
        """
        import re

        from app.api.v1.system.help import _HELP_ARTICLES

        groups = {"组织与权限", "安全与审计", "运维与监控", "备份与存储", "系统设置", "关于与反馈"}
        pattern = re.compile(r"系统管理\s*→\s*([^」\n，；。]+)")
        for article in _HELP_ARTICLES:
            for match in pattern.finditer(article.get("content", "")):
                first = match.group(1).split("→")[0].strip()
                assert first in groups, (
                    f"帮助文章 {article['id']} 使用了过时菜单层级: {match.group(0)}"
                )


class TestSystemInfo:
    def test_returns_info(self, auth_client):
        resp = auth_client.get(f"{BASE}/system-info")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["short_name"] == "帮扶振兴"
        assert len(data["features"]) >= 5
