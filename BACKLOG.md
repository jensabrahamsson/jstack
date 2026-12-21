# Backlog

Ideas, not commitments. Nothing here is scheduled or approved until the
operator moves it into a plan.

**Guiding idea (operator, 2026-12-22, translated):** "The point of my framework
is that you should be able to focus on the requirements." An idea belongs
here if it lets the operator spend more time on *what* must be true and less
on tasks, agents, branches and tools.

## 1. Requirements at the centre

| ID | Idea | Why | Done when |
|---|---|---|---|
| B1 | **Check requirement IDs.** `validate` reads REQUIREMENTS.md and reports tasks that trace to an unknown ID, and requirements that no task covers. | Today `traces_to` only has to be non-empty. A typo or a forgotten requirement passes. | An unknown ID is an error, an uncovered `must` requirement is a warning, and both have tests. |
| B2 | **Requirement status.** `makeitso requirements` lists each requirement as not started, in progress, verified or landed, with the commit and evidence. | The operator asks "is R3 true yet?", not "is T7 merged?". | Status is derived from the graph and never edited by hand. Missing evidence shows as unverified. |
| B3 | **Requirements view in Cockpit**, as the first thing you see. Tasks and agents are one click below. | Cockpit opens on tasks and agents. Requirements appear only as IDs in the task details. | Each requirement shows its criteria, status, evidence and open questions. |
| B4 | **Requirement changes show their impact.** When a requirement or criterion changes, list the affected tasks and mark their evidence as stale. | Evidence for the old wording must not count for the new one. | Changing a criterion makes its earlier verification stale in `status` and in the gate. |
| B5 | **Guided requirements interview.** From a one-line goal, ask one question at a time and draft numbered requirements with testable criteria for approval. | Writing good criteria is the hardest part to start with. | A new project gets from a goal to an approved REQUIREMENTS.md in one conversation. |
| B6 | **Delivery report per requirement.** At the end of a window: what is now true, the proof, what is not, and what needs a decision. | This is what the operator actually wants to read on Monday. | The report is generated from the graph and leads with anything unverified. |

## 2. Less to handle around the requirements

| ID | Idea | Why | Done when |
|---|---|---|---|
| B7 | **One-command install** and update, including skill links and a self-check. | Setup is a clone plus manual symlinks. | A new machine works after one command, and it can be undone. |
| B8 | **Opt-in automatic agent start** within the mandate, with limits on concurrency, attempts and cost. | The coordinator starts every agent by hand today. | Off by default, stops at stop rules, never lands or deploys on its own. Depends on B9. |
| B9 | **Live-probe the agent profiles** and label each one proven or refused. | Every profile is still labelled unproven. | Each supported pair has a recorded probe result for its CLI version. |
| B10 | **Import from GitHub Issues and Beads** into requirements and tasks. | People should keep the tracker they have. | Import is repeatable without duplicates and keeps a link to the source. |
| B15 | **Clear product description** (operator, 2026-12-22, translated: "the product description is messy"). One sentence on what Makeitso is, who it is for and what you get, starting from the requirements. Use it everywhere. | README says "Coordinate coding agents in the tools you already use", the site says "a set of agent skills and a Python CLI for delegating multi-day work", and the share image says "Let the agents work. Take the weekend off." None of them mentions requirements, and README soon turns into long lists of mechanisms. | README, site, share image and GitHub description tell the same story, and a new reader can say what it does after 30 seconds. |
| B11 | **Shorter way in.** A five-minute start that only covers goal, requirements and result; move the rest to reference pages. | README and the skills lead with coordination and mechanics. | README opens with requirements, and a newcomer can finish the example without the reference pages. |

## 3. Already known

| ID | Item |
|---|---|
| B12 | Cockpit quota meters and cost do not seem to work. |
| B13 | Retake the Cockpit screenshots and videos on the site (old name and mark), and connect makeitso.se, before the site launches. |
| B14 | Remove the `jstack` alias in 3.0, and decide then whether the machine identifiers change name too. |

## Suggested order

1. **B1, B2, B3**: make requirements visible and checked. Small, and they
   build on data the graph already has.
2. **B15, B11, B7**: say clearly what it is, then make it easy to try. B15 can
   be done right away, alongside step 1.
3. **B4, B6, B5**: keep requirements true over time.
4. **B9, then B8**: automate only once the boundaries are proven.
