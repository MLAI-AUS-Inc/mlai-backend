package connector

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/beeper/chatgpt-dots/pkg/chatgpt"
	"maunium.net/go/mautrix/bridgev2"
	"maunium.net/go/mautrix/bridgev2/bridgeconfig"
	"maunium.net/go/mautrix/event"
)

func TestMLAIPresentation(t *testing.T) {
	m := chatgpt.Message{}
	m.Content.Text = "Allow once? https://chatgpt.com/dots/home"
	if mlaiPresentation(m, nil, nil, "", false) != nil {
		t.Fatal("plain text created a control")
	}
	if got := mlaiPresentation(m, nil, nil, "native-picker-definition", true); got["kind"] != "question" {
		t.Fatal("native option picker lost its question type")
	}
	if got := mlaiPresentation(m, nil, nil, "", true); got["kind"] != "approval" {
		t.Fatal("opaque confirmation was promoted to question")
	}
	task := &chatgpt.ThreadStatus{Title: "Research", Status: "inProgress"}
	if got := mlaiPresentation(m, &incomingAttachment{Type: "thread"}, task, "", false); got["kind"] != "task" || got["status"] != task.Status {
		t.Fatal("native task lost its state")
	}
	if got := mlaiPresentation(m, &incomingAttachment{Type: "widget"}, nil, "", false); got["kind"] != "handoff" {
		t.Fatal("native widget lost its handoff")
	}
}

func TestMLAIPresentationNativeToMatrix(t *testing.T) {
	c := &Client{connector: &Connector{bridge: &bridgev2.Bridge{Config: &bridgeconfig.BridgeConfig{CommandPrefix: "!dots"}}}}
	for _, tc := range []struct{ name, native, expected string }{
		{"picker", `{"id":"card","account_user_id":"dot","content":{"text":"Pick one"},"message_metadata":{"option_picker":{"options":["One","Two"]}}}`, "question"},
		{"form", `{"id":"card","account_user_id":"dot","content":{"elicitation":{"request_id":"req","thread_id":"thread","params":{"threadId":"thread","mode":"form","message":"Which file?","requestedSchema":{"type":"object","properties":{"file":{"type":"string","enum":["One","Two"]}}}}}}}`, "question"},
		{"approval", `{"id":"card","account_user_id":"dot","content":{"elicitation":{"request_id":"req","thread_id":"thread","params":{"threadId":"thread","message":"Save rule?","requestedSchema":{"type":"object","properties":{}}}}}}`, "approval"},
		{"owner", `{"id":"card","account_user_id":"me","content":{"text":"Pick one"},"message_metadata":{"option_picker":{"options":["One","Two"]}}}`, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var m chatgpt.Message
			if err := json.Unmarshal([]byte(tc.native), &m); err != nil {
				t.Fatal(err)
			}
			converted, err := c.convertIncoming(context.Background(), &RoomState{DotMember: "dot"}, nil, nil, m, nil)
			if err != nil || len(converted.Parts) != 1 {
				t.Fatalf("conversion: %v", err)
			}
			part := converted.Parts[0]
			presentation, _ := part.Extra["au.mlai.dot.presentation"].(map[string]any)
			if tc.expected == "" {
				if presentation != nil || part.Type == event.EventUnstablePollStart {
					t.Fatal("owner produced a signed control")
				}
			} else if part.Type != event.EventUnstablePollStart || presentation["kind"] != tc.expected || presentation["version"] != 1 {
				t.Fatalf("unexpected native projection: %v", presentation)
			}
		})
	}
}
