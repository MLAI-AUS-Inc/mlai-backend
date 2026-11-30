# How Maek answers in shared conversations

## The owner's private chat

In a one-to-one DM between the verified owner and their Dot, send the owner's request to their existing Dot. It can search Gmail, send an email, or use its other connected apps within the owner's provider permissions. Keep account selection and any required action approval at the provider. Return the result to that DM. Beeper describes this same personal-agent experience for its ChatGPT Dots connection. [Beeper's integration guide](https://help.beeper.com/en_US/quick-references/ai-assistants-in-beeper)

A public room, an invite-only channel and a group DM are all shared conversations. A one-to-one DM with someone else's Dot gives that person the existing owner-only notice. Determine the audience from verified relay membership and conversation type.

## Four settings

Offer these under the personal agent's settings. Preserve **Only I can use it here** for existing installations and as the initial default.

| Setting | When I tag Maek in a shared conversation | When someone else tags Maek there |
| --- | --- | --- |
| **Private chat only** | MLAI replies “Open your private chat with Maek to use its tools,” with a button to open that DM. | MLAI replies “Maek works in Sam's private chat.” Both notices use zero model calls. |
| **Limited shared tools** | I can use the tools enabled for this shared conversation. My private DM retains my full set. | Members can ask for the same approved operations. The room sees the answer. |
| **Only I can use it here** | My verified mention can use Maek's normal tools. Maek replies in the same thread, visible to everyone there. | MLAI replies “Sorry, only Sam Donegan can chat with this agent.” The request uses zero model calls. |
| **Everyone can use all connected tools** | I can use the full set enabled for this shared connection. | Any current member, including someone who joins later, can trigger those tools and see replies. Offer this setting only on connections with provider-supported shared authority. |

Use the owner's and agent's current display names in the UI. For **Everyone**, show the room, connected accounts and actual actions before enabling. Suggested warning for a connection with Gmail enabled:

> Anyone in this room, including future members, could ask the agent to read your email or send a message from your account. Its answers are visible in this room and its work may use your quota.

Require a separate **Enable full access for this room** confirmation. The owner can turn access off from the same setting. Show changes to the provider, tools or audience before accepting a broader grant.

## What counts as limited

1. Start with operations whose inputs and outputs can already be shared with every recipient. Examples include time-zone conversion and looking up an event in the room's published agenda. Verify access to the exact source on every call.
2. Offer calendar availability as a separate opt-in. The owner selects one calendar and working hours. For example, a member can ask for two 30-minute meeting times in the next seven days. Query free/busy and return at most two available slots. Keep calendar identifiers, raw busy intervals, event titles, locations, attendees and descriptions out of the response. Limit repeated queries per room and requester. [Google Calendar free/busy](https://developers.google.com/workspace/calendar/api/v3/reference/freebusy/query)
3. Give shared requests a separate execution context with the exact allowed operations. It can see the verified request and the approved room sources. Exclude personal Dot history and memory, private files, inbox search, raw Calendar event reads, browser sessions, and actions such as sending email or creating events. Enforce the input, source and output rules in code for each tool. If an operation cannot be constrained this way, keep it unavailable.

## Implementation and acceptance

1. Store an owner-controlled, versioned permission for the installation and conversation. Resolve the exact owner, caller, conversation type, current membership and policy when the signed mention arrives. Handle local replies before fetching conversation context or contacting a provider.
2. Apply the same authorization to subscription-driven mentions and direct submissions. Bind accepted work to the original caller, thread and policy version. Recheck membership, permissions and provider authority before tool calls and before posting results. A downgrade or revocation cancels queued shared work. Deduplicate retries and outbound actions by the signed request ID.
3. For limited use, ship the room-safe operations first and the explicitly enabled availability operation second. For full shared use, qualify a provider connection that can represent the caller and legitimately delegate the selected tools. OpenAI documents owner-only direction for a personal Dot. Keep the full shared option unavailable for that connection. A Grok Team Bot is a candidate for a separately authorized shared identity. Confirm actual MLAI member mapping, provider approvals and tool access before offering it. [OpenAI Dot ownership](https://learn.chatgpt.com/docs/enterprise/dots-security) · [Grok Team Bots](https://docs.x.ai/grok-bot/create-a-team-bot)
4. Verify the owner DM, public channel, private channel, group DM and guest DM with two distinct MLAI accounts. For each supported setting, assert the exact reply destination, visible fields and provider/tool calls. Test a participant joining or leaving, a setting change while work is queued, a guest tagging by reply, and duplicate delivery. Use synthetic Gmail and calendar fixtures to verify action review, a single successful write and removal of private event fields. Release guest execution only after those checks pass for that provider.
