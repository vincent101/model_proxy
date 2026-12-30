package sankuai

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

type gateExpected struct {
	Status    int     `json:"status"`
	ErrorType *string `json:"error_type"`
	Message   *string `json:"message"`
}

type gateFixture struct {
	ID              string          `json:"id"`
	Request         json.RawMessage `json:"request"`
	Control         json.RawMessage `json:"text_control"`
	Original        gateExpected    `json:"expected_original"`
	ExpectedControl gateExpected    `json:"expected_control"`
}

type gateTransport struct {
	catalog, params, generation, unexpected int
	missingModel                            bool
}

func (tr *gateTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	reply := func(contentType, body string) *http.Response {
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {contentType}}, Body: io.NopCloser(strings.NewReader(body))}
	}
	if r.URL.Scheme != "https" || r.URL.Host != "catpaw.sankuai.com" {
		tr.unexpected++
		return nil, fmt.Errorf("unexpected offline destination %s", r.URL.String())
	}
	switch {
	case r.Method == http.MethodGet && r.URL.Path == "/api/chat/get-user-available-models":
		tr.catalog++
		if tr.missingModel {
			return reply("application/json", `{"data":[{"modelTypeName":"other-model","modelType":7,"supportAgent":true}]}`), nil
		}
		return reply("application/json", tCatalog), nil
	case r.Method == http.MethodPost && r.URL.Path == "/api/agent/maas/model-types":
		tr.params++
		return reply("application/json", `{"data":[]}`), nil
	case r.Method == http.MethodPost && r.URL.Path == "/api/gpt/openai/stream":
		tr.generation++
		// The text-only fixture must satisfy required tool_choice as well.
		var payload Object
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			return nil, err
		}
		for _, message := range arr(payload["messages"]) {
			if strings.Contains(str(obj(message)["content"]), "This turn must call one of the declared function tools.") {
				config := obj(payload["agentModeConfig"])
				for _, tool := range arr(config["tools"]) {
					for _, definition := range arr(obj(tool)["mcpTools"]) {
						name := str(obj(obj(definition)["function"])["name"])
						if name != "" {
							frame, _ := json.Marshal(Object{"toolCalls": []any{Object{"id": "output-id", "function": Object{"name": name, "arguments": "{}"}}}, "content": "[DONE]", "lastOne": true, "choices": []any{Object{"delta": Object{}, "finishReason": "tool_calls"}}})
							return reply("text/event-stream", "data: "+string(frame)+"\n\n"), nil
						}
					}
				}
				return nil, fmt.Errorf("required tool missing from generated payload")
			}
		}
		return reply("text/event-stream", tStream), nil
	default:
		tr.unexpected++
		return nil, fmt.Errorf("unexpected offline destination %s %s", r.Method, r.URL.String())
	}
}

func loadGateFixtures(t *testing.T) []gateFixture {
	t.Helper()
	_, file, _, _ := runtime.Caller(0)
	path := filepath.Join(filepath.Dir(file), "../../../../../../tests/samples/toolref_bridge_cases.json")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var cases []gateFixture
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) == 0 {
		t.Fatal("empty fixture table")
	}
	seen := map[string]bool{}
	for _, tc := range cases {
		if tc.ID == "" || seen[tc.ID] {
			t.Fatalf("missing or duplicate id %q", tc.ID)
		}
		seen[tc.ID] = true
	}
	return cases
}

func exerciseGate(t *testing.T, raw json.RawMessage, want gateExpected, missingModel bool) {
	t.Helper()
	tr := &gateTransport{missingModel: missingModel}
	c := New(&http.Client{Transport: tr})
	c.NoRefresh = true
	req, err := http.NewRequest(http.MethodPost, "https://bridge.invalid/v1/messages", bytes.NewReader(raw))
	if err != nil {
		t.Fatal(err)
	}
	res, err := c.RoundTrip(req, "catpaw-ide", tAuth())
	if err != nil {
		t.Fatalf("RoundTrip: %v", err)
	}
	defer res.Body.Close()
	data, err := io.ReadAll(res.Body)
	if err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != want.Status {
		t.Fatalf("status %d want %d; body %s", res.StatusCode, want.Status, data)
	}
	if want.Status == 400 {
		var body struct {
			Type  string `json:"type"`
			Error struct {
				Type    string `json:"type"`
				Message string `json:"message"`
			} `json:"error"`
		}
		if err := json.Unmarshal(data, &body); err != nil {
			t.Fatal(err)
		}
		if want.ErrorType == nil || want.Message == nil || body.Type != "error" || body.Error.Type != *want.ErrorType || body.Error.Message != *want.Message {
			t.Fatalf("error %#v, want type=%v message=%v", body, want.ErrorType, want.Message)
		}
	} else if want.ErrorType != nil || want.Message != nil {
		t.Fatalf("successful expectation contains error: %#v", want)
	}
	wantGeneration := 0
	if want.Status == 200 {
		wantGeneration = 1
	}
	if tr.generation != wantGeneration || tr.unexpected != 0 {
		t.Fatalf("generation=%d want=%d unexpected=%d", tr.generation, wantGeneration, tr.unexpected)
	}
	wantCatalog := 1
	// Format and normalization fail before the directory is read.
	if want.Message != nil && (*want.Message == "CatPaw IDE 没有已验证的结构化输出参数" || *want.Message == "系统指令仅支持文本") {
		wantCatalog = 0
	}
	if tr.catalog != wantCatalog || tr.params != wantCatalog {
		t.Fatalf("catalog=%d params=%d want=%d each", tr.catalog, tr.params, wantCatalog)
	}
}

func TestToolrefGateFixtures(t *testing.T) {
	cases := loadGateFixtures(t)
	for _, tc := range cases {
		t.Run(tc.ID+"/original", func(t *testing.T) { exerciseGate(t, tc.Request, tc.Original, false) })
		t.Run(tc.ID+"/text_control", func(t *testing.T) { exerciseGate(t, tc.Control, tc.ExpectedControl, false) })
	}
	t.Run("missing_model_precedes_message_diagnostic", func(t *testing.T) {
		msg := "当前账号目录中没有该模型，请刷新模型列表"
		kind := "invalid_request_error"
		exerciseGate(t, cases[0].Request, gateExpected{Status: 400, ErrorType: &kind, Message: &msg}, true)
	})
}
