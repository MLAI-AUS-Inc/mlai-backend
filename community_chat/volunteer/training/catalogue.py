"""Reviewed-source DRAFT learning content, never automatically published.

Only explicit local pilot setup may publish these synthetic/practice definitions.
Real venue access, contact details and task-sheet URLs belong in an approved event
briefing. Tech has no course definition, enrollment or certificate path in v1.
"""
from .contracts import Course, Option, Question, Step, validate_course


def question(key, prompt, choices, answer, feedback):
    return Question(key, prompt, tuple(Option(key, label) for key, label in choices), answer, feedback)


def ethics_step(key, title, prompt, choices, answer, feedback):
    return Step(key, title, "Choose the response that respects people and the limits of the volunteer role.",
                (question(key, prompt, choices, answer, feedback),))


ETHICS_DRAFT = validate_course(Course("ethics", "ethics-draft-2026-11", "Shared volunteer ethics",
    "Draft for local practice. All five responses must be correct in the same attempt.", 5, (
    ethics_step("respect", "Respect and inclusion", "Another volunteer mocks a first-time attendee and excludes them. What do you do?",
        (("join_in", "Join in to fit in."), ("support_lead", "Check the attendee is okay, respond respectfully and involve the lead where appropriate."),
         ("ignore", "Assume the attendee can deal with it.")), "support_lead", "Support inclusion respectfully and get the lead's help where appropriate."),
    ethics_step("privacy", "Attendee privacy", "A friend asks for a screenshot of the check-in list. What do you do?",
        (("send_friend", "Send it because they know people."), ("post_public", "Post it publicly so everyone has the same information."),
         ("keep_private", "Decline and keep attendee information in authorised event processes.")), "keep_private", "Access to attendee information is limited to authorised event work."),
    ethics_step("consent", "Boundaries and consent", "An attendee does not want to be photographed. What do you do?",
        (("respect_no", "Respect their decision and follow the event's photo-preference process."), ("keep_asking", "Keep asking until they agree."),
         ("take_quickly", "Take the photo without mentioning it.")), "respect_no", "A person's refusal is enough; follow the agreed photo-preference process."),
    ethics_step("accountability", "Honesty and accountability", "You enter the wrong check-in information. What do you do?",
        (("hide", "Hide the mistake."), ("report_correct", "Tell the responsible lead promptly and help correct it through the proper process."),
         ("change_totals", "Change other records to make totals match.")), "report_correct", "Report errors promptly and correct them through the responsible lead."),
    ethics_step("limits", "Limits and asking for help", "An unfamiliar task may be unsafe. What do you do?",
        (("try_anyway", "Attempt it immediately to look helpful."), ("ask_attendee", "Ask an attendee to do it."),
         ("ask_lead", "Explain your limits and ask the designated lead for instructions or an alternative.")), "ask_lead", "Recognise the limits of your role and seek appropriate support."),
)))


EVENTS_DRAFT = validate_course(Course("events", "events-draft-2026-11", "Events101",
    "Draft practice course: seven required chapters, not attendance, a shift assignment or external accreditation.", 35, (
    Step("role_briefing", "Your role, briefing and finding things",
        "Practice briefing (fictional): check in at the welcome desk; signs are in the labelled setup kit; venue access goes through the venue liaison. "
        "Read the actual event briefing for the venue, room, entry point, shift, task sheet and current lead. Ask before moving unfamiliar equipment or accessing storage.", (
        question("resources", "In the fictional briefing, where do you check in and find signs?",
            (("welcome_kit", "Welcome desk; labelled setup kit."), ("any_room", "Any room; search restricted storage.")), "welcome_kit", "Use the named check-in and approved supply locations in the current briefing."),
        question("missing_access", "Who handles missing venue-access instructions?",
            (("guess", "Guess the access route."), ("liaison", "Ask the named venue liaison or event lead.")), "liaison", "Use the current named contact; do not invent or share restricted access details."))),
    Step("commitments", "Commitments, task sheet and proactiveness",
        "Practice task sheet: prepare check-in5:15–5:45; welcome attendees5:40–6:15. Confirm cover with the lead for the five-minute overlap. "
        "For delay or cancellation, contact the lead early, identify the shift and realistic arrival, check receipt and use the backup for urgent unanswered changes. "
        "After finishing, suggest a useful next task without abandoning an assigned post.", (
        question("overlap", "The two sample shifts overlap5:40–5:45. What is the right response?",
            (("leave", "Leave the desk to start the second task."), ("confirm_cover", "Confirm cover and the handover with the lead.")), "confirm_cover", "The lead confirms cover; a quiet desk is not permission to leave it unattended."),
        question("late", "Your shift is close, you will be late, and the primary contact has not acknowledged your message. What next?",
            (("backup", "Use the briefing's backup route and state the affected shift and realistic arrival."), ("wait_silently", "Wait silently until you arrive.")), "backup", "Communicate the affected task and timing early, confirm receipt and use the approved backup."))),
    Step("attendee_care", "Attendee care, respect and boundaries",
        "Greet and direct people discreetly. Use the minimum information required for check-in; registration exceptions belong to the authorised lead. "
        "Respect photo preferences and accessibility needs. Do not share the attendee list or promise services outside your role.", (
        question("care", "A nervous first-time attendee has no registration and declines photos. What do you do?",
            (("lead_private", "Welcome them discreetly, ask the lead about registration and respect the photo preference."),
             ("public_list", "Read the list publicly and admit them yourself.")), "lead_private", "Welcome respectfully; let the authorised lead decide exceptions and honour consent."),)),
    Step("refreshments", "Food and refreshments",
        "Carry out only the food lead's approved serving, hygiene and cleanup tasks. Two sample platters have lost their labels. "
        "Use approved ingredient information and refer uncertainty to the food lead; never guess or promise an item is safe.", (
        question("allergy", "An attendee asks about an unlabelled platter's ingredients. What do you say?",
            (("probably_safe", "It is probably safe."), ("verify_food", "I cannot confirm; let the food lead verify before you rely on it.")), "verify_food", "Uncertain dietary or allergy details must be verified by the designated food lead."),)),
    Step("escalation", "Problems, incidents and escalation",
        "Assigned routine directions can be within your role. Unfamiliar AV equipment and sensitive concerns go to the appropriate lead. "
        "For immediate danger or an alarm, follow the venue's urgent-response procedure. Keep incident details in the approved reporting route.", (
        question("directions", "A visitor needs directions to the main room. Which response fits?",
            (("routine", "Provide the approved directions within your assigned role."), ("ignore", "Ignore the visitor.")), "routine", "Routine approved directions can be handled within your assigned role."),
        question("unfamiliar_av", "A speaker asks you to fix unfamiliar AV equipment. What do you do?",
            (("technical_lead", "Ask the technical lead or approved operator."), ("experiment", "Experiment with the equipment.")), "technical_lead", "Specialist equipment needs the designated approved operator."),
        question("alarm", "The venue alarm sounds. What do you do?",
            (("finish_task", "Finish check-in first."), ("urgent_procedure", "Follow the event and venue urgent-response procedure.")), "urgent_procedure", "Urgent safety instructions take priority over routine event tasks."))),
    Step("handover", "Handover, pack-down and recognition",
        "Coordinate cover before leaving, tell the replacement and lead what is done and outstanding, update the task sheet as agreed and return equipment as instructed. "
        "Report only work and time actually contributed through the current approved recognition process. Course completion creates no attendance or Roo award.", (
        question("handover_order", "Which is a workable handover?",
            (("coordinate", "Confirm cover, share outstanding work, update the sheet and return equipment as instructed."),
             ("leave_first", "Leave first and hope someone finds the equipment.")), "coordinate", "An agreed handover preserves cover and gives the next person useful context."),
        question("recognition", "What should a contribution summary claim?",
            (("actual_work", "The role, completed work and actual time, subject to the existing reviewer process."),
             ("training_hours", "Automatic event points for finishing this course.")), "actual_work", "Training is separate from completed volunteer work, attendance and points."))),
    Step("final_scenario", "Final event scenario and acknowledgement",
        "You will be late to registration. The briefing has a backup contact. At arrival an attendee has a missing registration; near shift end the desk is quiet and the replacement has not arrived. "
        "Practise the complete response, then acknowledge the event briefing and limits of your role.", (
        question("final_shift", "Which complete response protects the attendee and the team?",
            (("complete_response", "Notify the lead early with shift and arrival; use the backup if urgent and unanswered; protect check-in data; ask about exceptions; keep cover until handover and record actual work."),
             ("skip_process", "Arrive without notice, admit the attendee yourself and leave when the desk is quiet.")), "complete_response", "Communicate early, protect information, use the authorised lead, hand over safely and record actual contribution."),),
        requires_acknowledgement=True),
)))

DRAFT_COURSES = {"ethics": ETHICS_DRAFT, "events": EVENTS_DRAFT}
TECH_STATUS = "coming_soon"
