"""她的知识库：**会自己长大的经验**。

## 三层知识

| 层 | 来源 | 存哪 | 谁写 |
|---|---|---|---|
| **攻略** | 人写的（`plugin/skills_docs/*.md`） | 仓库（只读） | 我 / 用户 |
| **教训** | 她从失败和成功里提炼的 | `data/knowledge/lessons.json` | **她自己** |
| **笔记** | 世界里的坐标与发现 | `data/knowledge/notes.md` | **她自己** |

## 为什么要做这个

前面几轮暴露的核心问题是：**她不会从错误里学到东西**。
同样的失败（"缺 oak_planks"、"需要工作台"、"被自己封在洞里"）会反复发生，
每一轮都当成全新情况处理——因为她的经验只存在"记忆流水账"里（`MemoryStore`
记的是"发生了什么"），**没有提炼成"下次该怎么做"**。

技能可以是 Markdown（人写知识）；这里再往前一步：
**知识由她自己在实践中长出来**，攻略只是种子。

## 学习回路

    任务失败 → 把"做了什么 + 报错 + 当时状态"交给模型 → 让它写一条**可复用的教训**
    → 存进 lessons.json（带标签）→ 下次遇到同类事情时按标签检索出来喂回去

关键约束（都是为了让这套东西真的有用）：
- **教训必须可操作**：不是"我失败了"，而是"挖石头前先确认手上有镐"。
- **去重**：同一件事不重复记（相似度高的直接跳过）。
- **有上限**：只留最近且最常被用到的（不然会无限膨胀、反而污染提示词）。
- **可检索**：按标签（技能名/物品名）+ 关键词打分，只把最相关的几条喂进去。
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
from pathlib import Path

from astrbot.api import logger

# 教训最多留这么多条（超了就按"最近用过"淘汰）
MAX_LESSONS = 120
# 每条教训最多这么长（长了就不像"一句话经验"，而且会占满提示词）
MAX_LESSON_CHARS = 220
# 每次喂回提示词最多几条
RECALL_LIMIT = 5
# 检索时只更新"用过几次"的计数，攒够这么久（秒）才落一次盘；
# 新增、清空教训仍立即保存，插件卸载时 flush() 补存。
USAGE_SAVE_INTERVAL = 60.0
# 攻略提示最多列几篇
DOC_HINT_LIMIT = 3
# 攻略至少要和处境有这么多分的重合才提示：英文词（多为技能名、物品名）算 2 分，
# 中文二字片段算 1 分。只重合一个"需要""可以"这类常见片段时多半是巧合。
DOC_HINT_MIN_SCORE = 2

# 中文里没有空格，所以关键词要按"字/词"切；英文按单词切。
# 这是刻意不做向量检索的：不引依赖、不联网、结果可解释（能说清"为什么想起这条"）。
_WORD_RE = re.compile(r"[a-zA-Z_]{3,}|[\u4e00-\u9fff]{2,}")
# 相似的句式可以表达不同的生存规则；这些具体事实不能被模糊去重吞掉。
_FACT_RE = re.compile(
    r"[a-zA-Z][a-zA-Z0-9_:]*|\d+(?:\.\d+)?|"
    r"(?:下界合金|钻石|木|石|铁|金)(?:镐|斧|铲|锄|剑)|"
    r"(?:下界石英|下界金|钻石|青金石|绿宝石|红石|铁|金|铜|煤)矿(?:石)?|"
    r"远古残骸|黑曜石|圆石|石头|工作台|熔炉|火把|床|箱子|面包|"
    r"不能|不要|不应|必须|只能|不必|无需|禁止|至少|至多|不超过|不低于|超过|不足|高于|低于"
)


def _lesson_facts(text: str) -> tuple[str, ...]:
    """保留矿石、工具等级、物品、数量和约束等区分教训的事实。"""
    # 顺序也保留：「石镐可用，木镐不可用」与反过来的规则不能合并。
    return tuple(_FACT_RE.findall(str(text or "").lower()))


def _keywords(text: str) -> set[str]:
    """把一段话切成关键词（英文单词 + 中文二字以上片段）。"""
    out: set[str] = set()
    for m in _WORD_RE.findall(str(text or "").lower()):
        if m.isascii():
            out.add(m)
        else:
            # 中文按 2 字滑窗切，既能匹配"工作台"也能匹配"合成台"里的"成台"
            for i in range(len(m) - 1):
                out.add(m[i : i + 2])
    return out


def _hint_score(query_words: set[str], doc_words) -> int:
    """处境和一篇攻略的重合分：英文词 2 分，中文二字片段 1 分。"""
    return sum(2 if word.isascii() else 1 for word in query_words & doc_words)


def _similar(a: str, b: str) -> float:
    """两个句子的相似度。

    取「Jaccard」和「包含度」里的较大值：
    中文短句的共同关键词往往只占一小部分，纯 Jaccard 会把
    "挖石头前先确认手上有镐" 和 "挖石头前一定要先看看有没有镐"
    判成不相似（实测 0.21），于是同一个坑被记成两条。
    包含度（交集 / 较短那句）能抓住"一句话基本被另一句覆盖"的情形。
    """
    ka, kb = _keywords(a), _keywords(b)
    if not ka or not kb:
        return 0.0
    inter = len(ka & kb)
    jaccard = inter / len(ka | kb)
    containment = inter / min(len(ka), len(kb))
    return max(jaccard, containment)


class KnowledgeBase:
    """攻略（只读）+ 教训与笔记（可读写）。"""

    def __init__(self, data_dir: Path | None = None, docs_dir: Path | None = None):
        self._data_dir = Path(data_dir) if data_dir else None
        self._docs_dir = Path(docs_dir) if docs_dir else Path(__file__).resolve().parent / "skills_docs"
        self._lessons: list[dict] = []
        self._write_protected = False
        # 检索只改使用计数时先记在内存里，按 USAGE_SAVE_INTERVAL 攒批落盘。
        self._usage_dirty = False
        self._usage_saved_at = time.monotonic()
        # 攻略名 → (mtime_ns, size, 关键词)。攻略运行期间基本不变，
        # 原来每次决策都重读、重切全部攻略（本机实测约 65ms，同步阻塞事件循环）。
        self._doc_keyword_cache: dict[str, tuple[int, int, frozenset[str]]] = {}
        # 攻略目录清单按目录修改时间缓存（增删、改名文件都会改变它）；
        # 原来每次检索要扫 11 遍目录、逐个解析路径，本机实测约 5ms。
        self._docs_listing: tuple[int, tuple[str, ...]] | None = None
        self._load()

    # ------------------------------------------------------------ 持久化

    @property
    def _lessons_path(self) -> Path | None:
        return (self._data_dir / "knowledge" / "lessons.json") if self._data_dir else None

    @property
    def _notes_path(self) -> Path | None:
        return (self._data_dir / "knowledge" / "notes.md") if self._data_dir else None

    @staticmethod
    def _validated_lesson(value: dict) -> dict:
        """只让可召回、排序和 UTF-8 保存的记录进入内存。"""
        if not isinstance(value, dict) or not isinstance(value.get("text"), str) or not value["text"].strip():
            raise ValueError("教训必须包含非空文本")
        row = dict(value)
        row["tags"] = value.get("tags") if value.get("tags") is not None else []
        if not isinstance(row["tags"], list) or any(not isinstance(tag, str) for tag in row["tags"]):
            raise ValueError("教训标签必须为字符串列表")
        row["tags"] = list(row["tags"])
        used = value.get("used", 0)
        if isinstance(used, bool) or not isinstance(used, int) or used < 0:
            raise ValueError("教训使用次数必须为非负整数")
        row["used"] = used
        for key in ("at", "used_at"):
            number = value.get(key, 0)
            if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number):
                raise ValueError("教训时间必须为有限数字")
            row[key] = number
        json.dumps(row, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return row

    @staticmethod
    def _atomic_write(path: Path, raw: bytes) -> None:
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            stream = os.fdopen(fd, "wb")
            fd = None
            with stream:
                if stream.write(raw) != len(raw):
                    raise OSError("教训库临时文件写入不完整")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if fd is not None:
                os.close(fd)
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                # 替换成功后临时路径已不存在，无需再次清理。
                pass

    def _preserve_corrupt(self, path: Path, raw: bytes) -> bool:
        try:
            preserved = path.with_name(f"{path.name}.corrupt-{time.time_ns()}")
            self._atomic_write(preserved, raw)
            logger.warning("教训库坏档已保留：%s", preserved)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("无法保留教训库坏档，将禁止覆盖原档：%s", exc)
            return False

    def _load(self) -> None:
        path = self._lessons_path
        if not path:
            return
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return  # 尚未创建教训库，允许第一次保存。
        except Exception as exc:  # noqa: BLE001
            self._write_protected = True
            logger.warning("无法读取教训库，已启用写保护：%s", exc)
            return
        try:
            data = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(data, list):
                raise ValueError("教训库必须为列表")
        except (ValueError, UnicodeError, RecursionError) as exc:
            self._write_protected = True
            self._preserve_corrupt(path, raw)
            logger.warning("教训库无法恢复，已启用写保护：%s", exc)
            return
        invalid = 0
        for item in data:
            try:
                self._lessons.append(self._validated_lesson(item))
            except (TypeError, ValueError, OverflowError, RecursionError):
                invalid += 1
        if invalid:
            preserved = self._preserve_corrupt(path, raw)
            self._write_protected = not preserved or not self._lessons
            logger.warning("教训库隔离 %d 条无效记录，保留 %d 条", invalid, len(self._lessons))
        logger.info("她记得 %d 条自己总结的教训", len(self._lessons))

    def _save(self) -> bool:
        path = self._lessons_path
        if not path:
            return True  # 无数据目录的知识库继续支持仅内存使用。
        if self._write_protected:
            logger.warning("教训库处于写保护，未覆盖原档")
            return False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            rows = [self._validated_lesson(row) for row in self._lessons[-MAX_LESSONS:]]
            raw = json.dumps(rows, ensure_ascii=False, indent=1, allow_nan=False).encode("utf-8")
            self._atomic_write(path, raw)
            # 整份写入已包含内存里的使用计数。
            self._usage_dirty = False
            self._usage_saved_at = time.monotonic()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("保存教训库失败，原档保持不变：%s", exc)
            return False

    def _save_usage_if_due(self) -> None:
        """使用计数攒够 USAGE_SAVE_INTERVAL 才写一次盘。

        原来每次决策检索到教训，都会把整个 lessons.json 重新序列化、刷盘、替换一遍，
        跑在 AstrBot 共用的事件循环上；而这次改动的只是"用过几次"这类计数。
        """
        if not self._usage_dirty:
            return
        if time.monotonic() - self._usage_saved_at < USAGE_SAVE_INTERVAL:
            return
        if not self._save():
            # 写保护或写入失败：等下一个窗口再试，不在每次检索时重复报错。
            self._usage_saved_at = time.monotonic()

    def flush(self) -> bool:
        """把攒着的使用计数落盘（插件卸载时调用）。没有待存内容时不写盘。"""
        if not self._usage_dirty:
            return True
        return self._save()

    # ------------------------------------------------------------ 攻略（人写的）

    def docs(self) -> list[str]:
        try:
            stamp = self._docs_dir.stat().st_mtime_ns
        except OSError:
            self._docs_listing = None
            return []
        cached = self._docs_listing
        if cached is not None and cached[0] == stamp:
            return list(cached[1])
        root = self._docs_dir.resolve()
        # 只登记目录内的普通 Markdown；指向目录外的符号链接也不能作为攻略。
        names = sorted(
            p.stem for p in self._docs_dir.glob("*.md")
            if p.is_file() and p.resolve().parent == root
        )
        self._docs_listing = (stamp, tuple(names))
        return names

    def read_doc(self, name: str) -> str | None:
        want = str(name or "").strip().lower().removesuffix(".md")
        if not want or any(c in want for c in ("/", "\\", ":")):
            return None
        registered = {n.lower(): n for n in self.docs()}
        if want not in registered:
            return None
        try:
            path = (self._docs_dir / f"{registered[want]}.md").resolve()
            if path.parent != self._docs_dir.resolve():
                return None
            return path.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.info("读攻略 %s 失败：%s", want, exc)
            return None

    def _doc_keywords(self, name: str) -> frozenset[str]:
        """攻略的关键词，按文件修改时间和大小缓存；文件变了才重新读取。"""
        path = self._docs_dir / f"{name}.md"
        try:
            st = path.stat()
        except OSError:
            self._doc_keyword_cache.pop(name, None)
            return frozenset()
        cached = self._doc_keyword_cache.get(name)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
        words = frozenset(_keywords(self.read_doc(name) or ""))
        self._doc_keyword_cache[name] = (st.st_mtime_ns, st.st_size, words)
        return words

    # ------------------------------------------------------------ 教训（她自己写的）

    def add_lesson(self, text: str, tags: list[str] | None = None, source: str = "") -> str:
        """记下一条教训。返回给模型看的结果（写没写成、为什么）。"""
        body = " ".join(str(text or "").split()).strip()
        if len(body) < 6:
            return "教训太短了，写清楚「什么情况下该怎么做」才有用"
        if len(body) > MAX_LESSON_CHARS:
            body = body[:MAX_LESSON_CHARS] + "…"
        try:
            entry = self._validated_lesson({
                "text": body,
                "tags": [str(t).strip() for t in (tags or []) if str(t).strip()][:6],
                "source": str(source or "")[:60],
                "at": time.time(),
                "used": 0,
                "used_at": 0.0,
            })
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            logger.warning("忽略无法保存的新教训：%s", exc)
            return "教训包含无法保存的数据，未记入"
        # 句式相近且具体事实一致才去重：铁矿/石镐和钻石矿/铁镐必须各自留下。
        facts = _lesson_facts(body)
        for old in self._lessons:
            old_text = old.get("text", "")
            if _lesson_facts(old_text) == facts and _similar(old_text, body) >= 0.35:
                old["used_at"] = time.time()
                if not self._save():
                    return "暂时未能保存教训，请检查数据目录或损坏存档"
                return f"这条和已有的很像，就不重复记了：{old['text'][:40]}…"
        self._lessons.append(entry)
        # 超上限就淘汰"最久没用过"的那些（而不是简单丢最早的）
        if len(self._lessons) > MAX_LESSONS:
            self._lessons.sort(key=lambda d: d.get("used_at") or d.get("at") or 0, reverse=True)
            dropped = self._lessons[MAX_LESSONS:]
            self._lessons = self._lessons[:MAX_LESSONS]
            logger.info("教训库满了，淘汰 %d 条最久没用的", len(dropped))
        if not self._save():
            return "暂时未能保存教训，请检查数据目录或损坏存档"
        logger.info("她学到一条教训：%s", body[:60])
        return f"记住了：{body}"

    def lessons(self, limit: int = 20) -> list[dict]:
        return list(self._lessons[-limit:])

    def clear_lessons(self) -> int:
        n = len(self._lessons)
        self._lessons = []
        self._save()
        return n

    # ------------------------------------------------------------ 笔记（坐标/发现）

    def add_note(self, text: str) -> str:
        body = " ".join(str(text or "").split()).strip()
        if not body:
            return "笔记是空的"
        path = self._notes_path
        if not path:
            return "没有可写的数据目录"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%m-%d %H:%M")
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"- [{stamp}] {body}\n")
            return f"记下了：{body}"
        except Exception as exc:  # noqa: BLE001
            logger.info("写笔记失败：%s", exc)
            return f"写不进去：{exc}"

    def notes(self, limit: int = 30) -> str:
        path = self._notes_path
        if not path or not path.exists():
            return ""
        try:
            lines = [ln.strip() for ln in path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
        except Exception:  # noqa: BLE001
            return ""
        return "\n".join(lines[-limit:])

    # ------------------------------------------------------------ 检索

    def recall(self, query: str, limit: int = RECALL_LIMIT) -> str:
        """按相关性取知识：攻略命中就附攻略名，教训按打分排序。

        返回一段可直接塞进提示词的文本（没命中就返回空串）。
        """
        q = _keywords(query)
        parts: list[str] = []

        # 1) 教训：按"标签命中 + 关键词重合"打分
        scored = []
        for les in self._lessons:
            text = les.get("text", "")
            score = len(q & _keywords(text)) * 2.0
            for tag in les.get("tags") or []:
                if tag.lower() in (query or "").lower() or _keywords(tag) & q:
                    score += 3.0
            if score > 0:
                scored.append((score, les))
        scored.sort(key=lambda t: -t[0])
        if scored:
            for _, les in scored[:limit]:
                les["used"] = int(les.get("used") or 0) + 1
                les["used_at"] = time.time()
                parts.append(f"· {les.get('text')}")
            self._usage_dirty = True
            self._save_usage_if_due()

        # 2) 攻略：按和处境重合的程度排序，提示"可以读哪几篇"。
        #    原来按文件名字母序取前 3 篇：挖铁矿时提示的是 blueprint/building/exploration，
        #    模型照着去读，白白用掉一次观察机会。
        ranked = []
        for name in self.docs():
            score = _hint_score(q, self._doc_keywords(name))
            if score >= DOC_HINT_MIN_SCORE:
                ranked.append((score, name))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        if ranked:
            parts.append(
                "（相关攻略："
                + "、".join(f"mc_load_skill({name})" for _, name in ranked[:DOC_HINT_LIMIT])
                + "）"
            )

        # 3) 世界笔记
        notes = self.notes(limit=8)
        if notes and q:
            note_lines = [ln for ln in notes.splitlines() if q & _keywords(ln)]
            if note_lines:
                parts.append("【你记过的相关事】\n" + "\n".join(note_lines[:4]))

        return "\n".join(parts)

    def render_for_prompt(self, query: str = "", limit: int = RECALL_LIMIT) -> str:
        """喂进提示词的知识块（带标题，方便模型分辨来源）。"""
        body = self.recall(query, limit) if query else ""
        if not body:
            # 没有相关命中时，给"最常用的几条"兜底——她的经验不该因为检索没命中就消失
            top = sorted(self._lessons, key=lambda d: -(d.get("used") or 0))[:3]
            if not top:
                return ""
            body = "\n".join(f"· {d.get('text')}" for d in top)
        # 标题要如实：只有真的带上了"经验"才用经验的标题，
        # 否则只是指向攻略——标错来源会让模型以为那是它自己的经验。
        has_lesson = any(ln.startswith("· ") for ln in body.splitlines())
        header = "【你从经验里学到的事】" if has_lesson else "【可能有用的攻略】"
        return f"{header}\n{body}"

    def stats(self) -> dict:
        return {
            "docs": len(self.docs()),
            "lessons": len(self._lessons),
            "notes": len(self.notes(limit=999).splitlines()) if self.notes(limit=999) else 0,
        }

    # ------------------------------------------------------------ 学习回路

    def build_lesson_prompt(self, *, skill: str, error: str, context: str = "") -> str:
        """拼一段"请把这次失败提炼成教训"的提示词。

        刻意要求**可操作**：模型很容易写成"我失败了，下次要小心"这种废话，
        那种教训存下来只会污染提示词。所以这里把格式钉死。
        """
        return f"""你刚刚做「{skill}」失败了。

【报错原文】
{error[:400]}

【当时的处境】
{context[:400] or '（没有更多信息）'}

请把这次失败提炼成**一条以后能用的经验**，要求：
- 一句话，不超过 60 字，**必须可操作**（写清"什么情况下该怎么做"）
- 不要写"我失败了""下次要小心"这类没有信息量的话
- 如果这个失败是环境造成的偶然（比如网络断了），就回答：无需记录

只回答那条经验本身，不要解释、不要加引号。如果不需要记录，就回答：无需记录"""

    def parse_lesson(self, raw: str | None, *, skill: str, source: str = "") -> str:
        """把模型写的教训收进库里（顺手过滤废话）。"""
        text = " ".join(str(raw or "").split()).strip().strip("「」\"'。")
        if not text or "无需记录" in text or len(text) < 8:
            return ""
        # 过滤"没有信息量"的句式（这些是最常见的偷懒回答）
        useless = ("我失败了", "下次小心", "要小心", "失败了", "注意安全")
        if len(text) < 20 and any(u in text for u in useless):
            return ""
        return self.add_lesson(text, tags=[skill], source=source)

