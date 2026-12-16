from pathlib import Path

DASHBOARD_TSX = Path(__file__).resolve().parents[1] / "client" / "src" / "pages" / "Dashboard.tsx"
I18N_TS = Path(__file__).resolve().parents[1] / "client" / "src" / "hooks" / "use-i18n.ts"


def test_dashboard_uses_customer_facing_entries_not_backend_ops_statuses():
    src = DASHBOARD_TSX.read_text(encoding="utf-8")

    assert 'apiGet<CategoriesResponse>("/api/categories?mode=used")' in src
    assert 'apiGet<Stats>("/api/stats")' in src
    assert "Promise.all" not in src
    assert "setStats(data)" in src
    assert "setCategories(normalizeCategories(data.categories))" in src
    assert "loadLatestWeeklyDashboard()" in src
    assert "setWeekly(data)" in src
    assert "WeeklyDashboardSection" in src
    assert "data={weekly}" in src
    assert "weekly?.publicationCount" in src
    assert "isThisCalendarWeek" not in src
    assert "buildFileDetailPath(url" in src
    assert "databaseCategoryPath(category.name)" in src
    assert 'href: "/chat"' in src

    banned_dashboard_terms = [
        "cataloged_files",
        "active_tasks",
        "task_center",
        "knowledge_bases",
        "RAG",
        "chunk",
        "embedding",
    ]
    for term in banned_dashboard_terms:
        assert term not in src


def test_dashboard_stat_cards_and_material_shortcuts_link_to_their_own_views():
    src = DASHBOARD_TSX.read_text(encoding="utf-8")

    entries = (
        ("label", "dashboard.original_files", "/database?view=files"),
        ("label", "dashboard.categories", "/categories"),
        ("label", "dashboard.this_week_count", "/weekly"),
        ("label", "dashboard.sources", "/source-portals"),
        ("title", "dashboard.browse_materials", "/database"),
        ("title", "dashboard.recent_intake", "/database?order_by=first_seen&order_dir=desc"),
    )
    for field, key, destination in entries:
        assert any(
            f'{field}: t("{key}")' in line and f'href: "{destination}"' in line
            for line in src.splitlines()
        )
    assert "focus-visible:ring-2" in src
    assert "focus-visible:ring-primary" in src


def test_dashboard_i18n_has_customer_facing_en_and_zh_labels():
    src = I18N_TS.read_text(encoding="utf-8")

    expected_keys = [
        "dashboard.original_files",
        "dashboard.categories",
        "dashboard.this_week_additions",
        "dashboard.browse_materials",
        "dashboard.recent_intake",
        "dashboard.ask_agent",
        "dashboard.no_weekly_files",
        "dashboard.new_materials_count",
        "dashboard.explanation_missing",
        "dashboard.explanation_empty",
        "dashboard.explanation_unavailable",
        "dashboard.explanation_failed",
        "dashboard.snapshot_unavailable",
        "dashboard.snapshot_unavailable_desc",
        "dashboard.no_weekly_snapshot",
        "dashboard.no_weekly_snapshot_desc",
        "dashboard.files_unavailable",
        "weekly.title",
        "weekly.subtitle",
        "weekly.no_highlights",
        "weekly.no_highlights_desc",
        "weekly.load_error",
    ]
    for key in expected_keys:
        assert src.count(f'"{key}"') == 2

    for key, english, chinese in (
        ("dashboard.original_files", "Original Files", "原件"),
        ("dashboard.browse_materials", "Latest Materials", "最新资料"),
        ("dashboard.recent_intake", "Recently Collected", "最近入库"),
    ):
        assert f'"{key}": "{english}"' in src
        assert f'"{key}": "{chinese}"' in src

    assert "Ask Agent" in src
    assert "询问 Agent" in src


def test_dashboard_weekly_card_drops_backend_metadata_keys():
    src = I18N_TS.read_text(encoding="utf-8")

    banned_keys = [
        "dashboard.weekly_period_start",
        "dashboard.weekly_period_end",
        "dashboard.snapshot_generated_at",
        "dashboard.explanation_generated_at",
        "dashboard.weekly_status",
        "dashboard.status_published",
        "dashboard.weekly_file_count",
        "dashboard.weekly_explanation",
    ]
    for key in banned_keys:
        assert f'"{key}"' not in src

    # Human-facing placeholder copy replaces the technical
    # "Explanation has not been generated" wording.
    assert "Explanation has not been generated" not in src
    assert "A summary for this week is being prepared." in src
    assert "本周摘要正在生成中" in src


def test_dashboard_keeps_categories_preview_header_link_and_adds_stat_link():
    src = DASHBOARD_TSX.read_text(encoding="utf-8")
    i18n_src = I18N_TS.read_text(encoding="utf-8")

    # The duplicate Start Here quick action remains removed.
    assert 't("dashboard.browse_categories")' not in src

    # The preview header remains the sole direct JSX link; the stat card
    # destination is supplied through its data object.
    assert src.count('href="/categories"') == 1
    assert src.count('href: "/categories"') == 1

    # i18n: view_all_categories defined once in English and once in Chinese.
    assert i18n_src.count('"dashboard.view_all_categories"') == 2
    assert '"View all categories"' in i18n_src
    assert '"查看全部分类"' in i18n_src

    # Weekly Additions still relies on dashboard.view_all (kept, 2x in i18n).
    assert i18n_src.count('"dashboard.view_all"') == 2
