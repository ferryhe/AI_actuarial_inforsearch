from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "client" / "src"
KNOWLEDGE_TSX = ROOT / "pages" / "Knowledge.tsx"
KB_DETAIL_TSX = ROOT / "pages" / "KBDetail.tsx"
DATABASE_TSX = ROOT / "pages" / "Database.tsx"
CHAT_TSX = ROOT / "pages" / "Chat.tsx"
FILE_DETAIL_TSX = ROOT / "pages" / "FileDetail.tsx"
I18N_TS = ROOT / "hooks" / "use-i18n.ts"


def test_knowledge_management_controls_are_permission_gated():
    src = KNOWLEDGE_TSX.read_text(encoding="utf-8")

    assert 'import { useAuth } from "@/context/AuthContext";' in src
    assert 'const canManageCatalog = permissions.includes("catalog.write");' in src
    assert 'const canManageChunkProfiles = permissions.includes("config.write");' in src
    assert 'const canRunKnowledgeTasks = permissions.includes("tasks.run");' in src
    assert "{canManageCatalog && (" in src
    assert "{canRunKnowledgeTasks && reembedRequired && (" in src
    assert '{canManageCatalog && <div className="w-px bg-border" />}' in src
    assert "{canManageCatalog && (" in src and "data-testid={`button-delete-kb-${kbId}`}" in src
    assert "{canManageChunkProfiles && (" in src and 'data-testid="button-create-profile"' in src
    assert "{canManageChunkProfiles && (" in src and 'data-testid="button-toggle-cleanup"' in src


def test_create_and_index_requires_catalog_and_task_permissions():
    src = KNOWLEDGE_TSX.read_text(encoding="utf-8")

    assert 'data-testid="button-submit-kb"' in src
    start = src.index('data-testid="button-submit-kb-index"')
    gated_create_and_index = src[src.rfind("{canRunKnowledgeTasks && (", 0, start) : start]
    assert "onClick={() => handleCreateKB(true)}" in gated_create_and_index


def test_plain_kb_create_does_not_require_task_diagnostics():
    src = KNOWLEDGE_TSX.read_text(encoding="utf-8")

    assert "if (!kbForm.embedding_identity_key) return;" not in src
    plain_create = src[
        src.index('data-testid="button-submit-kb"') - 700 : src.index(
            'data-testid="button-submit-kb"'
        )
    ]
    assert "|| !kbForm.embedding_identity_key" not in plain_create


def test_kb_detail_admin_controls_are_permission_gated():
    src = KB_DETAIL_TSX.read_text(encoding="utf-8")

    assert 'import { useAuth } from "@/context/AuthContext";' in src
    assert 'const canManageCatalog = permissions.includes("catalog.write");' in src
    assert 'const canRunKnowledgeTasks = permissions.includes("tasks.run");' in src
    assert "const canBindFiles = canManageCatalog && Boolean(meta?.chunk_profile_id);" in src
    assert "{canManageCatalog && (" in src and 'data-testid="input-kb-edit-name"' in src
    assert "{canManageCatalog && (" in src and 'data-testid="button-add-category"' in src
    assert "{canRunKnowledgeTasks && (" in src and 'data-testid="button-index-incremental"' in src
    assert "{canRunKnowledgeTasks && (" in src and 'data-testid="button-index-rebuild"' in src
    assert "{canManageCatalog && (" in src and "data-testid={`button-remove-file-${i}`}" in src
    assert "onClick={loadPendingFiles}" in src and "canRunKnowledgeTasks" in src
    assert (
        "{canRunKnowledgeTasks && (" in src
        and 'data-testid="toggle-ready-data-automatic-build"' in src
    )


def test_database_sensitive_controls_are_permission_gated():
    src = DATABASE_TSX.read_text(encoding="utf-8")
    i18n = I18N_TS.read_text(encoding="utf-8")

    assert "FILE_DELETION_AUTH_TOKEN" not in src
    assert "setStoredAuthToken" not in src
    assert "window.prompt" not in src
    assert 'import { useAuth } from "@/context/AuthContext";' in src
    assert 'const mayDeleteFiles = permissions.includes("files.delete");' in src
    assert 'const canDeleteFiles = mayDeleteFiles && view === "files";' in src
    assert 'const canDownloadFiles = permissions.includes("files.download");' in src
    assert 'const canExportFiles = permissions.includes("export.read");' in src
    assert 'const canExportFull = permissions.includes("export.full");' in src
    assert "{canExportFiles && (" in src and 'data-testid="button-export-csv"' in src
    assert '{t("db.export_csv")}' in src
    assert '"db.export_csv": "Export current filtered results"' in i18n
    assert '"db.export_csv": "导出当前筛选结果"' in i18n
    assert "{canExportFull && (" in src and 'data-testid="button-export-full-csv"' in src
    assert 't("db.export_full_confirm")' in src
    assert '.replace("{deleted}", deleted)' in src
    assert '.replace("{internal}", internal)' in src
    assert '"db.export_selection_on": "On"' in i18n
    assert '"db.export_selection_off": "Off"' in i18n
    assert '"db.export_selection_on": "开启"' in i18n
    assert '"db.export_selection_off": "关闭"' in i18n
    assert 'data-testid="checkbox-export-internal-fields"' in src
    assert "{canDeleteFiles && (" in src and 'data-testid="button-bulk-delete"' in src
    assert "{canDeleteFiles && (" in src and 'data-testid="checkbox-include-deleted"' in src
    assert "{canDownloadFiles && (" in src and "data-testid={`button-download-${i}`}" in src
    assert "{canDownloadFiles && (" in src and "data-testid={`button-download-mobile-${i}`}" in src


def test_chat_persistent_conversations_require_chat_conversations_permission():
    src = CHAT_TSX.read_text(encoding="utf-8")

    assert 'const canUseConversations = permissions.includes("chat.conversations");' in src
    assert "if (canUseConversations) {" in src and "loadConversations();" in src
    assert "if (!canUseConversations) return;" in src
    assert "{canUseConversations && (" in src and 'data-testid="button-new-conversation"' in src
    assert (
        "disabled={!canUseConversations}" in src
        and 'data-testid="button-toggle-documents-panel"' in src
    )
    assert 'sidebarTab === "conversations" && canUseConversations ? (' in src


def test_file_detail_uses_real_task_permission_not_rag_write():
    src = FILE_DETAIL_TSX.read_text(encoding="utf-8")

    assert "rag.write" not in src
    assert 'const canRunTasks = permissions.includes("tasks.run");' in src
    assert "const canModifyChunk = canRunTasks && hasMarkdown" in src
