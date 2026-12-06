# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：验证命令行/环境变量网络参数解析：默认 client 连机载热点 10.42.0.1:9527、
#     server 模式默认监听 0.0.0.0、命令行 > 环境变量优先级、非法端口/模式报错、
#     --mock 未显式指定 mode 时自动 server、显式 client 冲突、wait_for_link 联动判定。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.__main__.build_arg_parser / resolve_network_config /
#     wait_for_link / main。
# 接口契约：§1（端口 9527）、§9-Q2（机载热点：机载 server、地面 client）。
# 对外接口：无（测试类 TestNetworkConfig / TestArgParserAndMain）。
# =====================================================================
"""命令行 / 环境变量网络参数测试（默认 client 连机载热点 10.42.0.1:9527）。"""

import unittest

from ground_station.__main__ import build_arg_parser, main, resolve_network_config, wait_for_link


def resolve(argv, env=None):
    args = build_arg_parser().parse_args(argv)
    return resolve_network_config(args, env or {})


class TestNetworkConfig(unittest.TestCase):
    def test_defaults_to_aircraft_hotspot_client(self):
        # 机载 RDK 开热点做 server，地面默认作为 client 连 10.42.0.1:9527。
        self.assertEqual(resolve([]), ("10.42.0.1", 9527, "client"))

    def test_server_mode_defaults_to_listen_all(self):
        self.assertEqual(resolve(["--mode", "server"]), ("0.0.0.0", 9527, "server"))

    def test_env_variables_are_used(self):
        env = {
            "GROUND_STATION_HOST": "192.168.4.20",
            "GROUND_STATION_PORT": "9600",
            "GROUND_STATION_MODE": "server",
        }
        self.assertEqual(resolve([], env), ("192.168.4.20", 9600, "server"))

    def test_cli_overrides_env(self):
        env = {"GROUND_STATION_HOST": "192.168.4.20", "GROUND_STATION_PORT": "9600"}
        self.assertEqual(
            resolve(["--host", "10.0.0.2", "--port", "9700"], env),
            ("10.0.0.2", 9700, "client"),
        )

    def test_client_mode_without_host_uses_default_hotspot(self):
        self.assertEqual(resolve(["--mode", "client"], {}), ("10.42.0.1", 9527, "client"))

    def test_invalid_env_port_and_mode(self):
        with self.assertRaises(ValueError):
            resolve([], {"GROUND_STATION_PORT": "not-a-port"})
        with self.assertRaises(ValueError):
            resolve([], {"GROUND_STATION_MODE": "peer"})
        with self.assertRaises(ValueError):
            resolve(["--port", "70000"], {})


class TestArgParserAndMain(unittest.TestCase):
    def test_argparse_rejects_unknown_mode(self):
        with self.assertRaises(SystemExit):
            build_arg_parser().parse_args(["--mode", "peer"])

    def test_mock_requires_server_mode(self):
        # --mock 依赖本进程监听；显式 client 模式应直接拒绝并返回 2。
        self.assertEqual(main(["--mock", "--mode", "client"]), 2)

    def test_mock_without_explicit_mode_auto_uses_server(self):
        # 本机闭环必须有监听端：未显式指定 mode 时 --mock 自动用 server，恢复原 README 命令。
        self.assertEqual(resolve(["--mock"]), ("0.0.0.0", 9527, "server"))
        self.assertEqual(resolve(["--mock", "--port", "9600"]), ("0.0.0.0", 9600, "server"))

    def test_mock_with_explicit_client_mode_stays_client(self):
        self.assertEqual(
            resolve(["--mock", "--mode", "client"]), ("10.42.0.1", 9527, "client")
        )
        self.assertEqual(
            resolve(["--mock"], {"GROUND_STATION_MODE": "client"}),
            ("10.42.0.1", 9527, "client"),
        )

    def test_wait_for_link_reports_link_state(self):
        class Link:
            def __init__(self, up):
                self.up = up

            def isLinkUp(self):
                return self.up

        self.assertTrue(wait_for_link(Link(True), timeout=0.1))
        self.assertFalse(wait_for_link(Link(False), timeout=0.05))


if __name__ == "__main__":
    unittest.main()
