# =====================================================================
# 文件标注（新增注释块，作者原有 docstring 与逻辑均未改动）
# 职责：验证命令行/环境变量网络参数解析：默认 server 0.0.0.0:9527、
#     命令行 > 环境变量优先级、client 模式必须指定 host、非法端口/模式报错。
# 依赖/被调用：由 `python3 -m unittest discover tests` 发现执行；
#     依赖 ground_station.__main__.build_arg_parser / resolve_network_config。
# 接口契约：§1（地面默认 server 0.0.0.0:9527）、§9-Q2（client 模式）。
# 对外接口：无（测试类 TestNetworkConfig）。
# =====================================================================
"""命令行 / 环境变量网络参数测试（契约 §1：地面默认 server 0.0.0.0:9527）。"""

import unittest

from ground_station.__main__ import build_arg_parser, resolve_network_config


def resolve(argv, env=None):
    args = build_arg_parser().parse_args(argv)
    return resolve_network_config(args, env or {})


class TestNetworkConfig(unittest.TestCase):
    def test_defaults_to_contract_server(self):
        self.assertEqual(resolve([]), ("0.0.0.0", 9527, "server"))

    def test_env_variables_are_used(self):
        env = {
            "GROUND_STATION_HOST": "192.168.4.20",
            "GROUND_STATION_PORT": "9600",
            "GROUND_STATION_MODE": "client",
        }
        self.assertEqual(resolve([], env), ("192.168.4.20", 9600, "client"))

    def test_cli_overrides_env(self):
        env = {"GROUND_STATION_HOST": "192.168.4.20", "GROUND_STATION_PORT": "9600"}
        self.assertEqual(
            resolve(["--host", "10.0.0.2", "--port", "9700"], env),
            ("10.0.0.2", 9700, "server"),
        )

    def test_client_mode_requires_host(self):
        with self.assertRaises(ValueError):
            resolve(["--mode", "client"], {})

    def test_invalid_env_port_and_mode(self):
        with self.assertRaises(ValueError):
            resolve([], {"GROUND_STATION_PORT": "not-a-port"})
        with self.assertRaises(ValueError):
            resolve([], {"GROUND_STATION_MODE": "peer"})
        with self.assertRaises(ValueError):
            resolve(["--port", "70000"], {})


if __name__ == "__main__":
    unittest.main()
