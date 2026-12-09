package connector

import "github.com/beeper/chatgpt-dots/pkg/chatgpt"

// mlaiPresentation describes what the verified native converter actually received.
// The parent calls it only for messages authored by the verified Dot member.
func mlaiPresentation(m chatgpt.Message, attachment *incomingAttachment, thread *chatgpt.ThreadStatus, picker string, poll bool) map[string]any {
	if poll {
		kind := "approval"
		if _, _, fixedChoice := m.Content.Elicitation.Choices(); fixedChoice || picker != "" {
			kind = "question"
		}
		return map[string]any{"version": 1, "kind": kind}
	}
	if attachment != nil {
		switch attachment.Type {
		case "thread":
			if thread != nil {
				return map[string]any{"version": 1, "kind": "task", "title": thread.Title, "status": thread.Status}
			}
		case "widget":
			return map[string]any{"version": 1, "kind": "handoff"}
		}
	} else if m.Content.Elicitation != nil {
		return map[string]any{"version": 1, "kind": "handoff"}
	}
	return nil
}
