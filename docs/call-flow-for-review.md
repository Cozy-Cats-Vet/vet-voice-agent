# How the AI phone receptionist handles calls: for clinic review

*For the veterinarian and practice manager. Everything below comes from the receptionist's current call script and settings. Where something is a placeholder, still undecided, or depends on how the phone system is set up, it says so.*

> **Placeholders to replace before go-live.** The clinic's name (Cozy Cats Vet), phone (301-587-0052), address (10 Post Office Road, Suite 223, Silver Spring, MD 20910) and weekday hours are now the real ones. Emergencies the clinic can't take are referred to the list of emergency hospitals on the clinic's website (cozycats.vet/emergencies), which Ava reads out as "cozy cats dot vet slash emergencies"; Ava never names a hospital or reads out a hospital's number. Still a sample value: the front-desk extension calls are handed to. The receptionist is called **"Ava"**. It is currently connected to test records, not the live NectarVet records.

## 1. Summary

Ava answers calls that the front desk passes to it. It greets the caller, works out who they are from caller ID or by asking, and sorts the call into one of six types: a cat that has died or end-of-life care, a sick or injured cat, cancelling or rescheduling an appointment, a routine appointment, a refill, or a general question. It asks a fixed set of questions for each type and decides urgency (emergency, same-day or routine) from lists in the script. Emergencies go straight to staff while the clinic is open (including the lunch break); when closed or on a holiday, the caller is sent to the emergency hospitals listed on the clinic's website. During the lunch break Ava never tells a caller to go to an emergency hospital (the clinic's rule). Same-day problems go to staff while open and become urgent messages at lunch, after hours and on holidays. Routine visits become appointment requests that staff confirm. Cancellations and reschedules always go to a person. Ava never confirms an appointment, never diagnoses, and never gives medical advice. Everything ends up as a message in a staff inbox and a note on the client's record. **This is a cats-only practice in the script**: other animals are turned away (except that emergencies still get the emergency referral).

## 2. Greeting

Ava speaks as soon as the call connects. The wording depends on whether caller ID matches one client on file:

- **Caller recognised:** "Thanks for calling Cozy Cats Vet, this is Ava, the clinic's automated assistant. Am I speaking with [client's first name]?"
- **Caller not recognised:** "Thanks for calling Cozy Cats Vet, this is Ava, the clinic's automated assistant. How can I help you and your cat today?"

The greeting says Ava is automated. It does **not** say that the call is transcribed or that messages are recorded.

## 3. What Ava asks callers

**Who is calling.** Ava first checks caller ID against the records. If that doesn't find exactly one client, it asks for the phone number on the account (spoken or typed on the keypad), or, if they don't know it, their last name and their cat's name. A name alone never finds a record, and Ava never says whether someone is or isn't a client. Typed phone numbers are read back for the caller to confirm.

**Someone calling for another person's cat** (family member, neighbour, pet sitter): Ava helps if the owner's phone number, or last name and the cat's name, match. It asks the caller's name and how they're related and puts both in the message. It reads nothing from the records to them.

**Which cat, and why they're calling.** Each call type has its own questions (section 4). Ava asks one question at a time, in order, and skips anything already answered.

**Callback number.** For callers not on file, Ava reads the callback number back and won't record the message or request until the caller says it's right. The number is read back once: if Ava already read it back in its own words, it isn't asked again. For clients on file, staff use the number in the record.

## 4. How Ava sorts calls

If a caller has more than one reason, Ava handles each in turn. When more than one type fits, it uses the one listed first below.

### A cat has died, or end-of-life care
*Used when* the cat has died, or the caller asks about euthanasia, end-of-life care, cremation or ashes.
**Asks:** "May I ask your cat's name?" (gently, once), then "How can we help you today?" It listens for aftercare, ashes, a euthanasia appointment, stopping reminders, or just letting the clinic know. No symptom questions.
**Outcome:** a message to the front desk (to the medical team for a euthanasia request), including "please stop reminders for [cat's name]" if the cat has died. Routine, except a euthanasia request for a cat that is suffering now, which is same-day (transferred while open). *The script marks this wording for clinic review.*

### Sick or injured cat
*Used when* the cat is ill, hurt, acting differently, or the caller is worried about a symptom.
**Asks, in order:**
1. "Which cat are we talking about?"
2. "What's going on with them?"
3. "When did this start?" (and is it better, worse or the same)
4. "Are they eating and drinking normally?" (not eating 24 hours or more is same-day; a kitten, sooner)
5. "Any changes in the litter box, like straining, going more often, peeing outside the box, or blood in the urine?"
6. "Any vomiting or diarrhea? If so, how many times?" (and any blood)
7. "How is their energy compared to normal?"
8. "Is there any chance they got into something, like lilies, medication, flea products, or string?"

**Outcome:** Ava sets the urgency from the triage lists:
- **Emergency:** see section 5.
- **Same-day while open (not at lunch):** as soon as an answer makes it same-day, Ava asks the toxin question (if not yet asked), says *"Since [cat's name] should be seen today, I'll connect you with our team now so they can find a time. One moment."* and transfers. Same-day problems can never be booked by Ava.
- **Same-day during the lunch break:** an urgent message; the caller is told the team will call back "after lunch, once we're back at 1 PM", and to call back if the cat gets worse. Ava does not send them to an emergency hospital at lunch.
- **Same-day while closed** (or the transfer didn't go through): an urgent message; the caller is told the team will call back as soon as possible and to go to an emergency hospital (listed on the clinic's website) if the cat gets worse.
- **Routine:** an appointment request with preferred times (or a requested time, see "Booking" below).

**Triage lists as written in the script:**
- *Emergency:* trouble breathing, open-mouth breathing or panting, choking, blue or pale gums; collapse, unresponsive or can't stand; seizure; hit by a car, fall from a height or other major trauma; bleeding that won't stop; straining in the litter box with little or no urine (especially males); sudden back-leg weakness or paralysis; known or suspected poisoning (any part of a lily, dog flea or tick products, Tylenol or other human medicines, antifreeze, rat poison, essential oils); swallowed string, thread, yarn, ribbon or tinsel; vomiting or diarrhea with blood, or vomiting many times in a few hours; difficult birth; heat stroke.
- *Same-day:* not eating 24 hours or more (kitten: half a day); vomiting or diarrhea a few times without blood but alert; limping without bearing weight; eye injury, squinting or red painful eye; facial swelling or hives with normal breathing; peeing outside the box, going more often, or blood in the urine while still passing urine; hiding and not themselves for more than a day.
- *Routine:* mild ongoing itching or skin issues; occasional hairballs in an otherwise normal cat; a lump that hasn't changed quickly; mild limping that is improving; wellness, vaccines, dental, rechecks.

If something falls between two levels, Ava must choose the more urgent one, and once urgency is raised on a call it can't be lowered.

### Cancel or reschedule an appointment (added)
*Used when* the caller wants to cancel, move or change an appointment that is already booked.
**Asks:** only which cat. Ava never reads out or confirms the appointment's date or time; the caller says which one they mean.
**Outcome:** a person handles every change. While open, Ava says *"Okay, I'll connect you with a member of our team now. One moment."* and transfers the call. At lunch, after hours, on holidays, or if nobody answers the transfer and the caller would rather not try again, Ava takes a message to the front desk with the cat, which appointment, cancel or move, and any days and times that would work instead, and says the team will call back. Ava never cancels or moves anything itself and doesn't offer new times on these calls.

### Routine appointment
*Used for* wellness exams, vaccines, dental, rechecks, surgery consults, or any visit that isn't for a new problem.
**Asks:** which cat, what kind of visit, "Have you been to our clinic before?" (skipped if on file), and what days and times work.
**Outcome:** a request staff confirm by phone or text. Ava says *"I've passed that request to our team, and they'll call or text you to confirm a time."*

**Booking (requesting a specific time).** For clients on file and their own cats only, Ava can offer up to 3 open times (at least 2 hours away, within the next 10 days) for four visit types: wellness exam and vaccines, recheck, a sick visit for a mild stable problem, and a dental consultation. If nothing is open on the days or times the caller asked for, Ava says so and offers the nearest open times instead. Ava looks up times at most twice before answering, so the caller isn't left waiting in silence. The chosen time is sent as a request that staff must approve; Ava always says it is requested, not confirmed. One request per cat per call. Ava never offers times for surgery, euthanasia, new client visits, boarding or grooming. *Note: the visit types aren't linked to NectarVet yet, so with live records this would currently fall back to a message.*

**New clients** are told someone will call to register them and confirm the appointment, that there is a one-time registration fee and the appointment is prepaid, and that the appointment charge is refunded only if they cancel more than 48 hours ahead (the registration fee isn't refundable). No amounts are quoted (none are filled in) and Ava never takes card details.

### Prescription refill
*Used when* the caller needs more of a medication or prescription food.
**Asks:** which cat, and the medication or food and strength.
**Outcome:** Ava explains refills need 48 hours' notice and the team will contact them if the cat needs a visit first, then takes a message. Ava does not check whether the cat was seen in the last 12 months.

### General question
*Used for* hours, directions, services, records requests or anything else.
**Outcome:** Ava answers only from the clinic information (hours, address, services, policies). For records, billing or anything it doesn't know, it takes a message.

## 5. Transfers to a person

Ava hands the call to the front desk (one phone extension or ring group, set in the settings) when:
- **an emergency** is detected while open, **including during the lunch break**. Ava says: *"That sounds like it could be an emergency. I'm connecting you with our team right now, please stay on the line."*
- **a same-day problem** is identified while open (not at lunch);
- **the caller asks for a person** while open (not at lunch);
- **the caller wants to cancel or reschedule** an appointment while open (not at lunch);
- **Ava can't help** or has a technical problem while open (not at lunch).

**Lunch break (12:00 to 1:00 PM on days the clinic is open then).** Staff don't answer the phone at lunch, so only emergencies are transferred. Weekends and holidays are closed all day, so they have no lunch break. At lunch:
- A caller who asks for a person hears: *"Our team is on their lunch break right now, but I can take a message, and they'll call you back after lunch, once we're back at 1 PM."*
- A same-day problem becomes an urgent message with the same "after lunch" callback.
- If Ava itself has a technical problem, it apologises, says the team is at lunch, and takes a voicemail-style message, asking the caller to say if it's urgent. It does not send them to an emergency hospital.

**When the clinic is closed (after hours or on a holiday), Ava never transfers.** If a caller asks for a person it says: *"Our team has gone home for the day, but I can take a message, and they'll call you back after we open [next opening time]."*

**How a transfer works (changed).** Ava rings the front desk itself while the caller hears ringing, and hands the caller over only once someone picks up. It lets the front desk ring for about 24 seconds (about four rings). If nobody answers in that time, or the line is busy, the caller is still with Ava, never left ringing an empty desk.

**Knowing which caller it is.** While the front desk rings, the phone shows the caller's name (or number if they aren't on file) and the urgency, for example "Ava: Dana Morales, same day". Whoever picks up first hears one short line from Ava before the caller is connected, for example *"Hi, it's Ava with a transfer: Dana Morales, same day. Miso vomiting since this morning. Connecting you now."* For an emergency it says *"This is an emergency"*. The portal's Live page also highlights the call that is being transferred.

**If nobody picks up:**
- *Emergency during the lunch break:* Ava says *"I'm sorry, I couldn't reach our team right now. I'll take an urgent message, and they'll call you back as soon as possible."* It then takes the message (marked as an emergency, to the medical team, with the cat's name, what is happening and a confirmed callback number) and ends the call. It does not send the caller to an emergency hospital at lunch. If alerts are switched on, an emergency alert goes out.
- *Emergency* (open hours outside lunch): *"I'm sorry, I couldn't reach our team. Please take your cat to an emergency animal hospital right away. Our website has a list of the ones near us, at cozy cats dot vet slash emergencies. Again, that's cozy cats dot vet slash emergencies."* This sends the caller to an emergency hospital even though the clinic is open. Ava doesn't repeat it unless asked; once the caller says they're going, Ava says a short goodbye and ends the call so they can leave.
- *Anything else:* Ava says the team didn't pick up and offers two choices: leave a message for a callback, or try the team again. The caller can ask to try again as many times as they like; each try rings the front desk again. A same-day problem stays same-day either way (an urgent message if they choose one).

## 6. Messages

Messages replace voicemail. Each holds the cat's name, what the caller needs in their own words, the urgency, and the callback number (and whether the caller confirmed it). Callers can also leave a voicemail-style message: Ava says *"Go ahead, I'm listening. When you're finished, just say "that's all" or press pound."* Their exact words **and a recording of their voice** are attached (up to 3 minutes).

**Where they go:**
- A staff **inbox web page**, sorted into three mailboxes: **Front desk** (appointments, hours, general, and anything that fits nowhere else; also all appointment requests), **Medical team** (health questions, results, medications and refills, follow-ups) and **Billing and records**. Urgent items show first. These mailbox names are placeholders.
- A **note on the client's record** in NectarVet for every call (needs one more setting before it works with live records).
- Optional **Google Chat alerts** for emergency and same-day items, with separate spaces for open hours and after hours. **These are not switched on yet.**

**Promised callback times:** "as soon as they can during office hours" when open; "after lunch, once we're back at 1 PM" during the lunch break; "after we open [next opening time]" when closed (the next opening time skips holidays). Nothing else is promised. Alerts for calls during lunch go to the open-hours space.

**Nothing is lost on a hang-up:** a half-left message, or anything a caller said (4 words or more) before hanging up, still goes to the inbox. If the caller goes silent, Ava asks "Are you still there?" after 10 seconds and hangs up 8 seconds later. Calls are wrapped up at 10 minutes and ended at 15.

## 7. What Ava will and won't say or decide

Rules the script gives Ava as non-negotiable (quoted):
- "Never diagnose, never say a pet is fine, and never recommend a medication or dose. You collect information so the veterinary team can decide."
- "Do not promise an appointment time. Take the request; the team will call back to confirm."
- "Never read out details from the records: birth dates, notes or alerts, visit history, appointment dates or times, or anyone's name or number other than the caller's own. Never say whether someone is or isn't a client."
- "State only facts that are in the clinic information, the call context, or a tool result. If you don't know something (prices, availability, medical questions, policies not listed), say so and offer to take a message. Never guess."
- "In notes, messages and summaries, use the caller's own words for symptoms. Don't add interpretations or diagnoses."
- "If anything sounds like an emergency, stop asking routine questions and follow the emergency flow."
- Cats only: "If a caller asks about a dog or any other animal, kindly explain that we only see cats and suggest they contact a general veterinary practice. Don't take appointment or refill requests for other animals. If it sounds like an emergency, give the emergency referral."

So Ava **won't** quote prices (none are in its information), discuss test results, change or advise on medication, or tell callers when an appointment is. Callers with language difficulties get short, simple sentences, then a transfer (open) or a message.

**Built-in safety net:** besides Ava's own judgement, a fixed list of emergency phrases (for example "can't breathe", "collapsed", "seizure", "hit by a car", "not peeing", "threw up blood", "ate … lily", "dog flea", "gave her a Tylenol", "swallowed string") is checked on every sentence the caller says, including during voicemail-style messages. A match triggers the emergency response immediately, in fixed words. Mentions of the past in the same part of a sentence ("he had a seizure two years ago") don't count, and neither does a "no" in front of the key word: "he's thrown up three times, no blood" is not treated as bloody vomiting (it was, until December 2026; Ava's own question asks about blood, so this answer is common). **The script marks this phrase list "VET SIGN-OFF NEEDED".**

**Review after each call (if the clinic turns it on):** about a minute after a call ends, it is checked for mistakes, partly by fixed rules (for example, Ava said a message was passed on but none was recorded, or a same-day problem was left with nothing done) and partly by a second AI reading the transcript against the rules and triage lists in this guide. Calls with a problem are marked "Needs review" in the staff portal, with the reason. Staff can also mark any call as handled wrong on its page (with the urgency it should have had); marked calls are turned into new test calls, with personal details removed and checked by a person.

**Optional second check (if the clinic turns it on):** every sentence the caller says can also be scored by a separate decision model (Cloudflare's Clef) against the emergency list in section 4. It answers in about a fifth of a second, usually before Ava starts replying. If it judges the call an emergency, Ava's reply is replaced by the same emergency response. When its own urgency answer says "same day", it has to be very sure (95%) before it can trigger the emergency response: in a test call, "he's been throwing up since this morning" was sent to the emergency line before this rule. When it says "routine", it has to be almost certain (99%): a general question about whether lilies are poisonous was once transferred as an emergency. Goodbye lines such as "No, that's all, thank you" aren't checked at all, after one triggered the emergency line at the end of a call; a plain "yes" or "no" is still checked, since it can answer a question like "Is he able to pee?". In a 58-sentence test it caught 23 of 25 emergencies with no false alarms. Anything neither check catches depends on Ava's judgement using the triage lists.

If Ava's service fails or declines a request, fixed lines take over: transfer while open; while closed, the emergency website (for urgent care) plus a voicemail-style message; at lunch, a voicemail-style message only.

## 8. After hours, holidays and lunch

Open or closed is decided from the weekly hours (Eastern time): **Monday to Friday 8 AM to 5:30 PM, Saturday and Sunday closed**, plus the holiday list and the lunch break.

**Holidays (added).** The clinic is treated as closed all day on **Christmas Day (December 25)** and **New Year's Day (January 1)**, every year. A holiday is handled exactly like after hours. The list is in the call script: a date like "12-25" repeats every year, and a full date like "2026-11-26" (e.g. Thanksgiving) applies to that year only. When Ava tells callers when the clinic next opens, it skips holidays. For example, on the evening of Thursday 24 December 2026 it says "after we open on Monday at 8 AM", because Friday the 25th is a holiday and the weekend is closed.

When closed (after hours or on a holiday):
- **Emergency:** Ava says *"That sounds like it could be an emergency, and we're closed right now. Please take your cat to an emergency animal hospital right away. Our website has a list of the ones near us, at cozy cats dot vet slash emergencies. Again, that's cozy cats dot vet slash emergencies. Would you like me to repeat that?"* It stays on the line for anything else.
- **Same-day:** an urgent message; callback after the clinic next opens.
- **Everything else** (including cancellations and reschedules): messages and appointment requests as normal; no transfers.

**Lunch break (added): 12:00 to 1:00 PM**, on days the clinic is open (Monday to Friday, not holidays). The clinic counts as open for emergencies, which are transferred as usual. If nobody answers, the caller leaves an urgent message; Ava never sends anyone to an emergency hospital at lunch. Everything else becomes a message with a callback "after lunch, once we're back at 1 PM" (see section 5). The times and wording are editable in the call script.

**How calls reach Ava** is set in the phone system, not in Ava: it is designed to take calls the front desk passes to it. Who routes calls to it after hours and at lunch needs to be decided and tested.

## 9. Call flow

```mermaid
flowchart TD
    A[Call passed to Ava] --> B{Caller ID matches a client?}
    B -- Yes --> G1[Greet by first name]
    B -- No --> G2[General greeting, then ask phone number or last name and cat's name]
    G1 --> T[Ask reason for call]
    G2 --> T
    T --> RF{Emergency phrase or emergency check, at any point?}
    RF -- Yes --> EM
    RF -- No --> S{Type of call}
    S --> P[Cat died / end of life]
    S --> SK[Sick or injured: 8 questions, set urgency]
    S --> CH[Cancel or reschedule]
    S --> AP[Routine appointment]
    S --> RX[Refill]
    S --> GQ[General question]
    SK -- Emergency --> EM{Clinic open?}
    SK -- Same-day --> SD{Clinic open?}
    SK -- Routine --> REQ
    EM -- Open or lunch --> TR1[Transfer to front desk]
    EM -- Closed or holiday --> ER[Read the emergency website twice]
    TR1 -- Nobody answers, outside lunch --> ER
    TR1 -- Nobody answers, at lunch --> MSGE[Urgent emergency message, no hospital referral]
    SD -- Open --> TR2[Transfer to front desk]
    SD -- Lunch --> MSGL[Urgent message, callback after lunch]
    SD -- Closed or holiday --> MSGU[Urgent message, callback after opening]
    TR2 -- Nobody answers in about 24 s --> RT{Caller: message or try again?}
    RT -- Try again --> TR2
    RT -- Message --> MSGU
    CH --> CHO{Clinic open, not lunch?}
    CHO -- Yes --> TR3[Transfer to front desk]
    CHO -- No --> MSG
    TR3 -- Nobody answers in about 24 s --> RT3{Caller: message or try again?}
    RT3 -- Try again --> TR3
    RT3 -- Message --> MSG
    TR3 -- Answered --> STAFF
    AP --> REQ[Appointment request or requested time, staff confirm]
    P --> MSG[Message to inbox]
    RX --> MSG
    GQ --> ANS[Answer from clinic info or take message]
    ANS --> MSG
    REQ --> END[Anything else? Goodbye]
    MSG --> END
    MSGU --> END
    MSGL --> END
    ER --> END
    MSGE --> END
    TR1 -- Answered --> STAFF[Staff take over]
    TR2 -- Answered --> STAFF
```

## 10. Decisions for you to approve

1. **Emergency list** in the triage section (section 4), including whether heat stroke, difficult birth and "vomiting many times" are worded the way you want.
2. **The fixed emergency phrase list** (marked "VET SIGN-OFF NEEDED" in the script), and the example misses listed below.
3. **What counts as same-day vs routine**, especially "not eating 24 hours" (kitten: half a day) and urinary changes.
4. **Toxin and string wording** in the toxin question, and the advice "don't pull on anything hanging from the mouth or rear".
5. **The emergency referral:** callers are sent to the list of emergency hospitals at cozycats.vet/emergencies, spoken as "cozy cats dot vet slash emergencies". Is that page kept up to date, is the wording right, and should Ava name one hospital instead (or as well) once you've checked the current voicemail?
6. **Emergency when nobody answers:** outside lunch, the caller is sent to the emergency hospitals on the website; at lunch, they leave an urgent message instead (your rule: no emergency-hospital referral at lunch). Is that right, or should Ava try another extension or phone first?
7. **Same-day after hours:** is a callback after opening acceptable (from Friday 5:30 PM this means Monday 8 AM), or should these callers be referred to the emergency hospital or an on-call person?
8. **Which extension or ring group transfers go to**, and whether someone reliably answers within about 24 seconds, including emergency transfers during lunch.
9. **Holidays (added):** Christmas Day (December 25) and New Year's Day (January 1) are now closed all day, every year, handled like after hours. Please confirm these and add any others (e.g. Thanksgiving, July 4th, Memorial Day, Labor Day, or days the clinic closes early).
10. **Lunch break (added):** 12:00 to 1:00 PM on weekdays. Emergencies still transfer; same-day problems and requests for a person become messages with a callback "after lunch, once we're back at 1 PM". Please confirm the times, that emergencies should ring through at lunch (and that someone will answer), the wording, and whether same-day callers should be transferred at lunch rather than wait.
11. **Booking rules:** the four bookable visit types, the 2-hour minimum notice, 10-day window, 3 options, and the "never book" list.
12. **New-client wording:** registration fee, prepayment, and the 48-hour refund rule, and whether to quote amounts.
13. **Cancellation policy:** the script says 24 hours' notice in one place and 48 hours in the new-client wording. Which is right?
14. **Refill policy:** 48 hours' notice and a visit within 12 months. Ava does not check the 12 months; staff must.
15. **Mailboxes and who reads them:** Front desk, Medical team, Billing and records, and who checks the inbox and how often (including weekends, holidays, and straight after lunch).
16. **Callback promises:** "as soon as they can during office hours" / "after lunch, once we're back at 1 PM" / "after we open …".
17. **Alerts:** who should receive emergency and same-day alerts during open hours (including lunch) and after hours (currently off).
18. **Identity checks:** is phone number, or last name plus cat's name, enough before Ava takes requests? Is the rule for family members and pet sitters acceptable?
19. **AI and recording disclosure:** the greeting says Ava is automated but doesn't mention transcripts or recorded messages. Maryland generally requires everyone's consent to record a call; please check with your advisor what callers must be told.
20. **How long call records and recordings are kept** (currently forever).
21. **End-of-life wording**, what to offer (cremation, ashes, stopping reminders), and the sympathy line.
22. **Cats-only handling:** wording for other animals, and that emergencies for other animals get the emergency referral.
23. **Clinic details:** name, phone, address and hours are the real ones (Monday to Friday 8 to 5:30, lunch 12 to 1, weekends closed). Emergencies are referred to the website list (cozycats.vet/emergencies). Services are still sample values.
24. **Test calls:** 61 scripted calls (emergencies, calm answers, same-day problems at every time of day, routine visits, messages, end of life, cats only) are replayed through Ava after significant changes, each with the outcome we think is right (for example: "vomiting twice, no blood, still playing" must never be treated as an emergency; a same-day problem at lunch becomes a message, not a transfer). Please read the list in the call script's test file (`config/scenarios.yaml`) and say where the expected outcome is wrong.

### Items that look clinically risky

1. **Emergencies described in unexpected words.** An earlier version of the fixed phrase list missed "he's not peeing", "he keeps trying to pee but nothing", "he's crying in the litter box", "she threw up blood", "she's been vomiting all day", "she's in labor and a kitten is stuck", "she's bleeding from her paw and it won't stop", "he isn't breathing right", "she licked the dog's Frontline" and "she had a fit". All of these now match. A review before go-live (December 2026) found "he's no longer breathing", "he doesn't seem to be breathing", "I don't think he's breathing", "she's not able to stand", "he's not responding", "she's not conscious" and "he's not waking up" missing; these now match too ("not responding to the antibiotics" does not). "He fell off the counter" is deliberately not on the list (a short fall); please say if it should be. Wordings nobody thought of can still slip past the list, which is what the optional second check is for. Please review the broadened list.
2. **Difficult birth, heat stroke and bloody vomiting** are on the emergency triage list but have no fixed phrase at all.
3. **Speech recognition errors**: if the caller's words are misheard, both the phrase list and Ava can miss them.
4. **Reassurance by tone**: Ava is told to be "warm and calm" and never to say a pet is fine, but a softened reply ("that sounds mild") is possible and could delay care.
5. **Toxin exposure without clear ingestion** ("we have lilies and she was near them") isn't caught by the fixed list; and in a sick-cat call the toxin question comes last unless the call turns same-day first.
6. **No path when staff are busy:** during open hours, an emergency transfer nobody answers within about 24 seconds sends the caller to the emergency hospital; when a same-day transfer isn't answered, the caller can try again or leave a message, which has no set callback time.
7. **Same-day callers at lunch wait for a callback:** a caller at 12:05 with a cat that hasn't eaten for a day, or is peeing outside the box, is told the team will call back after 1 PM: nearly an hour with no one at the clinic aware of it unless someone checks the inbox or alerts are on. If the cat worsens in that hour, it only becomes an emergency transfer if the caller calls back.
8. **Emergency transfers at lunch** depend on someone answering the phone during lunch. If nobody does within about 24 seconds, the caller leaves an urgent message and is not referred to an emergency hospital, so a cat in real danger waits for a callback unless someone sees the message or the alert at once.
9. **Holidays not on the list are treated as normal days:** only Christmas Day and New Year's Day are listed, so on any other day the clinic closes, Ava tries to transfer callers to an empty clinic before giving the referral or taking a message.
10. **Same-day problems after hours and on holidays wait until opening** unless the caller decides to go to the emergency hospital themselves.
11. **After-hours emergencies are referral only:** no on-call vet, and alerts are off, so nobody at the clinic learns about the call until someone reads the inbox.
12. **Cats-only handling:** refill or message requests for other animals aren't blocked by the system (only by Ava's instructions); a cat whose species is missing from the record, or a misheard species, may be treated as a cat.
13. **Silence ends calls:** a caller who puts the phone down to tend a collapsing cat is hung up on after about 18 seconds (what they said is kept in the inbox).
14. **When Ava detects an emergency itself after hours** (rather than through the fixed phrase list), it gives the referral in its own words, so the website may not be read out twice as in the fixed wording. It is told never to name a hospital or give a phone number for one.
