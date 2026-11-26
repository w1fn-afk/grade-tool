# -*- coding: utf-8 -*-
"""验收脚本：不依赖 pytest，用 print 逐条检查各层行为。

运行方式：python test_grade_tool.py
每条显示 [通过] 即表示符合预期，最后给出汇总与退出码。

覆盖范围：
  reader  解析、容错（坏行/非数字/空行）、班级表读取
  stats   纯计算，含负数边界与排序
  store   SQLite 导入、聚合、按班及格率、未分班计数、重复导入的幂等性
  CLI     路径冲突、离线统计、同名班级及缺少匹配班级的记录
  llm     缺少依赖、异常响应及模型切换
"""

import io
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import grade_tool
import llm
import simple_rag
import store
from models import Klass, Student
from reader import read_classes, read_scores
from stats import average, count_failed, failed_names, max_score

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, "data", "scores.txt")
CLASS_FILE = os.path.join(BASE_DIR, "data", "classes.csv")

_ok = 0
_bad = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    """统一输出格式，顺便统计通过/失败数量。"""
    global _ok, _bad
    if condition:
        _ok += 1
        print("[通过] %s%s" % (label, ("  " + detail) if detail else ""))
    else:
        _bad += 1
        print("[失败] %s%s" % (label, ("  " + detail) if detail else ""))


def check_cli_regressions() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        input_file = root / "scores.txt"
        class_file = root / "classes.csv"
        database = root / "scores.db"
        report = root / "report.txt"
        input_data = "甲,90,1\n乙,70,2\n丙,80,99\n丁,52\n"
        class_data = "1,同名班,老师甲\n2,同名班,老师乙\n"
        input_file.write_text(input_data, encoding="utf-8-sig")
        class_file.write_text(class_data, encoding="utf-8")

        script = str(Path(BASE_DIR) / "grade_tool.py")
        command = [sys.executable, "-B", "-E", "-S", "-X", "utf8", script]
        run_options = dict(capture_output=True, text=True, encoding="utf-8", timeout=20)
        result = subprocess.run([*command, "--help"], **run_options)
        check("CLI 无第三方依赖时可打开帮助", result.returncode == 0 and "--no-llm" in result.stdout)

        input_args = ["--input", str(input_file), "--classes", str(class_file)]
        conflicts = [
            (database, input_file, ("--output", "--input")),
            (database, class_file, ("--output", "--classes")),
            (input_file, report, ("--db", "--input")),
            (class_file, report, ("--db", "--classes")),
            (database, database, ("--output", "--db")),
        ]
        if os.name == "nt":
            conflicts.append((database, str(database) + ".", ("--output", "--db")))

        for db_path, output_path, flags in conflicts:
            result = subprocess.run(
                [*command, *input_args, "--db", str(db_path), "--output", str(output_path), "--no-llm"],
                **run_options,
            )
            check(f"CLI 拒绝 {flags[0]} 与 {flags[1]} 路径冲突",
                  result.returncode == 2
                  and f"{flags[0]} 和 {flags[1]} 不能指向同一个文件" in result.stderr
                  and input_file.read_text(encoding="utf-8-sig") == input_data
                  and class_file.read_text(encoding="utf-8") == class_data
                  and not database.exists() and not report.exists())

        output_args = ["--db", str(database), "--output", str(report), "--pass-line", "70"]
        result = subprocess.run([*command, *input_args, *output_args, "--no-llm"], **run_options)
        report_text = report.read_text(encoding="utf-8") if report.exists() else ""
        check("CLI 无第三方依赖时生成离线报告并标注及格线",
              result.returncode == 0 and "及格线：70 分" in report_text
              and "及格人数：3 / 4" in report_text, result.stderr.strip())
        check("CLI 同名班级分别参与排名",
              "1. 同名班（编号 1）  90.0 分" in report_text
              and "2. 同名班（编号 2）  70.0 分" in report_text)
        check("CLI 分别显示未分班和班级编号未匹配的人数",
              "总人数：4" in report_text and "1 人未分班" in report_text
              and "1 人的班级编号未匹配到班级表" in report_text)

        missing_class_args = ["--input", str(input_file), "--classes", str(root / "missing.csv")]
        result = subprocess.run([*command, *missing_class_args, *output_args, "--no-llm"], **run_options)
        report_text = report.read_text(encoding="utf-8") if report.exists() else ""
        check("CLI 缺班级表时仍汇总未匹配和未分班记录",
              result.returncode == 0 and "3 人的班级编号未匹配到班级表" in report_text
              and "1 人未分班" in report_text and "【平均分排名" not in report_text)

        requests_mock = Mock()
        requests_mock.post.side_effect = [
            model_response(None),
            Mock(status_code=200, **{"json.return_value": None}),
            model_response("  "),
        ]
        with patch.dict(sys.modules, {"requests": requests_mock}), \
             patch.object(llm, "load_key", return_value="fake-key"), \
             patch.object(llm, "MODELS", ["model-1", "model-2", "model-3"]), \
             patch.object(sys, "argv", [script, *input_args, *output_args]), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status = grade_tool.main()
        report_text = report.read_text(encoding="utf-8")
        check("CLI 模型返回空值、异常结构或空白时仍生成统计报告",
              status == 0 and requests_mock.post.call_count == 3
              and "所有模型当前不可用" in report_text and "总人数：4" in report_text)


def model_response(content: object) -> Mock:
    response = Mock(status_code=200)
    response.json.return_value = {"choices": [{"message": {"content": content}}]}
    return response


def check_llm_regressions() -> None:
    with patch.dict(sys.modules, {"requests": None}):
        result = llm.comment("模拟统计", "fake-key")
    check("llm 缺少 requests 时提示安装", "python -m pip install requests" in result)

    requests_mock = Mock()
    requests_mock.post.side_effect = [
        Mock(status_code=429),
        model_response(123),
        model_response(" 模拟点评 "),
    ]
    with patch.dict(sys.modules, {"requests": requests_mock}), \
         patch.object(llm, "MODELS", ["model-1", "model-2", "model-3"]), \
         redirect_stderr(io.StringIO()):
        result = llm.comment("模拟统计", "fake-key")
    check("llm 限流或点评为非字符串时切换模型并接受有效点评",
          result == "模拟点评" and requests_mock.post.call_count == 3)


def check_rag_regressions() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        scores = root / "scores.txt"
        classes = root / "classes.csv"
        report = root / "report.txt"
        scores.write_text("模拟学生甲,55,1\n模拟学生乙,80,99\n", encoding="utf-8")
        classes.write_text("1,一班,模拟老师\n", encoding="utf-8")
        args = ["grade_tool.py", "--input", str(scores), "--classes", str(classes),
                "--db", str(root / "scores.db"), "--output", str(report), "--pass-line", "70"]

        def run_rag(flags, responses, handbook_path=simple_rag.HANDBOOK_FILE):
            requests_mock = Mock(RequestException=OSError)
            requests_mock.post.side_effect = responses
            with patch.dict(sys.modules, {"requests": requests_mock}), \
                 patch.object(llm, "load_key", return_value="fake-key"), \
                 patch.object(simple_rag, "HANDBOOK_FILE", handbook_path), \
                 patch.object(sys, "argv", args + flags), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                status = grade_tool.main()
            return status, report.read_text(encoding="utf-8"), requests_mock.post.call_args_list

        status, text, calls = run_rag(["--rag"], [model_response("模拟手册点评")])
        messages = calls[0].kwargs["json"]["messages"]
        prompt = messages[1]["content"]
        check("RAG 将当前统计和手册章节用于点评，并在报告列出命中章节",
              status == 0 and [call.args[0] for call in calls] == [llm.CHAT_URL]
              and messages[0]["content"] == simple_rag.RAG_COMMENT_SYSTEM_PROMPT
              and "及格线 70 分" in prompt and "及格率 50.0%" in prompt
              and "模拟学生甲" not in prompt and "模拟学生乙" not in prompt
              and "及格率分级诊断与措施" in prompt and "总体评估原则" in prompt
              and "模拟手册点评" in text and "【检索到的手册章节】" in text
              and "及格率分级诊断与措施" in text and "总体评估原则" in text)

        chunks = ["及格率 辅导建议", "未分班 统计口径", "及格率"]
        check("RAG 关键词排序、数量限制与无匹配结果",
              simple_rag.retrieve("及格率 辅导建议", chunks, top_k=1)[0][1] == chunks[0]
              and simple_rag.retrieve("xyz", chunks) == []
              and simple_rag.retrieve("及格率", chunks, top_k=0) == [])

        requests_mock = Mock(RequestException=OSError)
        requests_mock.post.side_effect = [model_response("模拟手册回答") for _ in range(3)]
        with patch.dict(sys.modules, {"requests": requests_mock}), \
             patch.object(llm, "load_key", return_value="fake-key"), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status = simple_rag.main()
        check("RAG 独立问答仅调用点评接口",
              status == 0 and requests_mock.post.call_count == 3
              and all(call.args[0] == llm.CHAT_URL for call in requests_mock.post.call_args_list))

        status, text, calls = run_rag(["--rag"], [model_response("模拟普通点评")],
                                      str(root / "missing-handbook.txt"))
        check("RAG 手册缺失时回退到普通点评",
              status == 0 and "模拟普通点评" in text and "【检索到的手册章节】" not in text
              and calls[0].kwargs["json"]["messages"][0]["content"] == llm.SYSTEM_PROMPT)


def main() -> int:
    print("=== 开始验收 ===")

    # ---------- reader ----------
    students = read_scores(DATA_FILE)
    check("reader 读文件", len(students) == 10, "读到 %d 个" % len(students))
    check("reader 解析班级列", students[0].class_id == 1,
          "第一个是 %r" % (students[0],))

    # 容错：坏行、非数字、空行都要跳过而不中断
    tmp = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
    tmp.write("张三,85\n坏行没有逗号\n李四,abc\n王五,58\n\n赵六,76\n")
    tmp.close()
    try:
        got = read_scores(tmp.name)
        names = [s.name for s in got]
        check("reader 容错跳过坏行", names == ["张三", "王五", "赵六"], str(names))
    finally:
        os.unlink(tmp.name)

    classes = read_classes(CLASS_FILE)
    check("reader 读班级表", len(classes) == 3, "读到 %d 个班" % len(classes))

    # ---------- stats ----------
    check("stats 平均分",
          average([Student("张三", 80), Student("李四", 90), Student("王五", 100)]) == 90)
    check("stats 最高分",
          max_score([Student("张三", 80), Student("李四", 100), Student("王五", 90)]) == 100)
    # 边界：全负数，防止"擂主初始化为 0"这类写法出错
    check("stats 全负数最高分",
          max_score([Student("A", -5), Student("B", -2), Student("C", -9)]) == -2)
    check("stats 不及格人数",
          count_failed([Student("张三", 85), Student("李四", 58),
                        Student("王五", 43), Student("赵六", 90)]) == 2)
    check("stats 不及格名单按分数升序",
          failed_names([Student("甲", 58), Student("乙", 43), Student("丙", 90)]) == ["乙", "甲"])

    # ---------- store ----------
    db_fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(db_fd)
    try:
        conn = store.connect(db_path)
        try:
            store.init_db(conn)
            store.replace_all(conn, students, classes)

            ov = store.overall(conn)
            check("store 整体人数", ov["total"] == 10, "total=%r" % ov["total"])
            check("store 整体通过数", ov["passed"] == 7, "passed=%r" % ov["passed"])

            rows = store.by_class(conn)
            check("store 按班分组数量", len(rows) == 3, "分到 %d 个班" % len(rows))

            rates = {r["class_name"]: r["pass_rate"] for r in rows}
            check("store 按班及格率",
                  rates.get("三班") == 100.0 and rates.get("一班") == 75.0
                  and rates.get("二班") == 50.0, str(rates))

            check("store 平均分排名取前 2", len(store.top_classes(conn, 2)) == 2)
            check("store 未分班计数", store.unassigned_count(conn) == 0)

            # 幂等：再导入一次，数量不应翻倍
            store.replace_all(conn, students, classes)
            check("store 重复导入不翻倍", store.overall(conn)["total"] == 10)

            # JOIN 会过滤掉没有班级的学生，这里确认它们能被单独统计
            store.replace_all(conn, students + [Student("无班级", 66)], classes)
            check("store 未分班的学生不被 JOIN 吞掉",
                  store.unassigned_count(conn) == 1
                  and store.overall(conn)["total"] == 11)
        finally:
            conn.close()
    finally:
        os.unlink(db_path)

    check_cli_regressions()
    check_llm_regressions()
    check_rag_regressions()

    print("=== 验收结束 ===")
    print("通过 %d 项，失败 %d 项" % (_ok, _bad))
    return 0 if _bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
