from __future__ import annotations

import hashlib
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from doraku.config import DorakuConfig
from doraku.llm.cold_start import synthesize_personal_core_drafts
from doraku.llm.focus_classifier import classify_documents_for_focus_items
from doraku.llm.router import LLMRouter, bind_llm_usage_context
from doraku.observability.logger import StructuredLogger
from doraku.storage.coordinator import (
    VAULT_FILENAME_RE,
    StorageCoordinator,
    format_vault_filename,
)
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file
from doraku.storage.profile_cards import (
    parse_profile_cards_from_markdown,
    save_profile_cards,
    strip_citations,
)


def _unique_rel(vault_dir: Path, parent_rel: str, fname: str, *, used: set[str], current_rel: str) -> str:
    base_rel = f"{parent_rel}/{fname}"
    if base_rel == current_rel:
        used.add(base_rel)
        return base_rel
    candidate = base_rel
    seq = 2
    while candidate in used or (candidate != current_rel and (vault_dir / candidate).exists()):
        candidate = f"{parent_rel}/{fname[:-3]}_{seq}.md"
        seq += 1
    used.add(candidate)
    return candidate


async def migrate_vault_to_v2(
    cfg: DorakuConfig,
    *,
    router: LLMRouter | None = None,
    dry_run: bool = False,
    skip_llm: bool = False,
) -> dict[str, Any]:
    """Convert an existing Doraku v1 vault & SQLite DB to Wiki v2 with local git backup tags."""
    db = Database(cfg.db_path)
    coord = StorageCoordinator(cfg.vault_dir, cfg.runtime_dir, db, timezone_name=cfg.timezone)

    if not dry_run:
        coord.acquire_process_lock()

    try:
        if not dry_run:
            db.init_schema()

        ts_label = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        db_backup_path = ""
        old_tag_info: dict[str, Any] = {"tag": f"pre-v2-migration-{ts_label}(dry-run)", "commit": ""}

        # Collect inspection counts (used by both dry_run and live run)
        with db.connect() as conn:
            doc_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT d.id, d.title, d.source_type, d.current_version, d.rel_path, d.created_at,
                           COALESCE(
                               NULLIF((SELECT disc.channel FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1), ''),
                               d.source_type
                           ) AS channel,
                           COALESCE(
                               (SELECT disc.discovered_at FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1),
                               d.created_at
                           ) AS discovered_at
                    FROM documents d
                    ORDER BY d.created_at ASC, d.id ASC
                    """
                ).fetchall()
            ]
            ver_rows = [dict(r) for r in conn.execute("SELECT doc_id, version, rel_path, created_at FROM document_versions").fetchall()]
            prop_rows = [dict(r) for r in conn.execute("SELECT id, title, rel_path, created_at FROM proposals").fetchall()]
            vp_rows = [dict(r) for r in conn.execute("SELECT id, title, rel_path, created_at FROM viewpoints").fetchall()]
            pred_rows = [dict(r) for r in conn.execute("SELECT id, title, rel_path, created_at FROM predictions").fetchall()]

        docs_to_rename = [r for r in doc_rows if not VAULT_FILENAME_RE.match(Path(str(r["rel_path"])).name)]
        wiki_to_rename = [
            *[( "proposals", "proposal", r) for r in prop_rows if not VAULT_FILENAME_RE.match(Path(str(r["rel_path"])).name)],
            *[("viewpoints", "viewpoint", r) for r in vp_rows if not VAULT_FILENAME_RE.match(Path(str(r["rel_path"])).name)],
            *[("predictions", "prediction", r) for r in pred_rows if not VAULT_FILENAME_RE.match(Path(str(r["rel_path"])).name)],
        ]
        topics_dir = coord.vault_dir / "wiki" / "topics"
        legacy_topic_files = sorted(topics_dir.glob("*.md")) if topics_dir.exists() else []

        if dry_run:
            focus_abs = coord.vault_dir / "wiki" / "me" / "focus.md"
            focus_cards = (
                parse_profile_cards_from_markdown("focus", parse_markdown_file(focus_abs).frontmatter, parse_markdown_file(focus_abs).body)
                if focus_abs.exists()
                else []
            )
            return {
                "dry_run": True,
                "vault_dir": str(cfg.vault_dir),
                "runtime_dir": str(cfg.runtime_dir),
                "docs_total": len(doc_rows),
                "docs_to_rename": len(docs_to_rename),
                "wiki_to_rename": len(wiki_to_rename),
                "legacy_topics_to_remove": len(legacy_topic_files),
                "focus_items_detected": len(focus_cards),
                "skip_llm": skip_llm,
                "would_tag_old": old_tag_info["tag"],
            }

        # Phase 1: Backup SQLite DB + initialize local git + tag old wiki state
        if cfg.db_path.exists():
            cfg.state_dir.mkdir(parents=True, exist_ok=True)
            backup_file = cfg.state_dir / f"{cfg.db_path.name}.pre-v2-{ts_label}.bak"
            shutil.copy2(cfg.db_path, backup_file)
            db_backup_path = str(backup_file)

        coord.git.ensure_repo()
        old_tag_info = coord.git.tag_current(
            "pre-v2-migration",
            "Snapshot of old v1 wiki before Wiki v2 migration",
        )

        # Phase 2 & 3 & 4 inside batched git commit
        renamed_docs = 0
        renamed_wiki = 0
        removed_legacy_topics = 0
        tagged_relations = 0
        focus_items_count = 0
        methodology_cards_count = 0
        worldview_cards_count = 0

        v2_tag_name = f"wiki-v2-{ts_label}"
        with coord.batch_commit(
            f"migrate(v2): convert wiki to focus-tagged format (from {old_tag_info['tag']})",
            tag_after=v2_tag_name,
            allow_empty=True,
        ):
            used_paths: set[str] = set()
            doc_by_id = {str(r["id"]): r for r in doc_rows}

            # Rename document version files and update documents/document_versions/file_sync_stamps
            for ver in ver_rows:
                did = str(ver["doc_id"])
                vnum = int(ver["version"])
                old_rel = str(ver["rel_path"])
                doc_meta = doc_by_id.get(did)
                if doc_meta is None:
                    continue
                if VAULT_FILENAME_RE.match(Path(old_rel).name):
                    used_paths.add(old_rel)
                    continue

                ch = str(doc_meta["channel"] or "")
                st = str(doc_meta["source_type"] or "doc")
                src_prefix = ch if ch and ch not in {"bookmark", "personal_import"} else st
                fname = format_vault_filename(
                    src_prefix,
                    str(doc_meta["title"] or did),
                    timestamp=doc_meta["discovered_at"] or doc_meta["created_at"],
                    version=vnum,
                    timezone_name=coord.timezone_name,
                )
                parent_rel = Path(old_rel).parent.as_posix()
                new_rel = _unique_rel(coord.vault_dir, parent_rel, fname, used=used_paths, current_rel=old_rel)

                old_abs = coord.vault_dir / old_rel
                new_abs = coord.vault_dir / new_rel
                if old_abs.exists() and new_rel != old_rel:
                    new_abs.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(old_abs), str(new_abs))
                    disk_text = new_abs.read_text(encoding="utf-8")
                    disk_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
                    with db.connect() as conn:
                        conn.execute(
                            "UPDATE document_versions SET rel_path = ? WHERE doc_id = ? AND version = ?",
                            (new_rel, did, vnum),
                        )
                        if vnum == int(doc_meta["current_version"]):
                            conn.execute("UPDATE documents SET rel_path = ? WHERE id = ?", (new_rel, did))
                        conn.execute("DELETE FROM file_sync_stamps WHERE rel_path = ?", (old_rel,))
                    coord._record_sync_stamp(new_rel, new_abs, disk_sha, disk_text)
                    renamed_docs += 1

            # Rename proposals, viewpoints, predictions
            for table, source_tag, row in wiki_to_rename:
                rid = str(row["id"])
                old_rel = str(row["rel_path"])
                fname = format_vault_filename(
                    source_tag,
                    str(row.get("title") or rid),
                    timestamp=row.get("created_at"),
                    timezone_name=coord.timezone_name,
                )
                parent_rel = Path(old_rel).parent.as_posix()
                new_rel = _unique_rel(coord.vault_dir, parent_rel, fname, used=used_paths, current_rel=old_rel)
                old_abs = coord.vault_dir / old_rel
                new_abs = coord.vault_dir / new_rel
                if old_abs.exists() and new_rel != old_rel:
                    new_abs.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(old_abs), str(new_abs))
                    disk_text = new_abs.read_text(encoding="utf-8")
                    disk_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
                    with db.connect() as conn:
                        conn.execute(f"UPDATE {table} SET rel_path = ? WHERE id = ?", (new_rel, rid))
                        conn.execute("UPDATE wiki_pages SET rel_path = ? WHERE rel_path = ?", (new_rel, old_rel))
                        conn.execute("UPDATE page_links SET from_rel_path = ? WHERE from_rel_path = ?", (new_rel, old_rel))
                        conn.execute("DELETE FROM file_sync_stamps WHERE rel_path = ?", (old_rel,))
                    coord._record_sync_stamp(new_rel, new_abs, disk_sha, disk_text)
                    renamed_wiki += 1

            # Phase 3a: Convert focus.md preserving manual edits in body
            focus_abs = coord.vault_dir / "wiki" / "me" / "focus.md"
            if focus_abs.exists():
                parsed_focus = parse_markdown_file(focus_abs)
                focus_cards = parse_profile_cards_from_markdown("focus", parsed_focus.frontmatter, parsed_focus.body)
                save_profile_cards(
                    coord,
                    "focus",
                    focus_cards,
                    status=str(parsed_focus.frontmatter.get("status") or "confirmed"),
                    log_event=("migrate_v2", "focus"),
                )
                focus_items_count = len(focus_cards)

            # Phase 3b: Convert methodology.md & worldview.md
            with db.connect() as conn:
                has_self_blocks = int(conn.execute("SELECT COUNT(*) FROM documents WHERE is_self = 1 AND status = 'active'").fetchone()[0]) > 0

            if not skip_llm and router is not None and has_self_blocks:
                with bind_llm_usage_context("migrate_v2", "draft_me_core"):
                    await synthesize_personal_core_drafts(coord, router)
                for kind_name in ("methodology", "worldview"):
                    p = coord.vault_dir / "wiki" / "me" / f"{kind_name}.md"
                    if p.exists():
                        parsed_k = parse_markdown_file(p)
                        cards_k = parse_profile_cards_from_markdown(kind_name, parsed_k.frontmatter, parsed_k.body)
                        if kind_name == "methodology":
                            methodology_cards_count = len(cards_k)
                        else:
                            worldview_cards_count = len(cards_k)
            else:
                for kind_name in ("methodology", "worldview"):
                    p = coord.vault_dir / "wiki" / "me" / f"{kind_name}.md"
                    if p.exists():
                        parsed_k = parse_markdown_file(p)
                        cards_k = parse_profile_cards_from_markdown(
                            kind_name,
                            parsed_k.frontmatter,
                            strip_citations(parsed_k.body),
                        )
                        save_profile_cards(
                            coord,
                            kind_name,
                            cards_k,
                            status=str(parsed_k.frontmatter.get("status") or "confirmed"),
                            log_event=("migrate_v2", kind_name),
                        )
                        if kind_name == "methodology":
                            methodology_cards_count = len(cards_k)
                        else:
                            worldview_cards_count = len(cards_k)

            # Phase 4: Remove obsolete wiki/topics/*.md from active working tree (preserved in old git tag)
            for tf in legacy_topic_files:
                tf.unlink()
                removed_legacy_topics += 1
            with db.connect() as conn:
                conn.execute("DELETE FROM wiki_pages WHERE page_type = 'topic' OR rel_path LIKE 'wiki/topics/%'")
                conn.execute("DELETE FROM page_links WHERE from_rel_path LIKE 'wiki/topics/%'")
                conn.execute("DELETE FROM file_sync_stamps WHERE rel_path LIKE 'wiki/topics/%'")
                conn.execute("DELETE FROM search_fts WHERE scope = 'wiki/topics'")

            if not skip_llm and router is not None and focus_items_count > 0:
                with bind_llm_usage_context("migrate_v2", "classify_focus"):
                    cls_res = await classify_documents_for_focus_items(coord, router)
                    tagged_relations = int(cls_res.get("tagged_relations") or 0)

            db.set_app_state("wiki_format_version", "2")
            coord.rebuild_index_md()

        tags = coord.git.list_tags(limit=5)
        actual_new_tag = next((t["name"] for t in tags if t["name"].startswith(v2_tag_name)), v2_tag_name)

        return {
            "dry_run": False,
            "vault_dir": str(cfg.vault_dir),
            "runtime_dir": str(cfg.runtime_dir),
            "db_backup": db_backup_path,
            "old_tag": old_tag_info["tag"],
            "old_commit": old_tag_info["commit"],
            "new_tag": actual_new_tag,
            "new_commit": coord.git.head_sha(),
            "renamed_docs": renamed_docs,
            "renamed_wiki": renamed_wiki,
            "removed_legacy_topics": removed_legacy_topics,
            "focus_items_count": focus_items_count,
            "methodology_cards_count": methodology_cards_count,
            "worldview_cards_count": worldview_cards_count,
            "tagged_relations": tagged_relations,
        }
    finally:
        if not dry_run:
            coord.release_process_lock()


async def run_migration_cli(
    cfg: DorakuConfig,
    *,
    dry_run: bool = False,
    skip_llm: bool = False,
) -> dict[str, Any]:
    router: LLMRouter | None = None
    if not dry_run and not skip_llm:
        db = Database(cfg.db_path)
        logger = StructuredLogger(cfg.logs_dir, retention_days=cfg.log_retention_days, mirror_stdout=False)
        router = LLMRouter(cfg, cfg.runtime_dir, logger, db=db)
    return await migrate_vault_to_v2(cfg, router=router, dry_run=dry_run, skip_llm=skip_llm)
