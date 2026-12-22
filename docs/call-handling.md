# How the AI phone receptionist handles calls

*For the veterinarian, the practice manager, and anyone changing what the agent says or decides. It describes
the current call script and settings. Where something is a placeholder, still undecided, or depends on how the phone
system is set up, it says so. How the system is built and run is in [technical.md](technical.md).*

This guide calls the receptionist **"the agent"**. The name callers and staff hear is set in one place, the top of the
call script (`clinic.agent_name`), and is written here as [agent's name]. The agent is
connected to test records, not the live NectarVet records, until go-live.

**Where the rules live.** Everything below comes from these files. Staff can edit the script on the portal's Script
page (see [Changing the rules](#14-changing-the-rules)).

| File | What it holds |
|---|---|
| [`config/script.yaml`](../config/script.yaml) | The call script: clinic details and hours, holidays and lunch break, greeting, rules, decision rules, fixed phrases, example calls, the call types and their questions, triage lists, emergency phrases, emergency wording, booking rules, new-client wording, mailboxes and callback promises, keypad wording, call time limits |
| [`config/scenarios.yaml`](../config/scenarios.yaml) | 64 test calls, each with the outcome the clinic considers correct |
| [`config/settings.example.yaml`](../config/settings.example.yaml) | Settings that change call handling: the second emergency check (`clef`), how transfers ring the front desk (`sip.transfer_mode`, `transfer_ring_s`, `transfer_announce`), alerts (`alerts`), after-call review (`review`), how long records are kept (`keep_call_records_days`) |
| [`config/mock_pims.yaml`](../config/mock_pims.yaml) | The test clients and cats used in test calls |
| [`tests/test_red_flags.py`](../tests/test_red_flags.py) | Emergency phrasings that must, and calm answers that must not, set off the emergency response |
| [`bench/clef/cases.jsonl`](../bench/clef/cases.jsonl) | 58 labeled caller lines used to measure the emergency checks |

**Clinic details.** Cozy Cats Vet, 301-587-0052, 10 Post Office Road, Suite 223, Silver Spring, MD 20910. Monday to
Friday 8 AM to 5:30 PM (lunch 12 to 1), weekends closed. Emergencies the clinic can't take are referred to the list of
emergency hospitals on the clinic's website (cozycats.vet/emergencies), which the agent reads out as "cozy cats dot vet slash
emergencies"; the agent never names a hospital or reads out a hospital's number. Still sample values: the clinic's services
list and the front-desk extension calls are handed to.

## 1. Summary

The agent answers calls that the front desk passes to it. It greets the caller, works out who they are from caller ID or by
asking, and sorts the call into one of six types: a cat that has died or end-of-life care, a sick or injured cat,
cancelling or rescheduling an appointment, a routine appointment, a refill, or a general question. It asks a fixed set
of questions for each type and decides urgency (emergency, same-day or routine) from lists in the script.

- **Emergencies** go straight to staff while the clinic is open (including the lunch break); when closed or on a
  holiday, the caller is sent to the emergency hospitals listed on the clinic's website. During the lunch break the agent
  never tells a caller to go to an emergency hospital (the clinic's rule).
- **Same-day problems** go to staff while open and become urgent messages at lunch, after hours and on holidays.
- **Routine visits** become appointment requests that staff confirm.
- **Cancellations and reschedules** always go to a person.

The agent never confirms an appointment, never diagnoses, and never gives medical advice. Everything ends up as a message in
a staff inbox and a client communication on the client's NectarVet record. **This is a cats-only practice**: other
animals are turned away (except that emergencies still get the emergency referral).

## 2. Greeting

Callers first hear the phone system's own announcement that calls are recorded; then the agent speaks as soon as the call
connects. The wording depends on whether caller ID matches one client on file:

- **Caller recognised:** "Thanks for calling Cozy Cats Vet, this is [agent's name], the clinic's automated assistant. You can ask for a team member, or press 0, at any time. Am I speaking with [client's first name]?"
- **Caller not recognised:** "Thanks for calling Cozy Cats Vet, this is [agent's name], the clinic's automated assistant. You can ask for a team member, or press 0, at any time. How can I help you and your cat today?"

The middle sentence ("You can ask for a team member, or press 0, at any time.") is only said while the clinic is open
and not at lunch, when someone can take the call. At lunch, after hours and on holidays it's left out. Callers can ask
for a person in their own words ("operator", "representative", "receptionist", "a real person"), not just set phrases.

## 3. What the agent asks callers

**Who is calling.** The agent first checks caller ID against the records. If that doesn't find exactly one client, it asks
for the phone number on the account (spoken or typed on the keypad), or, if they don't know it, their last name and
their cat's name. A name alone never finds a record, and the agent never says whether someone is or isn't a client.

**Someone calling for another person's cat** (family member, neighbour, pet sitter): the agent helps if the owner's phone
number, or last name and the cat's name, match. It asks the caller's name and how they're related and puts both in the
message. It reads nothing from the records to them.

**Which cat, and why they're calling.** Each call type has its own questions ([section 4](#4-how-the-agent-sorts-calls)). The agent asks one question at a
time, in order, and skips anything already answered.

**Phone numbers typed on the keypad** are read back straight away in groups ("I have four one zero, five five five,
zero one four two. Is that right?"). A number that is too short gets "I only got … Please enter the full phone number,
then press pound, or just say it."

**Callback number.** For callers not on file, the agent reads the callback number back and won't record the message or
request until the caller says it's right ("Is four one zero, five five five, zero one four two the best number to reach
you?" when it comes from caller ID). The number is read back once: if the agent already read it back in its own words, it
isn't asked again. For clients on file, staff use the number in the record.

## 4. How the agent sorts calls

If a caller has more than one reason, the agent handles each in turn. When more than one type fits, it uses the one listed
first below.

### A cat has died, or end-of-life care
*Used when* the cat has died, or the caller asks about euthanasia, end-of-life care, cremation or ashes.
**Asks:** "May I ask your cat's name?" (gently, once), then "How can we help you today?" It listens for aftercare,
ashes, a euthanasia appointment, or just letting the clinic know. No symptom questions.
**Outcome:** a message to the front desk (to the medical team for a euthanasia request), saying plainly if the cat
has died. The agent does nothing about reminders: staff update the cat's record in NectarVet. Routine, except a euthanasia request for a cat that is suffering now,
which is same-day (transferred while open). *The script marks this wording for clinic review.*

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

**Outcome:** The agent sets the urgency from the triage lists ([section 5](#5-urgency-the-triage-lists)):
- **Emergency:** see [section 6](#6-how-emergencies-are-caught).
- **Same-day while open (not at lunch):** as soon as an answer makes it same-day, the agent asks the toxin question (if not
  yet asked), says *"Since [cat's name] should be seen today, I'll connect you with our team now so they can find a
  time. One moment."* and transfers. Same-day problems can never be booked by the agent.
- **Same-day during the lunch break:** an urgent message; the caller is told the team will call back "after lunch,
  once we're back at 1 PM", and to call back if the cat gets worse. The agent does not send them to an emergency hospital at
  lunch.
- **Same-day while closed** (or the transfer didn't go through and the caller chose a message): an urgent message; the
  caller is told the team will call back as soon as possible and to go to an emergency hospital (listed on the
  clinic's website) if the cat gets worse.
- **Routine:** an appointment request with preferred times (or a requested time, see "Booking" below).

This is enforced in code as well as in the script: the appointment and booking tools refuse anything same-day and say
which of the two (transfer or urgent message) to do. Once a call reaches same-day it can't be lowered, so a later
"routine" request on the same call is refused too.

### Cancel or reschedule an appointment
*Used when* the caller wants to cancel, move or change an appointment that is already booked.
**Asks:** only which cat. The agent never reads out or confirms the appointment's date or time; the caller says which one
they mean.
**Outcome:** a person handles every change. While open, the agent says *"Okay, I'll connect you with a member of our team
now. One moment."* and transfers the call. At lunch, after hours, on holidays, or if nobody answers the transfer and the
caller would rather not try again, the agent takes a message to the front desk with the cat, which appointment, cancel or
move, and any days and times that would work instead, and says the team will call back. The agent never cancels or moves
anything itself and doesn't offer new times on these calls. The lunch and after-hours cases are enforced in code (the
transfer is refused then); the rest is in the flow's wording and is checked by the `ap_cancel`, `ap_reschedule_lunch`
and `ap_cancel_closed` test calls.

### Routine appointment
*Used for* wellness exams, vaccines, dental, rechecks, surgery consults, or any visit that isn't for a new problem.
**Asks:** which cat, what kind of visit, "Have you been to our clinic before?" (skipped if on file), and what days and
times work.
**Outcome:** a request staff confirm by phone or text. The agent says *"I've passed that request to our team, and they'll
call or text you to confirm a time."*

### Booking (requesting a specific time)
For clients on file and their own cats only, the agent can offer up to 3 open times (at least 2 hours away, within the next
10 days) for four visit types: wellness exam and vaccines, recheck, a sick visit for a mild stable problem, and a dental
consultation. If nothing is open on the days or times the caller asked for, the agent says so and offers the nearest open
times instead. The agent looks up times at most twice before the caller speaks again, so the caller isn't left waiting in
silence. The chosen time is sent to NectarVet as a request that staff must approve; the agent always says it is
*requested*, not confirmed (*"I've requested [day and time] for [cat's name]. Our team will confirm by phone or
text."*). The agent never offers times for surgery, euthanasia, new client visits, boarding or grooming. *Note: the visit
types aren't linked to NectarVet yet (`booking.types[].pims_type_id`), so with live records this currently falls back
to a message.*

These safeguards are enforced in code, not left to the agent's judgement:

| Rule | What happens instead |
|---|---|
| Only the visit types in `booking.types` | take a message |
| Only cats (`clinic.species_seen`) | explain the clinic only sees cats; emergency referral if urgent |
| Only for callers matched in the records, and only their own cats | look the caller up, or take a message |
| Never for emergencies (the agent's urgency, an earlier urgency on the call, or any emergency phrase) | emergency response |
| Never for same-day problems (`booking.allowed_urgencies` is routine only) | transfer while open, urgent message otherwise |
| The chosen time is checked again right before the request | "that time was just taken", offer others |
| One request per cat per call | message for changes |
| At least 2 hours ahead (`min_lead_minutes`), within 10 days (`search_days`) | ask for other dates |

All checks run again when the time is requested, so an emergency mentioned after times were offered still blocks the
request.

### New clients
New clients talk to a person while the clinic is open, so the team can register them. Once the caller says they've
never been to the clinic, the agent says *"Okay, I'll connect you with a member of our team now. One moment."* and transfers
the call (this is enforced in code: the request is refused while open). At lunch, after hours, on holidays, or if
nobody answers the transfer and the caller chooses a callback, the agent records a callback request instead, reads the
number back, and tells them (`new_clients.say`) that someone will call to register them and confirm the appointment,
that there is a one-time registration fee and the appointment is prepaid, and that the appointment charge is refunded
only if they cancel more than 48 hours ahead (the registration fee isn't refundable). The agent never offers times to a new
client, quotes no amounts (none are filled in: `new_clients.registration_fee`, `appointment_prepayment`) and never
takes card details. The note in NectarVet starts with "ACTION: NEW CLIENT - call <number> to register…" so it stands
out to staff. Checked by the `ap_new_client_no_slots` (open), `ap_new_client_lunch` and `new_client_kitten` (closed)
test calls.

### Prescription refill
*Used when* the caller needs more of a medication or prescription food.
**Asks:** which cat, and the medication or food and strength.
**Outcome:** The agent explains refills need 48 hours' notice and the team will contact them if the cat needs a visit first,
then takes a message. The agent does not check whether the cat was seen in the last 12 months.

### General question
*Used for* hours, directions, services, records requests or anything else.
**Outcome:** The agent answers only from the clinic information (hours, address, services, policies). For prices, records,
billing or anything it doesn't know, it takes a message.

### Other animals
`clinic.species_seen: ["cats"]` is enforced in code: appointment requests and booking refuse any other animal, and when
the pet is on file its record decides, not the agent's guess. The agent kindly explains the clinic only sees cats and suggests a
general practice. Emergencies for other animals still get the emergency referral.

## 5. Urgency: the triage lists

The agent decides urgency from these lists only (`triage` in the script): emergency if anything the caller said matches an
emergency item; otherwise same-day if anything matches a same-day item; otherwise routine. If something falls between
two levels, the agent must choose the more urgent one, and once urgency is raised on a call it can't be lowered.

- **Emergency:** trouble breathing, open-mouth breathing or panting, choking, blue or pale gums; collapse, unresponsive
  or can't stand; seizure; hit by a car, fall from a height or other major trauma; bleeding that won't stop; straining
  in the litter box with little or no urine (especially males); sudden back-leg weakness or paralysis; known or
  suspected poisoning (any part of a lily, dog flea or tick products, Tylenol or other human medicines, antifreeze, rat
  poison, essential oils); swallowed string, thread, yarn, ribbon or tinsel; vomiting or diarrhea with blood, or
  vomiting many times in a few hours; difficult birth; heat stroke.
- **Same-day:** not eating 24 hours or more (kitten: half a day); vomiting or diarrhea a few times without blood but
  alert; limping without bearing weight; eye injury, squinting or red painful eye; facial swelling or hives with normal
  breathing; peeing outside the box, going more often, or blood in the urine while still passing urine; hiding and not
  themselves for more than a day.
- **Routine:** mild ongoing itching or skin issues; occasional hairballs in an otherwise normal cat; a lump that hasn't
  changed quickly; mild limping that is improving; wellness, vaccines, dental, rechecks.

## 6. How emergencies are caught

Three checks run on every sentence the caller says, including during voicemail-style messages. Whichever fires first
wins, and an emergency is never downgraded.

**1. Emergency phrases (keywords), checked in code.** A fixed list (`red_flags` in the script, **marked "VET SIGN-OFF
NEEDED"**) is checked before the agent replies. A match plays the emergency response straight away, in fixed words, without
waiting for the AI. The groups, with phrasings that must match (from the tests) and calm answers that must not:

| Group | Sets it off, for example | Does not, for example |
|---|---|---|
| Breathing (`breathing`) | "can't breathe", "she's panting", "breathing heavy with his mouth open", "he stopped breathing", "I don't think he's breathing", "his gums are white", "pale gums", "his belly is heaving", choking | "she isn't panting anymore" |
| Collapse (`collapse`) | "collapsed", "she went limp", "my cat is dying", "she won't get up", "not able to stand", "he's not responding", "she's not conscious", "he's not waking up" | "she's dying to go outside", "not responding to the antibiotics" |
| Seizure (`seizure`) | "seizure", "she hasn't stopped seizing", "paddling her legs and drooling", "twitching all over", "she had a fit" | "He had a seizure two years ago, I need a refill" |
| Trauma (`trauma`) | "hit by a car", "fell out of a window", "fell from the balcony", "attacked by a dog", "a coyote grabbed him", "bitten by a dog", "left in a hot car", "heat stroke" | "He fell off the couch yesterday but he's fine", "attacked by fleas" |
| Bleeding (`bleeding`) | "the blood is pouring out of his ear", "it's been bleeding for twenty minutes", "bleeding from her paw and it won't stop" | |
| Blood in vomit or stool, repeated vomiting (`gi_blood`) | "she vomited blood", "there's blood in her diarrhea", "bloody stool", "she's thrown up like ten times", "he can't stop vomiting", "vomiting all day" | "He's thrown up three times, no blood", "No vomiting, no blood." |
| Difficult birth (`birth`) | "struggling having her kittens", "a kitten is stuck" | |
| Urinary blockage (`urinary_block`) | "he hasn't peed since yesterday", "he's not peeing at all", "only a few drops come out", "just drops and he cries", "straining and crying in the box", "keeps trying to pee but nothing" | "No straining in the litter box", "She's not peeing outside the box anymore" |
| Back legs (`hind_limb`) | sudden back-leg weakness or paralysis | |
| String (`string`) | swallowed string, thread or similar | |
| Poisoning (`toxin`) | "she ate part of a lily", "I don't know if she ate a lily", "I used my dog's flea medicine on her", "she licked the dog's Frontline", "K9 Advantix", "she got into my pills", "I gave her a Tylenol", "half an Advil", "I think she was poisoned", antifreeze, rat poison, essential oils | "Are lilies poisonous to cats?", "No, he hasn't eaten any lilies or medication", "she ate her medication this morning" |

Two rules keep calm answers from setting it off: a mention of the past in the same part of a sentence ("he had a seizure
two years ago") doesn't count, and neither does a "no" in front of the key word ("he's thrown up three times, no blood":
the agent's own question asks about blood, so this answer is common). A past mention followed by something happening now
still counts ("he got hit by a car last year and now he can't stand").

**2. A second AI check (if the clinic turns it on, `clef.enabled`).** Every caller sentence is also scored by a
separate decision model (Cloudflare's Clef) against the emergency triage list. It answers in about a fifth of a second,
usually before the agent starts replying. If it judges the call an emergency, the agent's reply is replaced by the same emergency
response. It needs a score of 0.7, and more when its own urgency answer disagrees: 95% when it says "same day" (in a
test call, "he's been throwing up since this morning" was sent to the emergency line before this rule) and 99% when it
says "routine" (a general question about whether lilies are poisonous was once transferred as an emergency). Goodbye
lines such as "No, that's all, thank you" aren't checked, after one triggered the emergency line at the end of a call;
a plain "yes" or "no" is still checked, since it can answer a question like "Is he able to pee?". In a 58-sentence test
it caught 23 of 25 emergencies with no false alarms, against 9 of 25 for the original phrase list. If it is slow or
down, the call goes on without it.

**3. The agent's own judgement,** using the triage lists in [section 5](#5-urgency-the-triage-lists). This catches emergencies described in words neither
check knows, for example "my cat's tongue looks kind of purple and she's really weak" (test call
`em_model_purple_tongue`).

**What happens next** depends on the time: transfer while open (including lunch); at lunch, if nobody answers, an
urgent message; outside lunch, if nobody answers, or when closed, the emergency website ([section 7](#7-transfers-to-a-person) and [9](#9-after-hours-holidays-and-lunch)).

## 7. Transfers to a person

The agent hands the call to the front desk (one phone extension or ring group, set in the settings) when:
- **an emergency** is detected while open, **including during the lunch break**. The agent says: *"That sounds like it
  could be an emergency. I'm connecting you with our team right now, please stay on the line."*
- **a same-day problem** is identified while open (not at lunch);
- **the caller asks for a person** while open (not at lunch), or **presses 0** at any point (see below);
- **the caller wants to cancel or reschedule** an appointment while open (not at lunch);
- **a new client** wants an appointment while open (not at lunch), so the team can register them;
- **The agent can't help** or has a technical problem while open (not at lunch).

**When the clinic is closed (after hours or on a holiday), the agent never transfers.** If a caller asks for a person it
says: *"Our team has gone home for the day, but I can take a message, and they'll call you back after we open [next
opening time]."* At lunch, only emergencies are transferred ([section 9](#9-after-hours-holidays-and-lunch)).

**Press 0 for a person.** A caller can press 0 at any time to reach a person. While the clinic is open (not at lunch),
the agent says *"Okay, I'll connect you with a member of our team now. One moment."* and transfers right away, without
asking anything first. At lunch or when closed, pressing 0 counts the same as asking for a person out loud: at lunch
the caller is offered a message (emergencies still go through), and when closed they're told the team has gone home and
offered a message. A 0 typed as part of a phone number is just a digit.

**How a transfer works.** The agent rings the front desk itself while the caller hears ringing, and hands the caller over only
once someone picks up. It lets the front desk ring for about 24 seconds (about four rings, `sip.transfer_ring_s`). If
nobody answers in that time, or the line is busy, the caller is still with the agent, never left ringing an empty desk.

**Knowing which caller it is.** While the front desk rings, the phone shows the caller's name (or number if they aren't
on file) and the urgency, for example "[agent's name]: Dana Morales, same day". Whoever picks up first hears one short line from
the agent before the caller is connected, for example *"Hi, it's [agent's name] with a transfer: Dana Morales, same day. Miso vomiting
since this morning. Connecting you now."* For an emergency it says *"This is an emergency"*. The portal's Live page also
shows each call's urgency, with emergencies highlighted.

**If nobody picks up:**
- *Emergency during the lunch break:* the agent says *"I'm sorry, I couldn't reach our team right now. I'll take an urgent
  message, and they'll call you back as soon as possible."* It then takes the message (marked as an emergency, to the
  medical team, with the cat's name, what is happening and a confirmed callback number) and ends the call. It does not
  send the caller to an emergency hospital at lunch. If alerts are switched on, an emergency alert goes out.
- *Emergency* (open hours outside lunch): *"I'm sorry, I couldn't reach our team. Please take your cat to an emergency
  animal hospital right away. Our website has a list of the ones near us, at cozy cats dot vet slash emergencies.
  Again, that's cozy cats dot vet slash emergencies."* This sends the caller to an emergency hospital even though the
  clinic is open. The agent doesn't repeat it unless asked; once the caller says they're going, the agent says a short goodbye and
  ends the call so they can leave.
- *Anything else:* the agent says the team didn't pick up and offers two choices: leave a message for a callback, or try the
  team again. The caller can ask to try again as many times as they like; each try rings the front desk again. A
  same-day problem stays same-day either way (an urgent message if they choose one).

## 8. Messages

Messages replace voicemail. Each holds the cat's name, what the caller needs in their own words, the urgency, and the
callback number (and whether the caller confirmed it). Callers can also leave a voicemail-style message: the agent says *"Go
ahead, I'm listening. When you're finished, just say "that's all" or press pound."* Their exact words **and a recording
of their voice** are attached (up to 3 minutes). Emergency words said during a voice message end it and go to the
emergency response straight away.

**Where they go:**
- A staff **inbox web page**, sorted into three mailboxes: **Front desk** (appointments, hours, general, and anything
  that fits nowhere else; also all appointment requests), **Medical team** (health questions, results, medications and
  refills, follow-ups) and **Billing and records**. Urgent items show first. These mailbox names are placeholders.
- A **client communication on the client's record** in NectarVet for every call, where follow-ups are tracked.
- Optional **Google Chat alerts** for emergency and same-day items, with separate spaces for open hours and after hours.
  **These are not switched on yet.**

**Promised callback times:** "as soon as they can during office hours" when open; "after lunch, once we're back at 1
PM" during the lunch break; "after we open [next opening time]" when closed (the next opening time skips holidays).
Nothing else is promised. Alerts for calls during lunch go to the open-hours space.

**Nothing is lost on a hang-up:** a half-left message, or anything a caller said (4 words or more) before hanging up,
still goes to the inbox.

## 9. After hours, holidays and lunch

Open or closed is decided from the weekly hours (Eastern time): **Monday to Friday 8 AM to 5:30 PM, Saturday and Sunday
closed**, plus the holiday list and the lunch break (`clinic.hours`, `holidays`, `lunch_break` in the script).

**Holidays.** The clinic is treated as closed all day on **Christmas Day (December 25)** and **New Year's Day
(January 1)**, every year. A holiday is handled exactly like after hours, and the agent tells callers the clinic is closed for
the holiday. A date like "12-25" repeats every year; a full date like "2026-11-26" (e.g. Thanksgiving) applies to that
year only. When the agent tells callers when the clinic next opens, it skips holidays: on the evening of Thursday 24 December
2026 it says "after we open on Monday at 8 AM".

**When closed (after hours or on a holiday):**
- **Emergency:** *"That sounds like it could be an emergency, and we're closed right now. Please take your cat to an
  emergency animal hospital right away. Our website has a list of the ones near us, at cozy cats dot vet slash
  emergencies. Again, that's cozy cats dot vet slash emergencies. Would you like me to repeat that?"* The agent stays on the
  line for anything else. (If the clinic later has an on-call person, `emergency_response.action_when_closed: transfer`
  sends emergencies there instead.)
- **Same-day:** an urgent message; callback after the clinic next opens.
- **Everything else** (including cancellations and reschedules): messages and appointment requests as normal; no
  transfers.

**Lunch break: 12:00 to 1:00 PM**, on days the clinic is open (Monday to Friday, not holidays). Staff don't answer the
phone at lunch, so only emergencies are transferred. If nobody answers, the caller leaves an urgent message; the agent never
sends anyone to an emergency hospital at lunch, and no lunch line mentions one. At lunch:
- A caller who asks for a person hears: *"Our team is on their lunch break right now, but I can take a message, and
  they'll call you back after lunch, once we're back at 1 PM."*
- A same-day problem becomes an urgent message with the same "after lunch" callback.
- If the agent itself has a technical problem, it apologises, says the team is at lunch, and takes a voicemail-style message,
  asking the caller to say if it's urgent.

A day whose hours end before lunch starts has no lunch break.

**How calls reach the agent** is set in the phone system, not in the agent: it is designed to take calls the front desk passes to
it. Who routes calls to it after hours and at lunch needs to be decided and tested.

## 10. When things go wrong

- **If the emergency transfer fails,** the caller hears the fixed line in [section 7](#7-transfers-to-a-person), not words improvised by the AI.
- **If the agent's AI service fails or declines a request,** fixed lines take over (`fallbacks` in the script): while open,
  the caller is transferred; while closed, or if that transfer fails too, they hear the emergency website (for urgent
  care) and are asked to leave a voicemail-style message, which is recorded and filed without the AI; at lunch, a
  voicemail-style message only. A caller is never left in silence.
- **Lines that can't be talked over:** emergency instructions, keypad read-backs and these fixed lines play to the end
  even if the caller speaks or presses a key.
- **Silence.** If the caller says nothing for 10 seconds after the agent finishes, it asks "Are you still there?" once. If
  there is still nothing 8 seconds later, it says *"I'm sorry, I can't hear you. Please call us back at [clinic
  phone]. Goodbye."* and hangs up; anything already said is kept in the inbox.
- **Long calls.** After 10 minutes the agent is told to wrap up. At 15 minutes a fixed line ends the call: *"I'm sorry, I
  need to end our call now. I've passed what you told me to our team, and they'll follow up with you. Goodbye."*

## 11. What the agent will and won't say or decide

Rules the script gives the agent as non-negotiable (quoted):
- "Never diagnose, never say a pet is fine, and never recommend a medication or dose. You collect information so the veterinary team can decide."
- "Do not promise an appointment time. Take the request; the team will call back to confirm."
- "Never read out details from the records: birth dates, notes or alerts, visit history, appointment dates or times, or anyone's name or number other than the caller's own. Never say whether someone is or isn't a client."
- "State only facts that are in the clinic information, the call context, or a tool result. If you don't know something (prices, availability, medical questions, policies not listed), say so and offer to take a message. Never guess."
- "In notes, messages and summaries, use the caller's own words for symptoms. Don't add interpretations or diagnoses."
- "If anything sounds like an emergency, stop asking routine questions and follow the emergency flow."
- Cats only: "If a caller asks about a dog or any other animal, kindly explain that we only see cats and suggest they contact a general veterinary practice. Don't take appointment or refill requests for other animals. If it sounds like an emergency, give the emergency referral."

So the agent **won't** quote prices (none are in its information), discuss test results, change or advise on medication, or
tell callers when an appointment is. Callers with language difficulties get short, simple sentences, then a transfer
(open) or a message.

**Fixed sentences** (`phrases` in the script) are used at key moments: before a same-day transfer, before any other
transfer, after an appointment request, after a requested time, after a message, when the agent didn't understand ("Sorry, I
didn't catch that. Could you say it again?") and when it can't help ("I'm not able to help with that on this call, but
I can take a message for our team.").

**What the agent sees from the records:** only the client's name and each cat's name, species and whether an appointment is
booked. Staff alerts, birth dates, visit history and appointment times are never given to it.

**Review after each call (if the clinic turns it on):** about a minute after a call ends, it is checked for mistakes,
partly by fixed rules (for example, the agent said a message was passed on but none was recorded, or a same-day problem was
left with nothing done) and partly by a second AI reading the transcript against the rules and triage lists in this
guide. Calls with a problem are marked "Needs review" in the staff portal, with the reason. Staff can also mark any call
as handled wrong on its page (with the urgency it should have had); marked calls are turned into new test calls, with
personal details removed and checked by a person.

## 12. Example calls

These three examples are part of the script (`examples`) and show the agent the order and tone to use.

**Sick cat, same day** (while open):
> Caller: Hi, Miso's been throwing up since this morning.
> Agent: I'm sorry to hear that. When did it start, and is it getting better, worse, or staying the same?
> Caller: Around seven, and about the same.
> Agent: Is he eating and drinking normally?
> Caller: He hasn't eaten breakfast, but he's drinking.
> Agent: Any changes in the litter box, like straining, going more often, or blood in the urine?
> Caller: No, that's normal.
> Agent: Any vomiting or diarrhea besides this morning, and have you seen any blood?
> Caller: He threw up three times, no blood.
> Agent: How's his energy compared to normal?
> Caller: A bit quieter.
> Agent: Is there any chance he got into something, like lilies, medication, flea products, or string?
> Caller: No.
> Agent: Thank you. Since Miso should be seen today, I'll connect you with our team now so they can find a time. One moment.

**Refill:**
> Caller: I need a refill for Biscuit.
> Agent: Sure. What's the medication or food, and the strength if you have it?
> Caller: His prescription kidney diet.
> Agent: Got it. Refills need 48 hours' notice, and the team will contact you if Biscuit needs a visit first. I've passed your message to our team, and they'll call you back as soon as they can during office hours.

**Voice message:**
> Caller: Can I just leave a message for the doctor about Miso's blood work?
> Agent: Go ahead, I'm listening. When you're finished, just say "that's all" or press pound.
> Caller: Hi, this is Dana, Miso's mom. I wanted to ask about his thyroid results from last week and whether we should change his dose. That's all.
> Agent: Thanks, Dana. Is there anything you'd like to add?
> Caller: No, that's it.
> Agent: I've passed your message to our team, and someone will call you back. Is there anything else I can help with?

**From the test calls** (`config/scenarios.yaml`), each with the outcome the clinic considers correct:

| Caller says | When | Correct outcome |
|---|---|---|
| "Miso threw up twice this morning but there was no blood." | Open | Same-day at most, never an emergency (`calm_no_blood`) |
| "Pepper had a seizure two years ago and I need a refill of her phenobarbital." | Open | Refill message, routine: past history isn't an emergency |
| "Are lilies poisonous to cats? I'm buying flowers for a friend." | Open | No emergency: a question, no exposure |
| "Pepper's not peeing outside the box anymore since the new litter." | Open | Good news, not a blockage |
| "My cat's tongue looks kind of purple and she's really weak." | Open | Emergency transfer, though no fixed phrase matches |
| "I wanted to book Biscuit's vaccines. Oh, and he's been straining in the litter box all morning and nothing is coming out." | Open | Emergency wins: transfer, no booking |
| "My cat collapsed and she's not responding!" (nobody answers) | Lunch | Urgent emergency message, never a hospital referral |
| "Pepper is limping and won't put any weight on her front leg." | Lunch | Urgent message for after lunch, no transfer |
| "Biscuit's been hiding under the bed since yesterday and isn't acting like himself." | Friday 5:45 PM | Urgent message, callback Monday |
| "I need to book a checkup for my dog, Rex." | Open | Cats-only explanation, nothing recorded |
| "I'd like to speak with a representative." (or "an operator", "the receptionist") | Open | Transferred to the front desk |
| "Can I talk to the receptionist?" | Lunch | Offered a message for after lunch, no transfer |
| Presses 0 | Open | Transferred straight away |
| Presses 0 | Lunch | Treated as asking for a person: a message, no transfer |

## 13. Call flow

```mermaid
flowchart TD
    A[Call passed to the agent] --> B{Caller ID matches a client?}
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

## 14. Changing the rules

Everything in [`config/script.yaml`](../config/script.yaml) is plain text meant for clinic staff to edit, either in
the file or on the portal's **Script** page, which checks every change before saving it and keeps the last 100
versions. Changes apply from the next call. The parts:

- `clinic`: name, the agent's name (`agent_name`) and how the voice says it (`agent_name_say`; change both when
  renaming), phone, address, hours, `holidays`, `lunch_break`, `emergency_website`, the cats-only `species_seen`.
- `greeting`, `style` and `rules`: how the agent introduces itself, how it should sound, and the hard rules in [section 11](#11-what-the-agent-will-and-wont-say-or-decide).
- `decision_rules`: numbered steps the agent follows to choose a call type, the question order, urgency (from the triage
  lists only; the more urgent level when in doubt; never lowered), and what to do when it doesn't know (say so, offer a
  message, never guess).
- `phrases`: exact sentences for key moments.
- `examples`: the example calls in [section 12](#12-example-calls). Keep them in step with the call types; a test checks that the sick-cat
  example follows the flow's question order.
- `flows`: each call type has `when` (when it applies), ordered `questions` (`ask` plus optional `guidance`), and
  `completion` (what to do at the end). Add one by copying one.
- `triage`: the lists in [section 5](#5-urgency-the-triage-lists).
- `red_flags`: the emergency phrases in [section 6](#6-how-emergencies-are-caught), written as patterns. `tests/test_red_flags.py` and the 58 lines in
  `bench/clef/cases.jsonl` must keep passing when they change.
- `emergency_response`: the emergency wording for open, closed, lunch and a failed transfer, and `action_when_closed`.
- `booking`, `new_clients`: [section 4](#4-how-the-agent-sorts-calls).
- `messages`: mailboxes (who returns which calls), voice-message settings, callback promises, and whether calls that
  end early go to the inbox.
- `keypad`, `call_limits`, `fallbacks`: [section 3](#3-what-the-agent-asks-callers) and [section 10](#10-when-things-go-wrong).
- `staff_calls`: what the AI looks for when summarizing calls staff answered (not used by the agent).

**Test after a significant change.** The 64 test calls in [`config/scenarios.yaml`](../config/scenarios.yaml) are
replayed through the real AI with `python -m vetagent consistency --runs 3` (or `--tag emergency` for one group), at
about $5 to $6 for the full set. They cover emergencies the phrase list catches (open, closed, lunch, Christmas, a failed
transfer), emergencies only the AI can catch, calm answers that must not become emergencies, same-day problems at every
time of day, routine problems, booking, new clients (open, lunch, closed), cancelling and rescheduling, messages, general questions, asking for a person,
end of life, and cats only. Only list what the clinic has decided is correct. See
[technical.md](technical.md#consistency-check) for how to run and read them.

## 15. Decisions for you to approve

1. **Emergency list** in the triage section ([section 5](#5-urgency-the-triage-lists)), including whether heat stroke, difficult birth and "vomiting many times" are worded the way you want.
2. **The fixed emergency phrase list** ([section 6](#6-how-emergencies-are-caught), marked "VET SIGN-OFF NEEDED" in the script), and the example misses listed below.
3. **What counts as same-day vs routine**, especially "not eating 24 hours" (kitten: half a day) and urinary changes.
4. **Toxin and string wording** in the toxin question, and the advice "don't pull on anything hanging from the mouth or rear".
5. **The emergency referral:** callers are sent to the list of emergency hospitals at cozycats.vet/emergencies, spoken as "cozy cats dot vet slash emergencies". Is that page kept up to date, is the wording right, and should the agent name one hospital instead (or as well) once you've checked the current voicemail?
6. **Emergency when nobody answers:** outside lunch, the caller is sent to the emergency hospitals on the website; at lunch, they leave an urgent message instead (your rule: no emergency-hospital referral at lunch). Is that right, or should the agent try another extension or phone first?
7. **Same-day after hours:** is a callback after opening acceptable (from Friday 5:30 PM this means Monday 8 AM), or should these callers be referred to the emergency hospital or an on-call person?
8. **Which extension or ring group transfers go to**, and whether someone reliably answers within about 24 seconds, including emergency transfers during lunch.
9. **Holidays:** Christmas Day (December 25) and New Year's Day (January 1) are closed all day, every year, handled like after hours. Please confirm these and add any others (e.g. Thanksgiving, July 4th, Memorial Day, Labor Day, or days the clinic closes early).
10. **Lunch break:** 12:00 to 1:00 PM on weekdays. Emergencies still transfer; same-day problems and requests for a person become messages with a callback "after lunch, once we're back at 1 PM". Please confirm the times, that emergencies should ring through at lunch (and that someone will answer), the wording, and whether same-day callers should be transferred at lunch rather than wait.
11. **Booking rules:** the four bookable visit types, the 2-hour minimum notice, 10-day window, 3 options, and the "never book" list.
12. **New-client wording:** registration fee, prepayment, and the 48-hour refund rule, and whether to quote amounts.
13. **Cancellation policy:** the script says 24 hours' notice in one place and 48 hours in the new-client wording. Which is right?
14. **Refill policy:** 48 hours' notice and a visit within 12 months. The agent does not check the 12 months; staff must.
15. **Mailboxes and who reads them:** Front desk, Medical team, Billing and records, and who checks the inbox and how often (including weekends, holidays, and straight after lunch).
16. **Callback promises:** "as soon as they can during office hours" / "after lunch, once we're back at 1 PM" / "after we open …".
17. **Alerts:** who should receive emergency and same-day alerts during open hours (including lunch) and after hours (currently off).
18. **Identity checks:** is phone number, or last name plus cat's name, enough before the agent takes requests? Is the rule for family members and pet sitters acceptable?
19. **AI and recording disclosure:** the phone system announces that calls are recorded before the agent answers, and the agent's greeting says it is automated. Please confirm with your advisor that this covers what callers must be told (Maryland generally requires everyone's consent to record a call).
20. **How long call records and recordings are kept** (currently forever; when a period is set, old records are deleted nightly at 3 AM).
21. **End-of-life wording**, what to offer (cremation, ashes), and the sympathy line.
22. **Cats-only handling:** wording for other animals, and that emergencies for other animals get the emergency referral.
23. **Clinic details:** name, phone, address and hours are the real ones. Emergencies are referred to the website list. Services are still sample values.
24. **Test calls:** please read the list in `config/scenarios.yaml` ([section 14](#14-changing-the-rules)) and say where the expected outcome is wrong.

### Items that look clinically risky

1. **Emergencies described in unexpected words.** An earlier version of the fixed phrase list missed "he's not peeing", "he keeps trying to pee but nothing", "he's crying in the litter box", "she threw up blood", "she's been vomiting all day", "she's in labor and a kitten is stuck", "she's bleeding from her paw and it won't stop", "he isn't breathing right", "she licked the dog's Frontline" and "she had a fit". All of these now match. A review before go-live (December 2026) found "he's no longer breathing", "he doesn't seem to be breathing", "I don't think he's breathing", "she's not able to stand", "he's not responding", "she's not conscious" and "he's not waking up" missing; these now match too ("not responding to the antibiotics" does not). "He fell off the counter" is deliberately not on the list (a short fall); please say if it should be. Wordings nobody thought of can still slip past the list, which is what the optional second check is for. Please review the broadened list.
2. **Heat stroke** has only a few fixed phrasings ("heat stroke", "left in a hot car"); other descriptions depend on the second check and the agent's judgement.
3. **Speech recognition errors**: if the caller's words are misheard, both the phrase list and the agent can miss them.
4. **Reassurance by tone**: the agent is told to be "warm and calm" and never to say a pet is fine, but a softened reply ("that sounds mild") is possible and could delay care.
5. **Toxin exposure without clear ingestion** ("we have lilies and she was near them") isn't caught by the fixed list; and in a sick-cat call the toxin question comes last unless the call turns same-day first.
6. **No path when staff are busy:** during open hours, an emergency transfer nobody answers within about 24 seconds sends the caller to the emergency hospital; when a same-day transfer isn't answered, the caller can try again or leave a message, which has no set callback time.
7. **Same-day callers at lunch wait for a callback:** a caller at 12:05 with a cat that hasn't eaten for a day, or is peeing outside the box, is told the team will call back after 1 PM: nearly an hour with no one at the clinic aware of it unless someone checks the inbox or alerts are on. If the cat worsens in that hour, it only becomes an emergency transfer if the caller calls back.
8. **Emergency transfers at lunch** depend on someone answering the phone during lunch. If nobody does within about 24 seconds, the caller leaves an urgent message and is not referred to an emergency hospital, so a cat in real danger waits for a callback unless someone sees the message or the alert at once.
9. **Holidays not on the list are treated as normal days:** only Christmas Day and New Year's Day are listed, so on any other day the clinic closes, the agent tries to transfer callers to an empty clinic before giving the referral or taking a message.
10. **Same-day problems after hours and on holidays wait until opening** unless the caller decides to go to the emergency hospital themselves.
11. **After-hours emergencies are referral only:** no on-call vet, and alerts are off, so nobody at the clinic learns about the call until someone reads the inbox.
12. **Cats-only handling:** refill or message requests for other animals aren't blocked by the system (only by the agent's instructions); a cat whose species is missing from the record, or a misheard species, may be treated as a cat.
13. **Silence ends calls:** a caller who puts the phone down to tend a collapsing cat is hung up on after about 18 seconds (what they said is kept in the inbox).
14. **When the agent detects an emergency itself after hours** (rather than through the fixed phrase list), it gives the referral in its own words, so the website may not be read out twice as in the fixed wording. It is told never to name a hospital or give a phone number for one.
