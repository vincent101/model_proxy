"""The standalone keeper's copied ACL policy must not silently drift."""
import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def security_tree(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    body = []
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue  # module provenance docstrings intentionally differ
        if isinstance(node, ast.FunctionDef) and node.name == "replacefile_control_equivalent":
            continue  # modelproxy record commit helper, unused by keeper
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "SE_DACL_AUTO_INHERITED"):
            continue
        body.append(node)
    return ast.dump(ast.Module(body=body, type_ignores=[]), include_attributes=False)


class CredentialACLConsistencyTests(unittest.TestCase):
    def test_standalone_acl_policy_matches_proxy(self):
        self.assertEqual(security_tree(ROOT / "core" / "windows_acl.py"),
                         security_tree(ROOT / "vendor" / "mtsso_keeper" / "windows_credential_acl.py"))


if __name__ == "__main__":
    unittest.main()
