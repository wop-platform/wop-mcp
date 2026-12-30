"""多进程 + 多线程并发写：不丢行、不交错，seq 唯一且连续，HEAD.json 永远是完整 JSON。"""
from __future__ import annotations

import json
import multiprocessing
import threading
from collections import Counter

import pytest

from wop_mcp import main as wop_main

PROCESSES, CALLS = 4, 50


def _hammer() -> None:
    """子进程入口：5 线程各调 10 次，任何一次返回不符就以非 0 退出。"""
    failures = []

    def worker() -> None:
        for _ in range(CALLS // 5):
            if wop_main.wop_call_api("/pay", body="{}") != "{}":
                failures.append(1)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failures, "有调用返回不符"


@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # 多线程进程 fork 的告警与本用例无关
def test_parallel_writers_keep_journal_and_head_consistent(harness):
    bucket = harness.seed()
    wop_main.wop_call_api("/pay", body="{}")  # 父进程先初始化一次：子进程继承缓存后仍须重新初始化
    torn, processes, stop = [], [], threading.Event()

    def watch_head() -> None:
        while not stop.is_set():
            try:
                json.loads((bucket / "HEAD.json").read_text())
            except FileNotFoundError:
                pass
            except ValueError as exc:
                torn.append(exc)

    reader = threading.Thread(target=watch_head)
    context = multiprocessing.get_context("fork")
    try:
        processes = [context.Process(target=_hammer) for _ in range(PROCESSES)]
        for process in processes:
            process.start()
        reader.start()  # 先 fork 再起监视线程：子进程不继承别的线程持有的锁
        for process in processes:
            process.join(120)
    finally:
        stop.set()
        if reader.ident is not None:
            reader.join()
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()

    assert [process.exitcode for process in processes] == [0] * PROCESSES
    assert torn == []
    rows = harness.rows()
    assert len(rows) == 2 + PROCESSES * CALLS * 2
    assert [row["seq"] for row in rows] == list(range(1, len(rows) + 1))  # 唯一且连续
    assert "journal_repaired" not in [row["type"] for row in rows]
    requests = Counter(row["seq"] for row in rows if row["type"] == "request_prepared")
    results = Counter(row["pair_seq"] for row in rows if "pair_seq" in row)
    assert requests == results and set(results.values()) == {1}  # 每个请求恰好一条结果
    head = json.loads((bucket / "HEAD.json").read_text())
    assert (head["raw_cursor"], head["updated_at"]) == (len(rows), rows[-1]["ts"])
