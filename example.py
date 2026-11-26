#!/usr/bin/env python3
"""End-to-end HTTP demo with an old boolean-form client and a new raw-choice client.

Run directly:

    python3 example.py

The script starts/stops real Uvicorn subprocesses on a temporary SQLite file,
so the restart section proves that opaque credentials survive a process restart.
Only the Python standard library is used by the demo client itself.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Http:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        expected_status: int | None = None,
    ) -> tuple[int, dict[str, Any]]:
        data = None
        request_headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)

        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                status = response.status
                text = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            status = exc.code
            text = exc.read().decode("utf-8")

        payload = json.loads(text) if text else {}
        if expected_status is not None and status != expected_status:
            raise AssertionError(
                f"{method} {path} expected {expected_status}, got {status}:\n"
                + json.dumps(payload, ensure_ascii=False, indent=2)
            )
        return status, payload


def start_server(db_path: Path, port: int) -> tuple[subprocess.Popen[bytes], Any]:
    log_file = (db_path.parent / "uvicorn.log").open("ab")
    env = dict(os.environ)
    env["RULES_DB"] = str(db_path)
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
    ]
    process = subprocess.Popen(
        cmd,
        cwd=PROJECT_ROOT,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    deadline = time.time() + 45
    last_error: Exception | None = None
    while time.time() < deadline:
        if process.poll() is not None:
            log_file.close()
            log_text = (db_path.parent / "uvicorn.log").read_text(
                encoding="utf-8", errors="replace"
            )
            raise RuntimeError(f"server exited early:\n{log_text[-4000:]}")
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/health", timeout=1
            ) as response:
                if response.status == 200:
                    return process, log_file
        except Exception as exc:  # server is still starting
            last_error = exc
            time.sleep(0.2)

    process.kill()
    log_file.close()
    raise RuntimeError(f"server did not become healthy: {last_error}")


def stop_server(process: subprocess.Popen[bytes], log_file: Any) -> None:
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)
    log_file.close()


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("-" * 78)


def print_keys(title: str, value: Any) -> None:
    print(f"\n{title}")
    print(json.dumps(value, ensure_ascii=False, indent=2))


def old_headers(reader_id: str) -> dict[str, str]:
    return {"X-Reader-Id": reader_id}


def main() -> None:
    demo_dir = Path(tempfile.mkdtemp(prefix="distribution-rules-demo-"))
    db_path = demo_dir / "rules.db"
    port = find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    http = Http(base_url)

    print(f"临时 SQLite 数据库: {db_path}")
    print(f"HTTP 服务地址: {base_url}")

    server, log_file = start_server(db_path, port)
    try:
        # 1. Initial channel state -----------------------------------------
        banner("1. 渠道查询的初始实际规则（全部沿用集团默认）")
        _, initial_channel = http.request(
            "GET", "/api/channel/publications/demo/rules", expected_status=200
        )
        print_keys("初始渠道规则:", initial_channel["regions"])

        # 2. Old client rename + new client region edit + merged save -------
        banner("2. 旧端改名称、新端改 US 原始选择，随后旧端整表保存并成功合写")
        old_reader = "store-beijing-01"
        _, old_form = http.request(
            "GET",
            "/api/v1/publications/demo/form",
            headers=old_headers(old_reader),
            expected_status=200,
        )
        print(
            "旧端读到: name=%r, regions=%s"
            % (old_form["name"], json.dumps(old_form["regions"], ensure_ascii=False))
        )
        print(f"旧端凭据（不透明，前 12 位）: {old_form['credential'][:12]}...")

        # The old user changes only the name. The region map is the complete
        # form exactly as read; untouched values must be skipped by the server.
        merged_save_body = {
            "credential": old_form["credential"],
            "name": "周刊：旧端改名版",
            "regions": dict(old_form["regions"]),
        }

        _, new_patch = http.request(
            "PATCH",
            "/api/v2/publications/demo",
            {"choices": {"US": "allow"}},
            expected_status=200,
        )
        print("\n新端已把 US 的原始选择改为 allow（显式允许）:")
        print_keys("US 新状态:", new_patch["regions"]["US"])

        _, merged_result = http.request(
            "POST",
            "/api/v1/publications/demo/save",
            merged_save_body,
            headers=old_headers(old_reader),
            expected_status=200,
        )
        state = merged_result["publication"]
        assert state["name"] == "周刊：旧端改名版"
        assert state["regions"]["US"]["raw_choice"] == "allow"
        assert state["regions"]["US"]["effective_allowed"] is True
        assert state["regions"]["US"]["source"] == "explicit"
        assert state["regions"]["CN"]["raw_choice"] == "inherit"
        assert state["regions"]["EU"]["raw_choice"] == "inherit"
        print("\n合写成功：旧端名称已保存；新端的 US 显式 allow 未被旧表单覆盖；")
        print("旧端未改动的 CN/EU 仍是 inherit，没有被物化为显式设置。")
        print_keys("合写后的渠道规则:", merged_result["channel_rules"]["regions"])

        # 3. Group default change must not move an explicit setting ---------
        banner("3. 集团修改 US 默认值；US 的显式 allow 不受影响")
        http.request(
            "PUT",
            "/api/group/regions/US/default",
            {"allowed": True},
            expected_status=200,
        )
        _, after_default_true = http.request(
            "GET", "/api/v2/publications/demo", expected_status=200
        )
        assert after_default_true["regions"]["US"]["source"] == "explicit"
        assert after_default_true["regions"]["US"]["effective_allowed"] is True

        http.request(
            "PUT",
            "/api/group/regions/US/default",
            {"allowed": False},
            expected_status=200,
        )
        _, after_default_false = http.request(
            "GET", "/api/v2/publications/demo", expected_status=200
        )
        assert after_default_false["regions"]["US"]["raw_choice"] == "allow"
        assert after_default_false["regions"]["US"]["source"] == "explicit"
        assert after_default_false["regions"]["US"]["effective_allowed"] is True
        print("US 默认值经历 false -> true -> false；刊物的 US 始终是显式 allow/True。")

        # 4. Credential survives a real process restart ---------------------
        banner("4. 编辑凭据跨进程重启，且仍绑定原刊物和原读取者")
        restart_reader = "store-restart-check"
        _, restart_form = http.request(
            "GET",
            "/api/v1/publications/demo/form",
            headers=old_headers(restart_reader),
            expected_status=200,
        )
        unchanged_body = {
            "credential": restart_form["credential"],
            "name": restart_form["name"],
            "regions": dict(restart_form["regions"]),
        }

        stop_server(server, log_file)
        print("服务进程已停止；使用同一个 SQLite 文件重新启动...")
        server, log_file = start_server(db_path, port)

        http.request(
            "POST",
            "/api/v1/publications/demo/save",
            unchanged_body,
            headers=old_headers(restart_reader),
            expected_status=200,
        )
        print("重启后，原读取者用原凭据回传未改动整表：200 OK。")

        _, wrong_reader = http.request(
            "POST",
            "/api/v1/publications/demo/save",
            unchanged_body,
            headers=old_headers("mall-impersonator"),
            expected_status=403,
        )
        assert wrong_reader["error"] == "credential_reader_mismatch"
        print("换一个读取者使用该凭据：403 credential_reader_mismatch。")

        http.request(
            "POST",
            "/api/v2/publications",
            {"id": "other", "name": "另一本刊物"},
            expected_status=201,
        )
        wrong_publication_body = {
            "credential": restart_form["credential"],
            "name": "另一本刊物",
            "regions": {},
        }
        _, wrong_publication = http.request(
            "POST",
            "/api/v1/publications/other/save",
            wrong_publication_body,
            headers=old_headers(restart_reader),
            expected_status=403,
        )
        assert wrong_publication["error"] == "credential_publication_mismatch"
        print("把同一凭据拿到另一本刊物保存：403 credential_publication_mismatch。")

        # 5. Real conflict with a group default change ----------------------
        banner("5. 旧端修改 EU；集团默认在读取后变化（并改回），整次保存 409")
        conflict_reader = "store-conflict-demo"
        _, conflict_form = http.request(
            "GET",
            "/api/v1/publications/demo/form",
            headers=old_headers(conflict_reader),
            expected_status=200,
        )
        assert conflict_form["regions"]["EU"] is True
        stale_conflict_body = {
            "credential": conflict_form["credential"],
            "name": conflict_form["name"],
            "regions": dict(conflict_form["regions"]),
        }
        stale_conflict_body["regions"]["EU"] = False  # old user: stop EU

        # true -> false -> true: net boolean returns to the read value, but
        # the default revision proves that a change happened and came back.
        http.request(
            "PUT",
            "/api/group/regions/EU/default",
            {"allowed": False},
            expected_status=200,
        )
        http.request(
            "PUT",
            "/api/group/regions/EU/default",
            {"allowed": True},
            expected_status=200,
        )

        _, eu_channel = http.request(
            "GET", "/api/channel/publications/demo/rules", expected_status=200
        )
        assert eu_channel["regions"]["EU"] == {
            "allowed": True,
            "source": "group_default",
        }

        status, conflict_response = http.request(
            "POST",
            "/api/v1/publications/demo/save",
            stale_conflict_body,
            headers=old_headers(conflict_reader),
            expected_status=409,
        )
        conflict = conflict_response["details"]["conflicts"][0]
        assert conflict["reason"] == "group_default_changed_after_read"
        assert conflict["snapshot_default_revision"] == 1
        assert conflict["current_default_revision"] == 3
        print(
            "旧端看到 EU=True 并改成 False；集团默认已 true -> false -> true。\n"
            "当前实际值虽又是 True，但修订号已从 1 变为 3，因此返回 409："
        )
        print_keys("冲突条目:", conflict)

        _, rejected_state = http.request(
            "GET", "/api/v2/publications/demo", expected_status=200
        )
        assert rejected_state["regions"]["EU"]["raw_choice"] == "inherit"
        assert rejected_state["regions"]["EU"]["effective_allowed"] is True
        print("整次保存被拒绝：EU 仍为 inherit/True，没有写入旧端的 False。")

        # 6. Re-read, then a non-conflicting old region edit is explicit ----
        banner("6. 旧端重新读表后仍选择停止 EU：成功保存为显式 stop")
        _, fresh_form = http.request(
            "GET",
            "/api/v1/publications/demo/form",
            headers=old_headers(conflict_reader),
            expected_status=200,
        )
        fresh_save_body = {
            "credential": fresh_form["credential"],
            "name": fresh_form["name"],
            "regions": dict(fresh_form["regions"]),
        }
        fresh_save_body["regions"]["EU"] = False
        _, fresh_result = http.request(
            "POST",
            "/api/v1/publications/demo/save",
            fresh_save_body,
            headers=old_headers(conflict_reader),
            expected_status=200,
        )
        eu_state = fresh_result["publication"]["regions"]["EU"]
        assert eu_state["raw_choice"] == "stop"
        assert eu_state["effective_allowed"] is False
        assert eu_state["source"] == "explicit"
        print("无冲突的旧端布尔修改已映射为显式选择：")
        print_keys("EU 最终状态:", eu_state)

        banner("演示完成：所有断言通过 ✅")
        print(f"可检查临时数据库: {db_path}")
        print(f"服务日志: {demo_dir / 'uvicorn.log'}")
    finally:
        if server.poll() is None:
            stop_server(server, log_file)


if __name__ == "__main__":
    main()
