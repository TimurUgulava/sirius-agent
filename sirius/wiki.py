"""Markdown-вики (совместимая с Obsidian) и граф знаний команды.

Особенности:
- Открытый реестр узлов и связей в `WIKI-GRAPH.md` (люди, клиенты, проекты,
  продукты, решения, договорённости, процессы, созвоны, материалы).
- Обновление страниц по разделам `## ...` без потери старого текста: длинная
  хроника переносится в архивную подстраницу, а не обрезается.
- Закрытая папка `закрыто/` индексируется с меткой `owner` и доступна только
  владельцу в личке.
- Страницы из `PROTECTED_PAGES` (например, `процессы/правила-команды.md`)
  читаются ботом, но не перезаписываются автоматическим разбором дня.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import logging
from pathlib import Path
import re
import subprocess

log = logging.getLogger("sirius.wiki")

CONFIG_FILE = "WIKI-GRAPH.md"
PROTECTED_PAGES = ("процессы/правила-команды.md",)
CLOSED_FOLDER = "закрыто"
ARCHIVE_FOLDER = "архив"
PROJECT_BLOCKS_FOLDER = "проекты"
MAX_CHRONICLE_LINES = 35

DEFAULT_GRAPH_CONFIG = """# Граф вики

Реестр типов узлов и связей базы знаний команды.
Чтобы добавить новый тип сущности, добавь строку в таблицу «Узлы» — папка станет доступна автоматически.

## Узлы

| тип | папка | разделы | подсказка |
|---|---|---|---|
| человек | люди | Суть сейчас; Роль и зоны; Открытое; Хроника | участник команды или ключевой контакт |
| клиент | клиенты | Суть сейчас; Действующее; Открытое; Хроника | заказчик или партнёр |
| проект | проекты | Суть сейчас; Кто ведёт; Открытое; Решения; Хроника | проект или направление работы |
| продукт | продукты | Суть сейчас; Для кого; Открытое; Хроника | продукт, сервис или фича |
| решение | решения | Суть; Почему; Кто решил; Хроника | важное принятое решение |
| договорённость | договорённости | Суть; С кем; Срок; Хроника | внешнее или внутреннее обязательство |
| процесс | процессы | Суть сейчас; Как устроено; Открытое; Хроника | регламент, правило или договорённость команды |
| созвон | сессии | Протокол; Дословно | запись и протокол созвона |
| материал | материалы | Суть сейчас; Где лежит; Хроника | документ, гайд, таблица, презентация |

## Связи

| связь | от | к | обратная |
|---|---|---|---|
| ведёт | человек | проект, клиент | кто ведёт |
| клиент проекта | проект | клиент | проекты клиента |
| решение по | решение | проект, клиент, продукт | решения |
| договорились с | договорённость | клиент, человек | договорённости |
| участвовал | человек | созвон | участники |
| упоминает | * | * | упомянут в |
"""

DEFAULT_RULES_DOC = """# Правила ведения вики

Эту папку ведёт командный ассистент Сириус вместе с командой. Её можно открыть как Vault в **Obsidian**.

1. Каждая страница лежит в тематической папке из `WIKI-GRAPH.md` и имеет заголовок `# Название`.
2. Связи между страницами пишутся как `[[папка/слаг]]` — Obsidian строит по ним граф, а Сириус использует их при поиске.
3. Страница `процессы/правила-команды.md` защищена от автоперезаписи: туда руководитель может записать ключевые принципы команды.
4. Папка `закрыто/` предназначена только для владельца бота (непубличные заметки и вырезанные фрагменты созвонов).
"""


@dataclass
class NodeType:
    name: str
    folder: str
    sections: list[str]
    hint: str


@dataclass
class GraphConfig:
    types: dict[str, NodeType] = field(default_factory=dict)
    folders: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)


def slugify(text: str) -> str:
    s = (text or "").strip().lower()
    s = re.sub(r"[^\wа-яё-]", "-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-_")
    return s[:64] or "untitled"


def parse_graph_config(text: str) -> GraphConfig:
    cfg = GraphConfig()
    in_nodes = False
    header_skipped = False
    for idx, raw in enumerate((text or "").splitlines(), 1):
        s = raw.strip()
        if s.startswith("## "):
            in_nodes = s[3:].strip().lower().startswith("узл")
            header_skipped = False
            continue
        if not in_nodes or not (s.startswith("|") and s.endswith("|")):
            continue
        cells = [c.strip() for c in s[1:-1].split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c or "-") for c in cells):
            continue
        if not header_skipped:
            header_skipped = True
            continue
        if len(cells) < 4:
            cfg.errors.append(f"строка {idx}: ожидалось 4 колонки")
            continue
        t_name, folder, secs_raw, hint = cells[:4]
        folder = folder.strip("/ ").lower()
        if not t_name or not folder:
            continue
        secs = [x.strip() for x in secs_raw.split(";") if x.strip()]
        cfg.types[t_name.lower()] = NodeType(t_name.lower(), folder, secs, hint)
        cfg.folders.add(folder)
    return cfg


class WikiManager:
    def __init__(self, root: Path, store=None):
        self.root = Path(root)
        self.store = store

    def ensure_initialized(self, team_name: str = "Команда") -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        graph_file = self.root / CONFIG_FILE
        if not graph_file.exists():
            graph_file.write_text(DEFAULT_GRAPH_CONFIG, encoding="utf-8")
        rules_file = self.root / "WIKI-RULES.md"
        if not rules_file.exists():
            rules_file.write_text(DEFAULT_RULES_DOC, encoding="utf-8")

        gcfg = self.graph_config()
        for folder in sorted(gcfg.folders | {CLOSED_FOLDER, ARCHIVE_FOLDER}):
            (self.root / folder).mkdir(parents=True, exist_ok=True)

        manifest_file = self.root / "процессы" / "правила-команды.md"
        if not manifest_file.exists():
            manifest_file.write_text(
                f"---\ntype: процесс\nupdated: {date.today().isoformat()}\n---\n\n"
                f"# Правила работы ({team_name})\n\n"
                "## Суть сейчас\n"
                "Здешние договорённости Сириус учитывает при ответах на вопросы «как у нас принято». "
                "Автоматический вечерний разбор эту страницу не перезаписывает.\n",
                encoding="utf-8",
            )

        if not (self.root / "index.md").exists():
            self.rebuild_index()

        if not (self.root / ".git").exists():
            try:
                subprocess.run(["git", "init", "-q"], cwd=str(self.root), check=False, timeout=10)
                subprocess.run(["git", "add", "-A"], cwd=str(self.root), check=False, timeout=10)
                subprocess.run(
                    ["git", "-c", "user.name=Sirius", "-c", "user.email=sirius@local", "commit", "-qm", "init wiki"],
                    cwd=str(self.root),
                    check=False,
                    timeout=10,
                )
            except OSError:
                pass

    def graph_config(self) -> GraphConfig:
        p = self.root / CONFIG_FILE
        txt = p.read_text(encoding="utf-8") if p.exists() else DEFAULT_GRAPH_CONFIG
        return parse_graph_config(txt)

    def allowed_folders(self, *, include_sessions: bool = True) -> list[str]:
        folders = set(self.graph_config().folders)
        if not include_sessions:
            folders.discard("сессии")
        return sorted(folders)

    def is_protected(self, rel_path: str) -> bool:
        norm = rel_path.strip().strip("/").lower()
        if not norm.endswith(".md"):
            norm += ".md"
        return norm in {p.lower() for p in PROTECTED_PAGES}

    def is_closed(self, rel_path: str) -> bool:
        parts = [p for p in rel_path.strip("/").split("/") if p]
        return bool(parts and parts[0].lower() == CLOSED_FOLDER)

    def is_project_block(self, rel_path: str) -> bool:
        """Закрытая мини-вики проекта: `проекты/<код>/<страница>.md` (3+ сегмента)."""
        parts = [p for p in (rel_path or "").replace("\\", "/").strip("/").split("/") if p]
        return len(parts) >= 3 and parts[0].lower() == PROJECT_BLOCKS_FOLDER

    def project_block_pages(self, code: str) -> list[tuple[str, str, str]]:
        """Все содержательные страницы закрытого блока `проекты/<code_slug>/` (без index.md и log.md)."""
        slug = re.sub(r"[^a-z0-9_-]+", "-", (code or "").strip().lower()).strip("-")
        if not slug:
            return []
        folder = self.root / PROJECT_BLOCKS_FOLDER / slug
        if not folder.is_dir():
            return []
        out: list[tuple[str, str, str]] = []
        for p in sorted(folder.rglob("*.md")):
            if p.is_symlink() or not p.is_file():
                continue
            if p.name.lower() in ("index.md", "log.md"):
                continue
            rel = p.relative_to(self.root).as_posix()
            try:
                body = p.read_text(encoding="utf-8")
            except OSError:
                continue
            m_up = re.search(r"(?m)^updated:\s*(\S+)", body)
            upd = m_up.group(1) if m_up else ""
            out.append((rel, body, upd))
        return out

    def normalize_rel(self, rel_path: str, *, allow_closed: bool = False) -> str | None:
        clean = (rel_path or "").strip().replace("\\", "/").strip("/")
        if clean.endswith(".md"):
            clean = clean[:-3]
        parts = [p for p in clean.split("/") if p and p not in (".", "..")]
        if len(parts) != 2:
            return None
        folder = parts[0].lower()
        allowed = set(self.graph_config().folders) | ({CLOSED_FOLDER} if allow_closed else set()) | {ARCHIVE_FOLDER}
        if folder not in allowed:
            return None
        return f"{folder}/{slugify(parts[1])}.md"

    def all_pages(self, *, include_closed: bool = False,
                  include_project_blocks: bool = False) -> list[tuple[str, str]]:
        if not self.root.exists():
            return []
        out: list[tuple[str, str]] = []
        for p in sorted(self.root.rglob("*.md")):
            rel = p.relative_to(self.root).as_posix()
            if "/" not in rel:
                continue  # пропускаем корневые index.md, WIKI-GRAPH.md, WIKI-RULES.md
            if not include_closed and self.is_closed(rel):
                continue
            if not include_project_blocks and self.is_project_block(rel):
                continue
            try:
                out.append((rel, p.read_text(encoding="utf-8")))
            except OSError:
                continue
        return out

    def read_page(self, rel_path: str) -> str | None:
        norm = self.normalize_rel(rel_path, allow_closed=True)
        if not norm:
            return None
        p = self.root / norm
        return p.read_text(encoding="utf-8") if p.exists() else None

    def upsert_section(
        self,
        rel_path: str,
        title: str,
        section: str,
        block_text: str,
        *,
        node_type: str = "",
        updated: str | None = None,
        by_owner: bool = False,
        allow_closed: bool = False,
    ) -> str | None:
        """Обновляет или создаёт страницу по разделам без потери прежних фактов."""
        norm = self.normalize_rel(rel_path, allow_closed=allow_closed)
        if not norm:
            return None
        if self.is_protected(norm) and not by_owner:
            return None

        stamp = updated or date.today().isoformat()
        target = self.root / norm
        target.parent.mkdir(parents=True, exist_ok=True)

        if not target.exists():
            ntype = node_type or self._infer_type(norm.split("/")[0])
            front = f"---\ntype: {ntype}\nupdated: {stamp}\n---\n\n"
            body = f"{front}# {title.strip()}\n\n## {section.strip()}\n{block_text.strip()}\n"
            target.write_text(body, encoding="utf-8")
        else:
            existing = target.read_text(encoding="utf-8")
            body = self._merge_section(norm, existing, section.strip(), block_text.strip(), stamp)
            target.write_text(body, encoding="utf-8")

        self._after_write(norm, body, stamp)
        return norm

    def write_session_page(self, slug_date_title: str, title: str,
                           protocol: str, verbatim_public: str,
                           *, updated: str | None = None) -> str | None:
        stamp = updated or date.today().isoformat()
        norm = f"сессии/{slugify(slug_date_title)}.md"
        target = self.root / norm
        target.parent.mkdir(parents=True, exist_ok=True)
        verbatim_block = verbatim_public.strip() or "_Дословная стенограмма закрыта по решению участников._"
        body = (
            f"---\ntype: созвон\nupdated: {stamp}\n---\n\n"
            f"# {title.strip()}\n\n"
            f"## Протокол\n{protocol.strip()}\n\n"
            f"## Дословно\n{verbatim_block}\n"
        )
        target.write_text(body, encoding="utf-8")
        self._after_write(norm, body, stamp)
        return norm

    def write_closed_note(self, slug_name: str, title: str, text: str,
                          *, updated: str | None = None) -> str:
        stamp = updated or date.today().isoformat()
        norm = f"{CLOSED_FOLDER}/{slugify(slug_name)}.md"
        target = self.root / norm
        target.parent.mkdir(parents=True, exist_ok=True)
        body = f"---\ntype: закрытое\nupdated: {stamp}\n---\n\n# {title.strip()}\n\n## Содержание\n{text.strip()}\n"
        target.write_text(body, encoding="utf-8")
        self._after_write(norm, body, stamp)
        return norm

    def _infer_type(self, folder: str) -> str:
        for nt in self.graph_config().types.values():
            if nt.folder == folder:
                return nt.name
        return "заметка"

    def _merge_section(self, norm: str, existing: str, section: str,
                       addition: str, stamp: str) -> str:
        if re.match(r"^---\n.*?\n---\n", existing, flags=re.S):
            existing = re.sub(
                r"(?m)^updated:\s*.*$",
                f"updated: {stamp}",
                existing,
                count=1,
            )
        else:
            ntype = self._infer_type(norm.split("/")[0])
            existing = f"---\ntype: {ntype}\nupdated: {stamp}\n---\n\n" + existing.lstrip()

        pattern = re.compile(rf"(?m)^##\s+{re.escape(section)}\s*$")
        m = pattern.search(existing)
        if not m:
            return existing.rstrip() + f"\n\n## {section}\n{addition}\n"

        next_sec = re.search(r"(?m)^##\s+", existing[m.end():])
        end_pos = m.end() + next_sec.start() if next_sec else len(existing)
        sec_content = existing[m.end():end_pos].strip()

        if addition in sec_content:
            return existing

        combined = (sec_content + "\n\n" + addition).strip() if sec_content else addition
        # Архивация длинной хроники без потери строк
        comb_lines = [ln for ln in combined.splitlines() if ln.strip()]
        if section.lower() == "хроника" and len(comb_lines) > MAX_CHRONICLE_LINES:
            archive_slug = norm[:-3].replace("/", "--") + "-история"
            arch_path = self.root / ARCHIVE_FOLDER / f"{archive_slug}.md"
            arch_path.parent.mkdir(parents=True, exist_ok=True)
            overflow = "\n".join(comb_lines[:-20])
            prev_arch = arch_path.read_text(encoding="utf-8") if arch_path.exists() else f"# Архив: {norm[:-3]}\n\n"
            arch_path.write_text(prev_arch.rstrip() + "\n\n" + overflow + "\n", encoding="utf-8")
            kept = "\n".join(comb_lines[-20:])
            combined = f"_Ранние записи сохранены в [[{ARCHIVE_FOLDER}/{archive_slug}]]._\n\n{kept}"

        return existing[:m.end()] + "\n" + combined + "\n\n" + existing[end_pos:].lstrip()

    def _after_write(self, rel_path: str, body: str, updated: str) -> None:
        if self.store is not None:
            vis = "owner" if self.is_closed(rel_path) else "team"
            self.store.index_wiki_page(rel_path, body, updated, visibility=vis)

    def rebuild_index(self) -> str:
        pages = self.all_pages(include_closed=False)
        by_folder: dict[str, list[tuple[str, str]]] = {}
        for rel, body in pages:
            folder = rel.split("/")[0]
            if folder == ARCHIVE_FOLDER:
                continue
            m = re.search(r"^#\s+(.+)$", body, flags=re.M)
            title = m.group(1).strip() if m else rel[:-3]
            by_folder.setdefault(folder, []).append((rel[:-3], title))

        lines = ["# Каталог базы знаний", ""]
        if not by_folder:
            lines.append("_Пока нет заполненных страниц — Сириус пополнит базу из рабочих чатов и созвонов._")
        for folder in sorted(by_folder):
            lines.append(f"## {folder.capitalize()}")
            for slug, title in by_folder[folder]:
                lines.append(f"- [[{slug}]] — {title}")
            lines.append("")
        content = "\n".join(lines).rstrip() + "\n"
        if self.root.exists():
            (self.root / "index.md").write_text(content, encoding="utf-8")
        return content

    def reindex_all(self) -> tuple[int, int]:
        """Полная переиндексация страниц и графа вики в SQLite."""
        pages = self.all_pages(include_closed=True)
        nodes: list[dict] = []
        edges: list[tuple[str, str, str]] = []
        for rel, body in pages:
            slug = rel[:-3]
            vis = "owner" if self.is_closed(rel) else "team"
            m_up = re.search(r"(?m)^updated:\s*(\S+)", body)
            updated = m_up.group(1) if m_up else ""
            m_type = re.search(r"(?m)^type:\s*(.+)$", body)
            ntype = m_type.group(1).strip() if m_type else self._infer_type(rel.split("/")[0])
            m_title = re.search(r"(?m)^#\s+(.+)$", body)
            title = m_title.group(1).strip() if m_title else slug
            summary = re.sub(r"^---\n.*?\n---\n*", "", body, flags=re.S).strip()[:300]

            if self.store is not None:
                self.store.index_wiki_page(rel, body, updated, visibility=vis)
            nodes.append({
                "slug": slug,
                "node_type": ntype,
                "title": title,
                "rel_path": rel,
                "updated": updated,
                "summary": summary,
                "scope": vis,
            })
            for link in re.findall(r"\[\[([^\]|#]+)", body):
                dst = link.strip().strip("/")
                if dst.endswith(".md"):
                    dst = dst[:-3]
                if "/" in dst and dst != slug:
                    edges.append((slug, dst, "упоминает"))

        if self.store is not None:
            self.store.replace_wiki_graph(nodes, edges)
        self.rebuild_index()
        return len(nodes), len(edges)

    def lint(self) -> dict:
        pages = self.all_pages(include_closed=False)
        known = {rel[:-3].lower() for rel, _ in pages}
        broken: list[str] = []
        inbound: set[str] = set()
        for rel, body in pages:
            slug = rel[:-3].lower()
            for link in re.findall(r"\[\[([^\]|#]+)", body):
                dst = link.strip().strip("/").lower()
                if dst.endswith(".md"):
                    dst = dst[:-3]
                if "/" in dst:
                    inbound.add(dst)
                    if dst not in known:
                        broken.append(f"{rel[:-3]} → [[{dst}]]")
        orphans = [rel[:-3] for rel, _ in pages if rel[:-3].lower() not in inbound and not rel.startswith("сессии/")]
        return {
            "pages": len(pages),
            "broken_links": broken[:20],
            "orphans": orphans[:20],
            "graph_errors": self.graph_config().errors,
        }

    def commit(self, message: str = "update wiki") -> bool:
        if not (self.root / ".git").exists():
            return False
        try:
            subprocess.run(["git", "add", "-A"], cwd=str(self.root), check=False, timeout=15)
            diff = subprocess.run(["git", "status", "--porcelain"], cwd=str(self.root), capture_output=True, text=True, timeout=10)
            if not diff.stdout.strip():
                return False
            subprocess.run(
                ["git", "-c", "user.name=Sirius", "-c", "user.email=sirius@local", "commit", "-qm", message],
                cwd=str(self.root),
                check=False,
                timeout=15,
            )
            return True
        except OSError:
            return False
