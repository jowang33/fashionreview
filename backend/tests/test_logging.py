"""日志级别、格式和任务上下文回归测试。"""

import io
import logging
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.core.logging import (
    _ConsoleHandler,
    _ContextFilter,
    _LevelFormatter,
    setup_logging,
    task_context,
    task_logging,
)
from app.services import evaluation_service, retriever


class LoggingTests(unittest.TestCase):
    def setUp(self):
        self.root = logging.getLogger()
        self.old_level = self.root.level
        self.stream = io.StringIO()
        self.handler = _ConsoleHandler(self.stream)
        self.handler.setFormatter(_LevelFormatter())
        self.handler.addFilter(_ContextFilter())
        self.root.setLevel(logging.DEBUG)
        self.root.addHandler(self.handler)
        self.logger = logging.getLogger("logging-test")

    def tearDown(self):
        self.root.removeHandler(self.handler)
        self.root.setLevel(self.old_level)

    def output(self) -> str:
        self.handler.flush()
        return self.stream.getvalue()

    def test_info_only_contains_time_task_and_message(self):
        with task_context(58):
            self.logger.info("开始图片点评")
        line = self.output().strip()
        self.assertRegex(line, r"^\d{2}:\d{2}:\d{2} \[TAST 58\] 开始图片点评$")
        self.assertNotIn("INFO", line)
        self.assertNotIn("logging-test", line)

    def test_debug_keeps_diagnostic_context(self):
        with task_context(58):
            self.logger.debug("Prompt 详情")
        line = self.output().strip()
        self.assertIn("| DEBUG |", line)
        self.assertIn("| MainThread", line)
        self.assertIn("logging-test", line)
        self.assertIn("[TAST 58] Prompt 详情", line)

    def test_notice_hides_exception_and_debug_can_show_stack(self):
        self.root.setLevel(logging.INFO)
        try:
            raise ValueError("测试异常")
        except ValueError:
            self.logger.warning("处理失败", exc_info=True)
            notice = self.output()
            self.assertIn("处理失败", notice)
            self.assertNotIn("Traceback", notice)
            self.root.setLevel(logging.DEBUG)
            self.logger.debug("异常详情", exc_info=True)
        debug = self.output()
        self.assertIn("Traceback", debug)
        self.assertIn("ValueError: 测试异常", debug)

    def test_third_party_info_is_hidden_at_info_level(self):
        self.root.setLevel(logging.INFO)
        names = ("httpx", "uvicorn.access", "watchfiles.main", "openai._base_client")
        for name in names:
            logging.getLogger(name).info("GET /health 200")
        self.assertEqual(self.output(), "")

    def test_third_party_debug_and_warning_remain_visible(self):
        logging.getLogger("httpx").info("请求详情")
        self.assertRegex(self.output(), r"\| DEBUG .*httpx.*请求详情")
        self.root.setLevel(logging.INFO)
        logging.getLogger("httpx").warning("请求失败")
        self.assertRegex(self.output(), r"\| WARNING .*请求失败")

    def test_third_party_exception_has_debug_stack_only_in_debug(self):
        for level in (logging.INFO, logging.DEBUG):
            with self.subTest(level=level):
                self.stream.seek(0)
                self.stream.truncate()
                self.root.setLevel(level)
                try:
                    raise RuntimeError("服务器异常")
                except RuntimeError:
                    logging.getLogger("uvicorn.error").exception("请求处理失败")
                output = self.output()
                self.assertRegex(output.splitlines()[0], r"\| ERROR .*请求处理失败$")
                self.assertEqual("Traceback" in output, level == logging.DEBUG)
                if level == logging.DEBUG:
                    self.assertIn("| DEBUG |", output)
                    self.assertIn("RuntimeError: 服务器异常", output)

    def test_task_decorator_resets_context_after_call(self):
        @task_logging
        def run(task_id: int):
            self.logger.info("任务内部")

        run(7)
        self.logger.info("任务外部")
        lines = self.output().splitlines()
        self.assertRegex(lines[0], r"\[TAST 7\] 任务内部$")
        self.assertTrue(re.search(r"^\d{2}:\d{2}:\d{2} 任务外部$", lines[1]))

    def test_task_context_restores_after_nested_failure(self):
        @task_logging
        def fail(task_id: int):
            self.logger.info("内部失败")
            raise ValueError("中断")

        with task_context(58):
            with self.assertRaises(ValueError):
                fail(task_id=59)
            self.logger.info("回到外部")
        self.logger.info("无任务")
        lines = self.output().splitlines()
        self.assertIn("[TAST 59] 内部失败", lines[0])
        self.assertIn("[TAST 58] 回到外部", lines[1])
        self.assertNotIn("[TAST", lines[2])

    def test_reused_thread_does_not_keep_old_task(self):
        @task_logging
        def run(task_id: int):
            self.logger.info("线程任务")

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(run, 58).result()
            pool.submit(run, 59).result()
            pool.submit(self.logger.info, "线程空闲").result()
        lines = self.output().splitlines()
        self.assertIn("[TAST 58]", lines[0])
        self.assertIn("[TAST 59]", lines[1])
        self.assertNotIn("[TAST", lines[2])

    def test_prompt_is_hidden_at_info_and_still_saved(self):
        batch = {
            "dim_code": "SPACE", "dim_name": "空间美学", "metrics": [],
        }
        rendered = SimpleNamespace(
            system="系统提示原文", user="用户提示原文", model="test", temperature=0.3,
        )
        response = MagicMock(
            prompt_text="完整提示词", text='{"scores": []}',
            model="test", token_usage=12,
        )
        response.parse_json.return_value = {"scores": []}
        with (
            patch.object(evaluation_service, "connection_scope") as scope,
            patch.object(evaluation_service.pb, "render_template", return_value=rendered),
            patch.object(evaluation_service, "chat", return_value=response),
            patch.object(evaluation_service.repo, "create_prompt_log") as save,
        ):
            for level in (logging.INFO, logging.DEBUG):
                self.root.setLevel(level)
                self.stream.seek(0)
                self.stream.truncate()
                evaluation_service._score_one_dimension("新天地", batch, "", 58)
                output = self.output()
                self.assertEqual("系统提示原文" in output, level == logging.DEBUG)
                self.assertEqual("tokens=" in output, level == logging.DEBUG)
                self.assertIn("[TAST 58]", output)
            self.assertEqual(save.call_count, 2)
            save.assert_called_with(
                scope.return_value.__enter__.return_value,
                58, "score:空间美学", "完整提示词", '{"scores": []}', "test", 12,
            )

    def test_setup_reuses_handler_and_uvicorn_emits_once(self):
        names = ("uvicorn", "uvicorn.error", "uvicorn.access")
        loggers = [logging.getLogger(name) for name in names]
        saved = [(item.handlers[:], item.level, item.propagate) for item in loggers]
        try:
            with (
                patch.object(self.root, "handlers", []),
                patch("app.core.logging.sys.stdout", self.stream),
            ):
                setup_logging("INFO")
                setup_logging("INFO")
                self.assertEqual(len(self.root.handlers), 1)
                logging.getLogger("uvicorn.error").info("服务启动")
                logging.getLogger("uvicorn.access").info("GET /health")
                self.assertEqual(self.output().count("服务启动"), 1)
                self.assertNotIn("GET /health", self.output())
                setup_logging("DEBUG")
                logging.getLogger("uvicorn.access").info("GET /health")
                self.assertIn("| DEBUG |", self.output())
        finally:
            for item, (handlers, level, propagate) in zip(loggers, saved):
                item.handlers = handlers
                item.setLevel(level)
                item.propagate = propagate

    def test_concurrent_scoring_and_rag_keep_task_numbers(self):
        barrier = Barrier(4)

        def group(metrics):
            return [
                {
                    "dim_name": row["metric_code"], "dim_code": "SPACE",
                    "metrics": [row],
                }
                for row in metrics
            ]

        def render(conn, stage, *, dim_code, variables):
            return SimpleNamespace(
                system=variables["street_name"], user=variables["dim_name"],
                model="test", temperature=0.3,
            )

        def chat(system, user, **kwargs):
            barrier.wait(timeout=5)
            response = MagicMock(prompt_text="", text="{}", model="test", token_usage=1)
            response.parse_json.return_value = {
                "scores": [{"code": user, "score": 4, "reason": "测试"}],
            }
            return response

        @task_logging
        def run(task_id: int):
            facts = retriever.get_retriever().retrieve(f"地点{task_id}")
            metrics = [
                {
                    "metric_id": number,
                    "metric_code": f"{task_id}维度{number}",
                    "metric_name": f"测试指标{number}",
                }
                for number in (1, 2)
            ]
            return evaluation_service.score_all_metrics("新天地", metrics, facts, task_id)

        self.root.setLevel(logging.INFO)
        with (
            patch.object(evaluation_service, "connection_scope"),
            patch.object(evaluation_service.pb, "group_metrics_by_dimension", side_effect=group),
            patch.object(evaluation_service.pb, "render_template", side_effect=render),
            patch.object(evaluation_service.repo, "create_prompt_log"),
            patch.object(evaluation_service, "chat", side_effect=chat),
            patch.object(evaluation_service, "progress"),
            patch.object(retriever, "get_settings", return_value=SimpleNamespace(rag_enabled=True)),
            patch.object(retriever.profile_service, "ensure_profiles"),
            patch.object(retriever.profiles, "search_profile", side_effect=RuntimeError("故障")),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [pool.submit(run, task_id) for task_id in (58, 59)]
            for future in futures:
                result = future.result(timeout=10)
                self.assertEqual(len(result), 2)
                self.assertTrue(all(item["score"] == 4 for item in result.values()))
        lines = self.output().splitlines()
        for task_id in (58, 59):
            relevant = [line for line in lines if f"[TAST {task_id}]" in line]
            self.assertTrue(any("RAG 检索失败" in line for line in relevant))
            for number in (1, 2):
                dim = f"维度「{task_id}维度{number}」"
                matching = [line for line in lines if dim in line]
                self.assertEqual(len(matching), 2)
                self.assertTrue(all(f"[TAST {task_id}]" in line for line in matching))


if __name__ == "__main__":
    unittest.main()
