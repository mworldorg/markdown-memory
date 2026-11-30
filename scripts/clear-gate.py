#!/usr/bin/env python3
"""clear-gate — read-only проверка «всё ли записано» перед /clear.

Вердикт даёт exit code, а не текст: 0 — можно чистить, 1 — нельзя.
Только чтение: git status/rev-list/log, mtime файлов, validate.health без --repair.
Ничего не коммитит, не пушит, git fetch не выполняет.

Режимы:
  mid (дефолт) — между этапами GSD. Жёстко: устаревший handoff, расхождение vault.
  end          — конец сессии. Дополнительно: незакоммиченное, непушенное, лог сессии.
"""

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone

BLOCKER, UNKNOWN, WARN, OK, NA = "blocker", "unknown", "warn", "ok", "na"

# Отставание handoff меньше этого порога — шум: /gsd-pause-work пишет handoff, а
# коммит идёт следом через секунды. Блокер на таком отставании приучает
# пролистывать вердикт, и гейт перестаёт работать там, где нужен.
# Тот же допуск на дребезг переиспользует check_vault_artifacts: /mm save пишет
# vault-файлы, коммит проекта ложится следом. Второй константы не заводим.
HANDOFF_STALE_TOLERANCE_MIN = 5


class Finding:
    def __init__(self, level, title, details=None, fix=None):
        self.level = level
        self.title = title
        self.details = details or []
        self.fix = fix


def run(args, cwd=None):
    """Запустить команду, вернуть (rc, stdout). Никогда не бросает."""
    try:
        p = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        return p.returncode, p.stdout.strip()
    except (OSError, ValueError):
        return 1, ""


def deep_merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config(repo_root):
    cfg = {}
    for name in ("mm-config.json", "mm-config.local.json"):
        path = os.path.join(repo_root, "config", name)
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    deep_merge(cfg, json.load(f))
            except (OSError, ValueError):
                pass
    return cfg


def passport_field(passport, key):
    """Значение поля из frontmatter passport.md, иначе None."""
    if not os.path.isfile(passport):
        return None
    try:
        with open(passport, encoding="utf-8") as f:
            head = f.read(4000)
    except OSError:
        return None
    m = re.search(r"^%s:\s*(.+?)\s*$" % re.escape(key), head, re.M)
    return m.group(1).strip() if m else None


def project_name(proj):
    return passport_field(os.path.join(proj, "passport.md"), "project") or os.path.basename(proj)


def resolve_vault(proj, projects_root):
    """Найти vault проекта. Возвращает (path, how, note).

    path=None означает, что vault не определён — по how видно, это положительно
    установленное отсутствие ('none') или невозможность определить (остальное).
    """
    if not projects_root or not os.path.isdir(projects_root):
        return None, "no_root", projects_root or "путь obsidian_projects не задан в конфиге"

    # 1. passport.md в корне проекта называет имя папки vault
    name = passport_field(os.path.join(proj, "passport.md"), "project")
    if name:
        p = os.path.join(projects_root, name)
        if os.path.isdir(p):
            return p, "passport", name
        return None, "passport_no_dir", f"passport.md называет проект «{name}», папки {p} нет"

    # 2. артефакты внутри Projects/<vault>/ объявляют project_path — ищем свой.
    #    passport.md его не содержит (поле пишут handoff и файлы сессий), поэтому
    #    смотрим и там тоже, иначе связь проект↔vault не находится вовсе.
    target = os.path.normcase(os.path.abspath(proj))
    matches = []
    try:
        entries = sorted(os.listdir(projects_root))
    except OSError:
        entries = []
    for entry in entries:
        vdir = os.path.join(projects_root, entry)
        if not os.path.isdir(vdir):
            continue
        candidates = [os.path.join(vdir, "passport.md"), os.path.join(vdir, "handoff.md")]
        sessions = sorted(glob.glob(os.path.join(vdir, "sessions", "*.md")),
                          key=lambda p: os.path.getmtime(p), reverse=True)[:10]
        for src in candidates + sessions:
            declared = passport_field(src, "project_path")
            if declared and os.path.normcase(os.path.abspath(declared.strip('"'))) == target:
                matches.append(entry)
                break
    if len(matches) == 1:
        return os.path.join(projects_root, matches[0]), "project_path", matches[0]
    if len(matches) > 1:
        return None, "ambiguous", "этот project_path объявляют: " + ", ".join(matches)

    # 3. папка по имени проекта
    base = os.path.basename(proj)
    p = os.path.join(projects_root, base)
    if os.path.isdir(p):
        return p, "basename", base
    return None, "unlinked", base


def mtime_of(path):
    try:
        return datetime.fromtimestamp(os.path.getmtime(path)).astimezone()
    except OSError:
        return None


def newest(paths):
    """(datetime, path) самого свежего существующего файла, иначе (None, None)."""
    best, best_path = None, None
    for p in paths:
        t = mtime_of(p)
        if t and (best is None or t > best):
            best, best_path = t, p
    return best, best_path


def git_iso(out):
    try:
        return datetime.fromisoformat(out.strip())
    except ValueError:
        return None


def fmt(dt):
    return dt.strftime("%d.%m %H:%M") if dt else "—"


def delta(a, b):
    """Человекочитаемая разница a-b."""
    secs = int((a - b).total_seconds())
    h, m = divmod(max(secs, 0) // 60, 60)
    return f"{h}ч{m:02d}м" if h else f"{m}м"


# ─────────────────────────── проверки ───────────────────────────

def check_tree(proj):
    rc, out = run(["git", "-C", proj, "status", "--porcelain", "--untracked-files=all"])
    if rc != 0:
        return Finding(WARN, "Дерево проекта: git недоступен")
    lines = [l for l in out.splitlines() if l.strip()]
    if not lines:
        return Finding(OK, "Дерево проекта чисто")
    untracked = sum(1 for l in lines if l.startswith("??"))
    f = Finding(WARN, f"Незакоммичено: {len(lines)} файл(ов), из них untracked {untracked}",
                details=lines, fix="git add -A && git commit")
    return f


def check_push(proj):
    rc_rem, remotes = run(["git", "-C", proj, "remote"])
    if rc_rem != 0 or not remotes:
        return Finding(WARN, "Remote не настроен — пуш неприменим")
    rc_up, upstream = run(["git", "-C", proj, "rev-parse", "--abbrev-ref",
                           "--symbolic-full-name", "@{u}"])
    if rc_up != 0 or not upstream:
        return Finding(BLOCKER, "У ветки нет upstream — запушенность не установить",
                       fix="git push -u origin <branch>")
    rc, out = run(["git", "-C", proj, "rev-list", "--left-right", "--count", "HEAD...@{u}"])
    if rc != 0:
        return Finding(WARN, "Не удалось сравнить с origin")
    try:
        ahead, behind = (int(x) for x in out.split())
    except ValueError:
        return Finding(WARN, "Не удалось разобрать вывод rev-list")
    if ahead:
        return Finding(WARN, f"Не запушено: HEAD впереди {upstream} на {ahead} коммит(ов)",
                       details=[f"отстаёт на {behind}"] if behind else [],
                       fix="git push origin " + upstream.split("/")[-1])
    if behind:
        return Finding(WARN, f"Отстаёт от {upstream} на {behind} коммит(ов)", fix="git pull")
    return Finding(OK, f"Запушено: HEAD == {upstream}")


UNRESOLVED = {
    "no_root": "каталог Projects не найден",
    "ambiguous": "этот путь объявляют несколько vault — какой из них наш, неизвестно",
    "unlinked": "в корне проекта нет passport.md, и ни один vault не объявляет этот путь — "
                "связь проект↔vault не установлена",
}


def check_vault(proj, projects_root):
    """Три исхода: проверено и чисто · проверено и есть проблема · НЕ ПРОВЕРЕНО.

    «Не проверено» — это не «не найдено»: гейт не смог посмотреть и потому не
    вправе утверждать, что всё записано.
    """
    vault, how, note = resolve_vault(proj, projects_root)

    if vault is None:
        if how == "passport_no_dir":
            # Отсутствие установлено положительно: паспорт называет проект,
            # значит имя vault известно — и такой папки нет.
            return Finding(WARN, "Vault не заведён — проекту некуда писать память",
                           details=[note], fix="/mm vault")
        return Finding(UNKNOWN,
                       f"Vault НЕ ПРОВЕРЕН — {UNRESOLVED.get(how, how)}. Состояние vault неизвестно",
                       details=[note], fix="/mm new (паспорт в корне проекта) либо /mm vault")

    vname = os.path.basename(vault)
    if not os.path.exists(os.path.join(vault, ".git")):
        # Блокер, а не предупреждение: без git у vault нет ни синхронизации с
        # Knowledge, ни истории, ни восстановления — потерять можно всё и молча.
        # Мягкая планка была вынужденной, пока часть vault'ов жила вне git.
        return Finding(BLOCKER, f"Vault {vname} не git-репозиторий — ни синхронизации, "
                                "ни истории, ни восстановления",
                       details=[vault], fix="/mm vault")

    rc_st, dirty = run(["git", "-C", vault, "status", "--porcelain", "--untracked-files=all"])
    if rc_st != 0:
        return Finding(UNKNOWN, f"Vault НЕ ПРОВЕРЕН — git status в {vname} не отработал. "
                                "Состояние vault неизвестно", details=[vault])
    lines = [l for l in dirty.splitlines() if l.strip()]

    rc_up, upstream = run(["git", "-C", vault, "rev-parse", "--abbrev-ref",
                           "--symbolic-full-name", "@{u}"])
    if rc_up != 0 or not upstream:
        return Finding(UNKNOWN, f"Vault НЕ ПРОВЕРЕН на запушенность — у ветки {vname} нет upstream. "
                                "Доехало ли записанное до Knowledge, неизвестно",
                       details=[f"незакоммичено файлов: {len(lines)}"] if lines else [],
                       fix="/mm vault")

    rc, out = run(["git", "-C", vault, "rev-list", "--left-right", "--count", "HEAD...@{u}"])
    try:
        ahead, behind = (int(x) for x in out.split())
    except ValueError:
        return Finding(UNKNOWN, f"Vault НЕ ПРОВЕРЕН — не удалось сравнить {vname} с {upstream}. "
                                "Состояние vault неизвестно", details=[vault])

    problems = []
    if lines:
        problems.append(f"незакоммичено {len(lines)} файл(ов)")
    if ahead:
        problems.append(f"не запушено {ahead} коммит(ов)")
    if problems:
        return Finding(BLOCKER, f"Vault {vname} расходится: " + ", ".join(problems),
                       details=lines[:10], fix="/mm save (закоммитит и запушит vault)")
    if behind:
        return Finding(WARN, f"Vault {vname} отстаёт от origin на {behind}", fix="git -C <vault> pull")
    return Finding(OK, f"Vault {vname}: чисто, синхронно (найден по {how})")


# dashboard.md — легаси (решение владельца 2026-11-26, ModelSearch BACKLOG 999.18): его не пишет ни один
# скилл, текущее состояние живёт в 00-home/текущие приоритеты.md и handoff.md. Гейт его не сверяет.
VAULT_ARTIFACTS = ("handoff.md",)


def check_vault_artifacts(proj, vault):
    """Свежесть vault-файлов для Project Knowledge относительно работы в проекте.

    Отдельная проверка, а не ветка check_vault: тот отвечает на «доехало ли
    записанное» (git), этот — на «записано ли вообще». Vault бывает чист,
    запушен и при этом описывает позавчерашнее состояние: handoff.md пишет
    `/mm save`, а `/gsd-pause-work` пишет HANDOFF-файл в `.planning/`
    репозитория ПРОЕКТА и до vault не дотягивается.
    Так 2026-08-08 на RasilshikParser check_handoff и check_vault дали зелёный
    одновременно, а vault-файлы отставали на 65 часов — и новый чат claude.ai
    прочитал состояние трёхдневной давности.

    HANDOFF_STALE_TOLERANCE_MIN здесь — допуск на дребезг записи и коммита
    (`/mm save` пишет файлы, коммит ложится следом), а не самостоятельная
    планка свежести: планка — сам факт «старше последнего коммита».

    Возвращает WARN; в end-режиме main() поднимает его до блокера — тем же
    приёмом, что у дерева и ahead. Между этапами GSD контекст восстанавливается
    из `.planning/`, и claude.ai vault не перечитывает: устаревший vault
    становится потерей на выходе из сессии, а не между фазами.
    """
    if not vault or not os.path.exists(os.path.join(vault, ".git")):
        # Про это уже говорит check_vault — своим языком и со своим fix.
        # Второй голос о том же и был бы той самой параллельной веткой блокеров.
        return Finding(NA, "Vault-файлы Project Knowledge: vault не проверяется "
                           "(состояние vault — в проверке выше)")

    rc, out = run(["git", "-C", proj, "log", "-1", "--format=%cI"])
    t_work = git_iso(out) if rc == 0 else None
    if not t_work:
        return Finding(NA, "Vault-файлы Project Knowledge: коммитов в проекте нет")

    present, missing = [], []
    for fname in VAULT_ARTIFACTS:
        t = mtime_of(os.path.join(vault, fname))
        if t:
            present.append((fname, t))
        else:
            missing.append(fname)

    if not present:
        # Отсутствие файла — не устаревание: сверять не с чем. Это другой дефект,
        # с другим владельцем (check_vault, лог сессии) и другой починкой, а
        # блокер здесь краснел бы на vault'ах, заведённых до появления dashboard.md.
        return Finding(NA, "Vault-файлы Project Knowledge: ни "
                           + ", ни ".join(VAULT_ARTIFACTS) + " в vault нет — сверять нечего")

    tolerance = HANDOFF_STALE_TOLERANCE_MIN * 60
    lags = [(name, t, (t_work - t).total_seconds()) for name, t in present]
    stale = [(name, t) for name, t, lag in lags if lag > tolerance]

    rows = [f"{name}: {fmt(t)} — "
            + (f"отстаёт на {delta(t_work, t)}" if lag > tolerance else "не старше коммита")
            for name, t, lag in lags]
    if missing:
        rows.append("нет в vault: " + ", ".join(missing))

    if stale:
        return Finding(
            WARN,
            f"Vault-файлы Project Knowledge устарели ({', '.join(n for n, _ in stale)}) — "
            f"последний коммит проекта {fmt(t_work)}",
            details=rows + [f"допуск на дребезг записи и коммита: "
                            f"{HANDOFF_STALE_TOLERANCE_MIN}м"],
            fix=vault_artifacts_fix({n for n, _ in stale}),
        )
    return Finding(OK, "Vault-файлы Project Knowledge не старше коммита: "
                       + "; ".join(f"{name} {fmt(t)}" for name, t in present)
                       + f" · коммит {fmt(t_work)}")


def vault_artifacts_fix(stale):
    """Подсказка по каждому устаревшему файлу. Общая «/mm save пишет оба» врала:
    handoff.md `/mm save` перезаписывает (шаг 5.6 через /mm-handoff), а
    dashboard.md не пишет ни один скилл — его один раз создаёт mm-init-project, и
    оператор, следующий старой подсказке, гонял /mm save по кругу с тем же
    блокером (2026-08-17, ModelSearch BACKLOG 999.18). С 2026-11-26 dashboard.md —
    легаси и в VAULT_ARTIFACTS не входит."""
    out = []
    if "handoff.md" in stale:
        out.append("handoff.md — /mm save (перезаписывает его через /mm-handoff)")
    out.append("/gsd-pause-work здесь не годится: он пишет HANDOFF-файл в .planning/ "
               "репозитория проекта и vault не трогает")
    return ". ".join(out)


# Файлы, которые пишет /gsd-pause-work. С GSD 1.24 имя зависит от сессии
# (pause-work.md, шаг identify): HANDOFF.<session_id>.json, с --role —
# HANDOFF.latest.<role_id>.json и .continue-here.latest.<role_id>.md, без id
# сессии — прежние HANDOFF.json и .continue-here.md. Один список и для поиска
# handoff, и для исключения из «рабочих» коммитов: два отдельных списка с
# фиксированными именами разошлись с GSD порознь (mm BACKLOG #2).
HANDOFF_PATTERNS = (
    ".planning/HANDOFF*.json",
    ".planning/.continue-here*.md",
    ".planning/continue-here.md",
    ".planning/phases/*/.continue-here*.md",
)
HANDOFF_EXCLUDES = [":(exclude)" + p for p in HANDOFF_PATTERNS]


def check_handoff(proj):
    """Свежесть GSD-handoff — файлов состояния работы В РЕПОЗИТОРИИ ПРОЕКТА.

    Не путать с vault-файлами для Project Knowledge (check_vault_artifacts):
    здесь `.planning/*`, которые пишет `/gsd-pause-work`, там `handoff.md`
    в vault (пишет `/mm save`). Одно другое не заменяет.
    """
    planning = os.path.join(proj, ".planning")
    if not os.path.isdir(planning):
        return Finding(NA, "GSD-handoff: проект не под GSD")
    rc, out = run(["git", "-C", proj, "log", "-1", "--format=%cI", "--", "."] + HANDOFF_EXCLUDES)
    t_work = git_iso(out) if rc == 0 else None
    if not t_work:
        return Finding(NA, "GSD-handoff: рабочих коммитов нет")
    candidates = [p for pat in HANDOFF_PATTERNS for p in glob.glob(os.path.join(proj, pat))]
    t_ho, path = newest(candidates)
    if not t_ho:
        return Finding(BLOCKER, "GSD-handoff не создавался — состояние работы нигде не записано",
                       fix="/gsd-pause-work")
    if t_ho < t_work:
        lag_min = int((t_work - t_ho).total_seconds()) // 60
        if lag_min < HANDOFF_STALE_TOLERANCE_MIN:
            return Finding(OK, f"GSD-handoff отстаёт на {delta(t_work, t_ho)} — в пределах порога "
                               f"{HANDOFF_STALE_TOLERANCE_MIN}м, не блокер")
        return Finding(BLOCKER,
                       f"GSD-handoff устарел: {fmt(t_ho)}, работа до {fmt(t_work)} "
                       f"(+{delta(t_work, t_ho)})",
                       details=[os.path.relpath(path, proj).replace("\\", "/")],
                       fix="/gsd-pause-work")
    return Finding(OK, f"GSD-handoff свежий: {fmt(t_ho)} ≥ работа {fmt(t_work)}")


def check_session_log(proj, vault):
    rc, out = run(["git", "-C", proj, "log", "-1", "--format=%cI"])
    t_commit = git_iso(out) if rc == 0 else None
    if not t_commit:
        return Finding(NA, "Лог сессии: коммитов нет")
    if not vault:
        return Finding(UNKNOWN, "Лог сессии НЕ ПРОВЕРЕН — vault не определён, искать логи негде",
                       fix="/mm new (паспорт в корне проекта) либо /mm vault")
    files = glob.glob(os.path.join(vault, "sessions", "*.md"))
    t_log, path = newest(files)
    if not t_log:
        return Finding(BLOCKER, "Лог сессии не найден", fix="/mm save")
    if t_log < t_commit:
        return Finding(BLOCKER,
                       f"Лог сессии не записан: последний {fmt(t_log)}, "
                       f"работа до {fmt(t_commit)} (+{delta(t_commit, t_log)})",
                       details=[os.path.basename(path)], fix="/mm save")
    return Finding(OK, f"Лог сессии свежий: {fmt(t_log)}")


def gsd_query(proj, *query_args):
    """(ok, data) от `gsd-tools query ...`. Никогда не бросает.

    ok=False означает «спросить не удалось» (нет gsd-tools / вывод не разобран),
    а НЕ «ответ отрицательный» — вызывающий обязан различать эти случаи.
    """
    tools = os.path.join(os.path.expanduser("~"), ".claude", "gsd-core", "bin", "gsd-tools.cjs")
    if os.path.isfile(tools):
        cmd = ["node", tools, "query", *query_args]
    elif shutil.which("gsd-tools"):
        cmd = ["gsd-tools", "query", *query_args]
    else:
        return False, None
    _rc, out = run(cmd, cwd=proj)
    try:
        return True, json.loads(out[out.index("{"):])
    except (ValueError, json.JSONDecodeError):
        return False, None


def current_milestone(proj):
    """Значение `milestone:` из frontmatter STATE.md, иначе None.

    Читаем файл целиком и режем frontmatter по разделителям: f.tell() внутри
    `for line in f` бросает OSError («telling position disabled by next()»),
    и попытка ограничить поиск через него молча возвращала None.
    """
    try:
        with open(os.path.join(proj, ".planning", "STATE.md"), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"^milestone:\s*(.+?)\s*$", line)
        if m:
            return m.group(1).strip().strip('"\'')
    return None


def roadmap_complete_phases(proj, milestone):
    """[(номер, заголовок)] фаз, помеченных Complete в таблице Progress ROADMAP.

    Только текущий milestone: отгруженные архивные вехи трогать поздно, а гейт,
    краснеющий на том, что никто не пойдёт чинить, начинают пролистывать — и он
    перестаёт работать там, где нужен.
    """
    rows = []
    try:
        with open(os.path.join(proj, ".planning", "ROADMAP.md"), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return rows
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cols = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cols) < 4:
            continue
        num = re.match(r"^(\d+(?:\.\d+)*)\.", cols[0])   # 12.5. — дробная фаза, не 12
        if not num:                       # заголовок таблицы или разделитель
            continue
        if milestone and cols[1] != milestone:
            continue
        if cols[3].strip().lower() != "complete":
            continue                      # Deferred / In Progress / partial — не наш случай
        rows.append((num.group(1), cols[0]))
    return rows


def phase_dir_for(proj, number, milestone=None):
    """Каталог фазы по номеру (`6` → `.planning/phases/06-...`), иначе None.

    Закрытая веха, по которой ещё не открыта следующая, архивирует фазы в
    `.planning/milestones/<веха>-phases/` (gsd complete-milestone), а STATE.md
    продолжает называть её текущей. Тогда каталог ищется и в архиве — проверка
    отчётов идёт по архивной копии, а не пропускается.
    """
    head, _, frac = str(number).partition(".")
    token = f"{int(head):02d}" + (f".{frac}" if frac else "")   # 6 → 06-*, 12.5 → 12.5-*
    roots = [os.path.join(proj, ".planning", "phases")]
    if milestone:
        roots.append(os.path.join(proj, ".planning", "milestones", f"{milestone}-phases"))
    for root in roots:
        hits = sorted(glob.glob(os.path.join(root, f"{token}-*")))
        if hits:
            return hits[0]
    return None


def archived_verification_status(pdir):
    """`status:` из frontmatter *-VERIFICATION.md архивной фазы; нет отчёта — `missing`."""
    reports = sorted(glob.glob(os.path.join(pdir, "*VERIFICATION.md")))
    if not reports:
        return "missing"
    try:
        text = open(reports[0], encoding="utf-8").read()
    except OSError:
        return "unreadable"
    m = re.search(r"^---\s*\n(.*?)\n---", text, re.S)
    if not m:
        return "no-frontmatter"
    s = re.search(r"^status:\s*([A-Za-z_-]+)", m.group(1), re.M)
    return s.group(1) if s else "no-status"


def check_phase_verification(proj):
    """ROADMAP говорит Complete — подтверждает ли это верификация?

    Ловит расхождение, из-за которого фаза 8 Filtrator простояла Complete с
    2026-07-31 без единого VERIFICATION.md: пометку поставил коммит закрытия
    ПЛАНА, а шаг verify_phase_goal (он в execute-phase идёт ПЕРЕД update_roadmap
    и гарантирует отчёт) просто не отрабатывал — планы гонялись поштучно.
    Сигнал у GSD уже был (`verification.status`), но оставался advisory:
    его никто не читал. Здесь он становится вердиктом.
    """
    if not os.path.isdir(os.path.join(proj, ".planning")):
        return Finding(NA, "Верификация фаз: проект не под GSD")

    milestone = current_milestone(proj)
    if not milestone:
        return Finding(WARN, "Верификация фаз: не удалось определить текущий milestone",
                       details=["STATE.md без поля `milestone:` — проверка пропущена"])

    phases = roadmap_complete_phases(proj, milestone)
    if not phases:
        return Finding(OK, f"Верификация фаз: в {milestone} нет фаз со статусом Complete")

    bad, unchecked, ok_n = [], [], 0
    for number, title in phases:
        pdir = phase_dir_for(proj, number, milestone)
        if not pdir:
            unchecked.append(f"фаза {number}: каталог не найден")
            continue
        if os.sep + "milestones" + os.sep in pdir:
            # Архив закрытой вехи: gsd-tools даёт `stale`, потому что архивация
            # (complete-milestone) трогает файлы фазы уже после verify. Перепроверка
            # архива невозможна по смыслу — вердикт берётся из самого отчёта,
            # который обязан существовать и нести `status: passed`.
            status = archived_verification_status(pdir)
        else:
            ok, data = gsd_query(proj, "verification.status", os.path.relpath(pdir, proj))
            if not ok:
                unchecked.append(f"фаза {number}: gsd-tools не ответил")
                continue
            status = (data or {}).get("status", "?")
        if status == "passed":
            ok_n += 1
        else:
            short = title if len(title) <= 46 else title[:43] + "…"
            bad.append(f"фаза {number} «{short}» — ROADMAP: Complete, "
                       f"верификация: {status}")

    if bad:
        return Finding(
            BLOCKER,
            f"Верификация фаз: {len(bad)} фаза(-ы) помечены Complete без passing-отчёта",
            details=bad + [f"(проверено в {milestone}; passing: {ok_n})"],
            fix="/gsd-execute-phase <N> доводит до шага verify_phase_goal и создаёт "
                "VERIFICATION.md; либо снять Complete в ROADMAP, если фаза не завершена",
        )
    if unchecked:
        return Finding(UNKNOWN, "Верификация фаз: проверить не удалось",
                       details=unchecked)
    return Finding(OK, f"Верификация фаз: {ok_n}/{len(phases)} Complete-фаз "
                       f"{milestone} с passing-отчётом")


def check_health(proj):
    if not os.path.isdir(os.path.join(proj, ".planning")):
        return Finding(NA, "Health: проект не под GSD")
    tools = os.path.join(os.path.expanduser("~"), ".claude", "gsd-core", "bin", "gsd-tools.cjs")
    if os.path.isfile(tools):
        cmd = ["node", tools, "query", "validate.health"]
    elif shutil.which("gsd-tools"):
        cmd = ["gsd-tools", "query", "validate.health"]
    else:
        return Finding(WARN, "Health: gsd-tools не найден")
    rc, out = run(cmd, cwd=proj)
    try:
        data = json.loads(out[out.index("{"):])
    except (ValueError, json.JSONDecodeError):
        return Finding(WARN, "Health: вывод validate.health не разобран")
    status = data.get("status", "?")
    if status == "healthy":
        return Finding(OK, "Health: .planning healthy")
    ne, nw = len(data.get("errors", [])), len(data.get("warnings", []))
    return Finding(WARN, f"Health: .planning {status} ({ne} errors, {nw} warnings)",
                   fix="/gsd-health · глубокий аудит: /gsd-progress --forensic")


# ─────────────────────────── вывод ───────────────────────────

def render(name, mode, findings):
    mode_label = ("MID (между этапами GSD)" if mode == "mid"
                  else "END (конец сессии)")
    out = [f"🚦 /mm gate · {name} · режим {mode_label}", ""]

    blockers = [f for f in findings if f.level == BLOCKER]
    unknowns = [f for f in findings if f.level == UNKNOWN]
    warns = [f for f in findings if f.level == WARN]
    passed = [f for f in findings if f.level in (OK, NA)]

    if blockers:
        out.append(f"⛔ БЛОКЕРЫ ({len(blockers)}) — чистить нельзя")
        for i, f in enumerate(blockers, 1):
            out.append(f" {i}. {f.title}")
            out.extend(f"    {d}" for d in f.details)
            if f.fix:
                out.append(f"    → {f.fix}")
        out.append("")

    if unknowns:
        out.append(f"❓ НЕ ПРОВЕРЕНО ({len(unknowns)}) — считается за блокер")
        for f in unknowns:
            out.append(f" • {f.title}")
            out.extend(f"    {d}" for d in f.details)
            if f.fix:
                out.append(f"    → {f.fix}")
        out.append("")

    if warns:
        out.append(f"⚠️  ПРЕДУПРЕЖДЕНИЯ ({len(warns)}) — на вердикт НЕ влияют")
        for f in warns:
            out.append(f" • {f.title}")
            out.extend(f"    {d}" for d in f.details)
            if f.fix:
                out.append(f"    → {f.fix}")
        out.append("")

    if passed:
        out.append("✅ ПРОЙДЕНО")
        for f in passed:
            out.append(f" • {f.title}")
        out.append("")

    verdict = "НЕ ГОТОВО · exit 1" if (blockers or unknowns) else "ГОТОВО К /clear · exit 0"
    out.append(f"── ВЕРДИКТ: {verdict} ──")
    out.append(f"порог свежести GSD-handoff: {HANDOFF_STALE_TOLERANCE_MIN} мин "
               "(меньше — не блокер); он же — допуск на дребезг у vault-файлов")
    out.append("fetch не выполнялся (read-only): behind-состояние может быть устаревшим")
    return "\n".join(out)


def main():
    # Windows-консоль по умолчанию cp1252 — эмодзи в выводе её роняют.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--mode", choices=["mid", "end"], default="mid")
    ap.add_argument("--project", default=os.getcwd())
    args = ap.parse_args()

    rc, root = run(["git", "-C", args.project, "rev-parse", "--show-toplevel"])
    proj = os.path.normpath(root) if rc == 0 and root else os.path.abspath(args.project)

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_config(repo_root)
    name = project_name(proj)
    projects_root = cfg.get("paths", {}).get("obsidian_projects")
    vault, _, _ = resolve_vault(proj, projects_root)

    handoff = check_handoff(proj)
    tree = check_tree(proj)
    push = check_push(proj)
    vault_files = check_vault_artifacts(proj, vault)

    # Поправка А/Б: в mid дерево и ahead — предупреждения; дерево становится
    # блокером только вместе с красным handoff (незаписанное + грязное = потеря).
    if args.mode == "end":
        if tree.level == WARN and tree.fix:
            tree.level = BLOCKER
        if push.level == WARN and push.fix and "push origin" in (push.fix or ""):
            push.level = BLOCKER
        # Vault-файлы — той же планкой, что лог сессии: только в end. Между
        # этапами GSD контекст восстанавливается из .planning/, vault claude.ai
        # не перечитывает; потерей устаревший vault становится на выходе.
        if vault_files.level == WARN and vault_files.fix:
            vault_files.level = BLOCKER
    elif handoff.level == BLOCKER and tree.level == WARN and tree.fix:
        tree.level = BLOCKER
        tree.title += " — при устаревшем handoff это потеря"

    findings = [handoff, check_vault(proj, projects_root), vault_files, tree, push]
    if args.mode == "end":
        findings.append(check_session_log(proj, vault))
    findings.append(check_phase_verification(proj))
    findings.append(check_health(proj))

    print(render(name, args.mode, findings))
    return 1 if any(f.level in (BLOCKER, UNKNOWN) for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
