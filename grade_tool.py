# -*- coding: utf-8 -*-
"""成绩统计工具（合并版）

一条命令跑完四个阶段：
  1. 读取文本成绩文件   —— 坏行跳过，不中断
  2. 全量导入 SQLite    —— 数据真正落到库里，不是硬编码
  3. SQL 聚合查询       —— 整体统计、按班级分组（含及格率）、平均分排名
  4. 生成中文点评       —— 统计结果交给大模型，写成报告文件

用法：
  python grade_tool.py
  python grade_tool.py --input 我的分数.txt --no-llm
  python grade_tool.py --help

各模块职责：
  models.py      数据模型（Student / Klass）
  reader.py      文本 -> 对象（只解析，不统计）
  stats.py       内存里的纯计算
  store.py       SQLite 建表、导入与聚合查询
  llm.py         大模型调用与降级
  grade_tool.py  本文件，只做编排，不写业务细节
"""

import argparse
import os
import sys
from datetime import datetime

import llm
import reader
import simple_rag
import store
from stats import failed_names

BASE_DIR = os.path.dirname(os.path.abspath(__file__))  # 获取当前 grade_tool.py 所在目录的绝对路径
DATA_FILE = os.path.join(BASE_DIR, "data", "scores.txt")  # 拼接默认成绩文件路径：<项目目录>/data/scores.txt
CLASS_FILE = os.path.join(BASE_DIR, "data", "classes.csv")  # 拼接默认班级表路径：<项目目录>/data/classes.csv
DB_FILE = os.path.join(BASE_DIR, "data", "scores.db")  # 拼接默认 SQLite 数据库文件路径：<项目目录>/data/scores.db
REPORT_FILE = os.path.join(BASE_DIR, "output", "report.txt")  # 拼接默认输出报告路径：<项目目录>/output/report.txt


# ---------- 命令行参数 ----------  # 分隔注释：命令行参数定义区
def build_parser() -> argparse.ArgumentParser:  # 定义构建命令行参数解析器的函数，返回 ArgumentParser 对象
    parser = argparse.ArgumentParser(description="成绩统计工具（读取 -> 入库 -> 统计 -> 点评）")  # 创建参数解析器并设置描述
    parser.add_argument("--input", default=DATA_FILE,  # 添加 --input 参数，默认值为 DATA_FILE
                        help="成绩文件路径（默认 data/scores.txt）")  # 设置 --input 的帮助说明
    parser.add_argument("--classes", default=CLASS_FILE,  # 添加 --classes 参数，默认值为 CLASS_FILE
                        help="班级表路径（默认 data/classes.csv）")  # 设置 --classes 的帮助说明
    parser.add_argument("--db", default=DB_FILE,  # 添加 --db 参数，默认值为 DB_FILE
                        help="SQLite 文件路径（默认 data/scores.db）")  # 设置 --db 的帮助说明
    parser.add_argument("--output", default=REPORT_FILE,  # 添加 --output 参数，默认值为 REPORT_FILE
                        help="报告输出路径（默认 output/report.txt）")  # 设置 --output 的帮助说明
    parser.add_argument("--pass-line", type=int, default=60,  # 添加 --pass-line 参数，转为 int 类型，默认 60 分
                        help="及格线，默认 60")  # 设置 --pass-line 的帮助说明
    parser.add_argument("--no-llm", action="store_true",  # 添加开关参数 --no-llm，出现时值为 True，否则为 False
                        help="跳过点评，只出统计报告")  # 设置 --no-llm 的帮助说明
    parser.add_argument("--rag", nargs="?", const="keyword", choices=("keyword",),
                        help="按关键词检索 handbook.txt 辅助点评")
    return parser  # 返回配置好的参数解析器


def normalized_file_path(path: str) -> str:
    resolved = os.path.realpath(path)
    if os.name == "nt":
        if resolved.upper().startswith("\\\\?\\UNC\\"):
            resolved = "\\\\" + resolved[8:]
        elif resolved.startswith("\\\\?\\"):
            # 同一个盘符路径可能带有 Windows 的扩展路径前缀。
            drive_path = resolved[4:]
            if os.path.splitdrive(drive_path)[0]:
                resolved = drive_path
        else:
            # Windows 会忽略普通文件名末尾的点和空格。
            resolved = resolved.rstrip(" .")
    return os.path.normcase(resolved)


def validate_paths(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    reserved = [("--input", args.input), ("--classes", args.classes)]
    if args.rag and not args.no_llm:
        reserved.append(("RAG 手册", simple_rag.HANDBOOK_FILE))
    for option, path in [("--db", args.db), ("--output", args.output)]:
        for other_option, other_path in reserved:
            same_path = normalized_file_path(path) == normalized_file_path(other_path)
            if not same_path:
                try:
                    same_path = os.path.samefile(path, other_path)
                except (FileNotFoundError, NotADirectoryError):
                    pass
            if same_path:
                parser.error(f"{option} 和 {other_option} 不能指向同一个文件：{path}")
        reserved.append((option, path))


# ---------- 给模型看的文本 ----------
def build_stats_text(ov: dict, rows: list[dict], unassigned: int, pass_line: int,
                     *, unknown: int = 0) -> str:
    """把统计结果拼成纯文本。

    不传 JSON：同一份数据转成 JSON 会多出大量引号、括号和重复的键名，
    token 翻倍，而模型读纯文本并不吃亏。
    """
    total = ov["total"]
    passed = ov["passed"]
    rate = passed / total * 100 if total else 0

    lines = [
        "本次成绩统计（及格线 %d 分）：" % pass_line,
        "总人数 %d，平均分 %.1f，最高 %d，最低 %d。"
        % (total, ov["avg_score"], ov["max_score"], ov["min_score"]),
        "及格 %d 人，及格率 %.1f%%。" % (passed, rate),
        "",
        "按班级：",
    ]
    for r in rows:
        lines.append("  %s（编号 %d，%s）：%d 人，平均 %.1f，及格率 %.1f%%，最高 %d"
                     % (r["class_name"], r["class_id"], r["teacher"], r["total"],
                        r["avg_score"], r["pass_rate"], r["max_score"]))
    if unassigned:
        lines.append("  另有 %d 人未分班，未计入班级统计。" % unassigned)
    if unknown:
        lines.append("  另有 %d 人的班级编号未匹配到班级表，未计入班级统计。" % unknown)

    return "\n".join(lines)


# ---------- 报告 ----------
def format_report(ov: dict, rows: list[dict], top: list[dict],
                  unassigned: int, low_names: list[str],
                  comment_text: str, source: str, *,
                  unknown: int = 0, pass_line: int = 60,
                  reference_titles: list[str] | None = None) -> str:
    total = ov["total"]
    passed = ov["passed"]
    rate = passed / total * 100 if total else 0

    lines = [
        "===== 成绩统计报告 =====",
        "生成时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "数据来源：%s" % source,
        "及格线：%d 分" % pass_line,
        "",
        "【整体】",
        "总人数：%d" % total,
        "平均分：%.2f" % ov["avg_score"],
        "最高分：%d    最低分：%d" % (ov["max_score"], ov["min_score"]),
        "及格人数：%d / %d    及格率：%.1f%%" % (passed, total, rate),
    ]
    if low_names:
        lines.append("不及格名单（低到高）：%s" % "、".join(low_names))

    if rows or unassigned or unknown:
        lines.append("")
        lines.append("【按班级】")
        for r in rows:
            lines.append("  %s（编号 %d，%s）：%d 人，平均 %.1f，最高 %d，及格率 %.1f%%"
                         % (r["class_name"], r["class_id"], r["teacher"], r["total"],
                            r["avg_score"], r["max_score"], r["pass_rate"]))
        if unassigned:
            lines.append("  （%d 人未分班，未计入班级统计）" % unassigned)
        if unknown:
            lines.append("  （%d 人的班级编号未匹配到班级表，未计入班级统计）" % unknown)

    if top:
        lines.append("")
        lines.append("【平均分排名前 %d】" % len(top))
        for i, t in enumerate(top, start=1):
            lines.append("  %d. %s（编号 %d）  %.1f 分"
                         % (i, t["class_name"], t["class_id"], t["avg_score"]))

    lines.append("")
    lines.append("【点评】")
    lines.append(comment_text)
    if reference_titles:
        lines.extend(["", "【检索到的手册章节】", *reference_titles])

    return "\n".join(lines) + "\n"


# ---------- 主流程 ----------
def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    validate_paths(args, parser)

    # 1. 读取。文件不存在属于「输入错了」，直接报错退出，不要装作有数据。
    try:
        students = reader.read_scores(args.input)
    except FileNotFoundError:
        print("[错误] 找不到成绩文件：%s" % args.input, file=sys.stderr)
        return 1

    if not students:
        print("[错误] %s 里没有读到任何有效记录" % args.input, file=sys.stderr)
        return 1

    # 班级表缺失不致命：可以只出整体统计，班级维度为空。
    try:
        classes = reader.read_classes(args.classes)
    except FileNotFoundError:
        print("[提示] 找不到班级表 %s，本次跳过班级维度统计" % args.classes,
              file=sys.stderr)
        classes = []

    # 2. 入库
    db_dir = os.path.dirname(os.path.abspath(args.db))
    os.makedirs(db_dir, exist_ok=True)#确保文件存在，没有就创建
    conn = store.connect(args.db)
    try:
        store.init_db(conn)
        n_stu, n_cls = store.replace_all(conn, students, classes)#学生和班级数据清空重灌，并返回导入的学生数 n_stu 和班级数 n_cls。

        # 3. 统计
        ov = store.overall(conn, args.pass_line)
        rows = store.by_class(conn, args.pass_line)
        top = store.top_classes(conn, 2)
        unassigned = store.unassigned_count(conn)
        unknown = store.unknown_class_count(conn)
    finally:
        conn.close()

    if not ov or not ov.get("total"):
        print("[错误] 数据库里没有学生记录，统计无法进行", file=sys.stderr)
        return 1

    # 4. 点评
    reference_titles = []
    if args.no_llm:
        comment_text = "（已跳过点评：--no-llm）"
    else:
        key = llm.load_key([BASE_DIR])
        if key:
            stats_text = build_stats_text(ov, rows, unassigned, args.pass_line,
                                          unknown=unknown)
            if args.rag:
                comment_text, reference_titles = simple_rag.comment_with_handbook(
                    stats_text, key,
                    has_unmatched_classes=bool(unassigned or unknown),
                )
            else:
                comment_text = llm.comment(stats_text, key)
        else:
            comment_text = "（点评未生成：没有找到有效密钥，可设置环境变量 LLM_API_KEY 或放置 key.txt）"

    report = format_report(ov, rows, top, unassigned,
                           failed_names(students, args.pass_line),
                           comment_text, args.input, unknown=unknown, pass_line=args.pass_line,
                           reference_titles=reference_titles)

    out_dir = os.path.dirname(os.path.abspath(args.output))
    os.makedirs(out_dir, exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(report)

    print(report)
    print("数据库：%s（学生 %d 条，班级 %d 条）" % (args.db, n_stu, n_cls))
    print("报告已写入：%s" % args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
