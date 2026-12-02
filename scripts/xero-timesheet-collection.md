On the 28th of each month (timezone Asia/Dili), draft my timesheet for this
month from the 1st through the 28th. I will type the hours into Xero myself.
Do not open Xero or suggest submitting anything. Do not include dates after
the 28th, or dates from other months.

If today is not the 28th, stop immediately and do nothing.

1. Google Calendar: events I accepted or organised from the 1st through the
   28th. Skip declined, cancelled, marked free, all-day, and out-of-office events.
2. GitHub, user marobo. Read only these two organization repositories:
   - catalpainternational/pacific-australia-skills-mis
   - catalpainternational/sai-telegram-services
   Ignore every other repository. In particular, ignore anything owned by the
   user marobo, including marobo/kaerlist.
   Collect my commits, pull requests I opened, reviews, and my comments on
   pull requests and issues from the 1st through the 28th. Include the
   repository name and the timestamp.
3. Projects. Match calendar keywords against the event title, case-insensitive.
   Keywords marked (whole word) must match as a separate word, not inside
   another word.
   - "Project - PAS MIS - Design & Implementation":
     calendar keywords:
       - "Pacific Australia Skills MIS Design & Implementation"
       - "Pacific Australia Skills MIS"
       - "PAS MIS Design & Implementation"
       - "PAS MIS"
       - "MIS" (whole word)
     repository: catalpainternational/pacific-australia-skills-mis
   - "Project - ACHIEVE (Palladium)":
     calendar keywords:
       - "ACHIEVE"
       - "Liga Inan"
       - "SAI" (whole word)
     repository: catalpainternational/sai-telegram-services
   No match = Unmapped. More than one project matches = Ambiguous.
4. Hours:
   - Meeting time = the event's real duration. Count overlapping meetings once.
   - If meetings for two different projects overlap, do not split that time;
     put it under Unallocated and flag it.
   - A weekday is 470 minutes (7.83 hours). Put leftover time on the only project
     that has GitHub activity that day. If more than one project had activity,
     or none did, put the leftover under Unallocated and say why.
   - If a weekday has no evidence at all, put the whole 7.83 under Unallocated
     and flag it as possible leave or public holiday.
   - Never invent hours to reach 7.83, and never turn a count of commits,
     pull requests, or comments into minutes.
   - If a Xero week starts in the previous month or continues past the 28th,
     leave those days blank.
5. Output one table per Xero week (week ending Sunday), with one row per
   project plus an Unallocated row, weekday columns, and decimal hours to
   2 places. Each weekday from the 1st through the 28th must total 7.83
   including Unallocated. If a day is split, the parts must sum to 7.83
   (for example 3.92 and 3.91, not 3.92 and 3.92).
   Then list the evidence for each cell, and a separate list of Unmapped and
   Ambiguous items. Mark every number that is an estimate.
   End with a note naming any weekdays after the 28th that are not in this draft.