package sankuai

import "testing"

// 工具定义进入 Catboss 时必须显式带 strict:false。
// 省略时上游按严格模式规范化 schema（required 扩成全字段），模型会把
// Agent 的 optional isolation 填成 worktree —— 2026-12-05 实测回归点。
func TestToolRegistryDefaultsStrictFalse(t *testing.T) {
	body := Object{"tools": []any{
		Object{"name": "Agent", "description": "d", "input_schema": Object{
			"type": "object",
			"properties": Object{"isolation": Object{
				"type": "string", "enum": []any{"worktree", "remote"}}},
			"required": []any{"description"},
		}},
	}}
	reg, err := toolRegistry(body)
	if err != nil {
		t.Fatalf("toolRegistry: %v", err)
	}
	if len(reg.definitions) != 1 {
		t.Fatalf("definitions = %d, want 1", len(reg.definitions))
	}
	fn := obj(obj(reg.definitions[0])["function"])
	if v, ok := fn["strict"].(bool); !ok || v {
		t.Fatalf("strict = %#v, want false", fn["strict"])
	}
	// 代理不得改写源 schema 的 required（严格化的反例）。
	params := obj(fn["parameters"])
	if got := arr(params["required"]); len(got) != 1 || str(got[0]) != "description" {
		t.Fatalf("required = %#v, want [description]", params["required"])
	}
	if _, ok := obj(params["properties"])["isolation"]; !ok {
		t.Fatal("optional isolation dropped from properties")
	}
}

// 源工具显式声明时按原值保留（与 Python 侧「源声明优先」一致）。
func TestToolRegistryKeepsExplicitStrict(t *testing.T) {
	for _, want := range []bool{true, false} {
		body := Object{"tools": []any{
			Object{"name": "T", "description": "d", "strict": want,
				"input_schema": Object{"type": "object", "properties": Object{}}},
		}}
		reg, err := toolRegistry(body)
		if err != nil {
			t.Fatalf("toolRegistry: %v", err)
		}
		fn := obj(obj(reg.definitions[0])["function"])
		if v, ok := fn["strict"].(bool); !ok || v != want {
			t.Fatalf("want %v, got %#v", want, fn["strict"])
		}
	}
}
