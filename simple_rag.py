# -*- coding: utf-8 -*-
"""极简版 RAG（检索增强生成）演示脚本（按章节切分与关键词检索）"""

import os
import re
import sys

import llm

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HANDBOOK_FILE = os.path.join(BASE_DIR, "handbook.txt")

RAG_COMMENT_SYSTEM_PROMPT = (
    "你是教学助理。根据【本次成绩统计】写一段客观的中文点评，"
    "先概括本次表现，再根据【手册参考资料】给出一条可执行的辅导建议。"
    "约八十到一百二十字，直接输出正文。"
    "人数、分数、及格率及及格线以本次成绩统计为准。"
    "手册中的阈值只用于选择建议，须结合本次统计判断适用区间。"
    "手册中的示例和推测不能作为本次事实。"
    "缺少相关证据时，不推断失分原因、学习态度、分数分布或历次变化。"
)


# ---------- 1. 加载与切分 ----------
def load_and_chunk(filepath: str) -> list[str]:
    """读取文档并按中文大标题（一、二、三……）切分成多个文本块（Chunk）。"""
    with open(filepath, "r", encoding="utf-8-sig") as f:
        text = f.read().strip()

    raw_chunks = re.split(r"(?=^[一二三四五六七八九十]+、)", text, flags=re.MULTILINE)
    chunks = [c.strip() for c in raw_chunks if c.strip() and not c.startswith("《教学质量")]
    return chunks


# ---------- 2. 关键词检索 ----------
def tokenize(text: str) -> set[str]:
    """把中英文文本拆成用于匹配的最小词片集合（2-gram 滑窗 + 英文数字词）。"""
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "", text.lower())
    tokens = set()
    for i in range(len(cleaned) - 1):
        tokens.add(cleaned[i:i + 2])
    tokens.update(re.findall(r"[a-z0-9]+", text.lower()))
    return tokens


def retrieve(query: str, chunks: list[str], top_k: int = 2) -> list[tuple[float, str]]:
    """按查询与章节共有的词片数量排序，仅返回得分大于零的章节。"""
    q_tokens = tokenize(query)
    if not chunks or not q_tokens or top_k <= 0:
        return []

    scored = []
    for chunk in chunks:
        score = float(len(q_tokens & tokenize(chunk)))
        if score > 0:
            scored.append((score, chunk))
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[:top_k]


# ---------- 3. 拼装 Prompt 并调用大模型 ----------
def comment_with_handbook(stats_text: str, api_key: str, *,
                          has_unmatched_classes: bool = False) -> tuple[str, list[str]]:
    """从手册检索辅导规则，返回点评及检索到的章节标题。"""
    try:
        chunks = load_and_chunk(HANDBOOK_FILE)
    except (OSError, UnicodeError) as error:
        print(f"[提示] 无法读取手册，改用普通点评：{error}", file=sys.stderr)
        return llm.comment(stats_text, api_key), []

    query = "及格率分级诊断与措施 教学辅导建议"
    if has_unmatched_classes:
        query += " 未分班 班级编号无法匹配班级表 统计口径"

    hits = retrieve(query, chunks)
    if not hits:
        print("[提示] 手册未检索到相关章节，改用普通点评。", file=sys.stderr)
        return llm.comment(stats_text, api_key), []

    reference_text = "\n\n---\n\n".join(chunk for _, chunk in hits)
    prompt = f"【本次成绩统计】\n{stats_text}\n\n【手册参考资料】\n{reference_text}"
    comment = llm.comment(prompt, api_key, system_prompt=RAG_COMMENT_SYSTEM_PROMPT)
    titles = [chunk.splitlines()[0] for _, chunk in hits]
    return comment, titles


def ask_rag(query: str, chunks: list[str], api_key: str) -> str:
    """执行一次完整的 RAG 问答。"""
    hits = retrieve(query, chunks, top_k=2)

    if not hits:
        context = "（未检索到相关参考资料）"
    else:
        context = "\n\n---\n\n".join(
            f"[参考片段 {i}（匹配度 {score}）]\n{chunk}"
            for i, (score, chunk) in enumerate(hits, start=1)
        )

    prompt = (
        "请严格依据以下【参考资料】回答用户问题。\n"
        "规则：\n"
        "1. 只能使用参考资料中明确提到的信息，严禁自行编造或脑补；\n"
        "2. 如果参考资料中没有提到问题涉及的内容，请直接回答“参考资料中未提及相关规定”。\n\n"
        f"【参考资料】\n{context}\n\n"
        f"【用户问题】\n{query}"
    )

    print("检索命中的片段数：%d" % len(hits))
    for i, (score, chunk) in enumerate(hits, start=1):
        first_line = chunk.splitlines()[0]
        print("  -> 片段 %d（得分 %g）：%s" % (i, score, first_line))

    return llm.comment(prompt, api_key, system_prompt="你是手册问答助手，请依据所给资料回答。")


# ---------- 主入口 ----------
def main() -> int:
    if not os.path.exists(HANDBOOK_FILE):
        print("[错误] 找不到知识库文件：%s" % HANDBOOK_FILE, file=sys.stderr)
        return 1

    key = llm.load_key([BASE_DIR])
    if not key:
        print("[错误] 未找到 API Key，请检查环境变量或 key.txt", file=sys.stderr)
        return 1

    chunks = load_and_chunk(HANDBOOK_FILE)
    print("知识库加载完成，共切分为 %d 个章节片段。\n" % len(chunks))

    print("使用本地关键词检索匹配手册章节。\n")

    test_questions = [
        "及格率低于 60% 时，辅导建议第一步应该做什么？",
        "如果有学生没有分班，统计报告里应该怎么处理？",
        "这份手册里关于学生心理健康辅导或考场纪律是怎么规定的？",
    ]

    for q in test_questions:
        print("=" * 50)
        print("问题：%s" % q)
        answer = ask_rag(q, chunks, key)
        print("回答：%s\n" % answer)

    return 0


if __name__ == "__main__":
    sys.exit(main())
