"""入站复合凭证的测试常量与辅助。

入站凭证固定为 ``<admin_token>-<client_token>``，裸 ``client_token`` 一律 401。
因此构造 handler 的测试需要成对满足两点：

1. FakeConfig 提供 ``get_admin_token()`` 返回 ``ADMIN_TOKEN``；
2. 请求头写成 ``auth_header("<client_token>")``。

集中在这里，避免每个测试文件各写一份常量。
"""

ADMIN_TOKEN = "test-admin-ingress"

# 常见 client_token：多数测试只需一个能被 strategy 命中的值。
DEFAULT_CLIENT = "tok"


def auth_header(client_token: str = DEFAULT_CLIENT, *, scheme: str = "Bearer") -> str:
    """返回 ``Authorization`` 头的值。"""
    return f"{scheme} {ADMIN_TOKEN}-{client_token}"


def api_key_header(client_token: str = DEFAULT_CLIENT) -> str:
    """返回 ``x-api-key`` 头的值。"""
    return f"{ADMIN_TOKEN}-{client_token}"
