//go:build pocfake

package main

// 带 pocfake 标签的构建一律使用确定性假上游，**永不触网**。
// 构建标签本身就是开关：正式构建不含本文件。去掉环境变量门是刻意的——
// 若依赖 POC_FAKE 环境变量，误漏该变量会让假 token 打到真实上游。
import (
	"encoding/json"
	"io"
	"net/http"
	"strings"

	"catboss/bridge"
)

func init() {
	bridge.TransportFactory = func() *http.Client { return &http.Client{Transport: fakeTransport{}} }
}

type fakeTransport struct{}

// Only the marked ABI fixture should receive a required tool call. The
// response is constant: never echo a name or arguments supplied in the body.
func fakeToolrefRequired(r *http.Request) bool {
	if r.Method != http.MethodPost || r.URL.Path != "/api/gpt/openai/stream" || r.Body == nil {
		return false
	}
	defer r.Body.Close()
	var payload struct {
		Messages []struct {
			Role    string `json:"role"`
			Content string `json:"content"`
		} `json:"messages"`
		AgentModeConfig struct {
			Tools []struct {
				UseName  string `json:"toolUseName"`
				Enabled  bool   `json:"enable"`
				MCPTools []struct {
					Function struct {
						Name string `json:"name"`
					} `json:"function"`
				} `json:"mcpTools"`
			} `json:"tools"`
		} `json:"agentModeConfig"`
	}
	if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
		return false
	}
	var marked, required bool
	for _, message := range payload.Messages {
		marked = marked || (message.Role == "user" && message.Content == "toolref-fixture-required-fake-tool-v1")
		required = required || (message.Role == "system" && message.Content == "This turn must call one of the declared function tools.")
	}
	if !marked || !required {
		return false
	}
	for _, tool := range payload.AgentModeConfig.Tools {
		if tool.UseName == "use_mcp_tool" && tool.Enabled && len(tool.MCPTools) == 1 &&
			tool.MCPTools[0].Function.Name == "mcp_tool_catboss_fake_tool" {
			return true
		}
	}
	return false
}

func (fakeTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	json200 := func(s string) *http.Response {
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"application/json"}},
			Body: io.NopCloser(strings.NewReader(s))}
	}
	switch {
	case strings.Contains(r.URL.Path, "/websso/token/get"):
		return json200(`{"code":0,"data":{"access_token":"at2","refresh_token":"rt2","token_exchange_attestation":"a2"}}`), nil
	case strings.Contains(r.URL.Path, "/websso/whoami"):
		return json200(`{"code":0,"data":{"subject":"mis1","introspectionResultEnum":"SUCCESS"}}`), nil
	case strings.Contains(r.URL.Path, "get-user-available-models"):
		return json200(`{"data":[{"modelTypeName":"gpt-6.2-sol","modelType":7,"supportAgent":true,"supportThinking":true}]}`), nil
	case strings.Contains(r.URL.Path, "model-types"):
		return json200(`{"data":[]}`), nil
	case strings.Contains(r.URL.Path, "/stream"):
		sse := "data: {\"content\":\"Hello\"}\n\ndata: {\"content\":\"Hello CatPaw\",\"usage\":{\"prompt_tokens\":11,\"completion_tokens\":3}}\n\ndata: {\"content\":\"[DONE]\",\"lastOne\":true,\"choices\":[{\"delta\":{},\"finishReason\":\"stop\"}]}\n\n"
		if fakeToolrefRequired(r) {
			sse = `data: {"toolCalls":[{"id":"pocfake-toolref-call","function":{"name":"mcp_tool_catboss_fake_tool","arguments":"{}"}}],"content":"[DONE]","lastOne":true,"choices":[{"delta":{},"finishReason":"tool_calls"}]}` + "\n\n"
		}
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"text/event-stream"}},
			Body: io.NopCloser(strings.NewReader(sse))}, nil
	}
	return &http.Response{StatusCode: 404, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(`{}`))}, nil
}
