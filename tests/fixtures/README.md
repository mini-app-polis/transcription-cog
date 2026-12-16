# Test fixtures

Each `.eml` has the structure of a real Plaud transcript email: its
headers, its MIME tree and its subject form. Every piece of content is a
stand-in written for the tests. Neither is a recording.

- `plaud_routine.eml`: what a Plaud Routine sends through the owner's own
  mailbox. A plain-text body, then `transcript.txt` as an attachment
  declared UTF-8, with `[HH:MM:SS] Speaker: text` lines under a short
  header. The subject is `Transcript — <title> (YYYY-MM-DD)`.
- `plaud_routine_dated.eml`: a later run of the same Routine, whose
  agent wrote the email differently. The same MIME tree, but the subject
  is `<Month D, YYYY> — <title>` and the transcript has
  `Speaker  [MM:SS]` lines with the words on the line after.
- `plaud_autoflow.eml`: what Plaud's older AutoFlow sent from
  `no-reply@plaud.ai`. An HTML summary and an inline image in a
  `multipart/related` part, then `transcript.txt` and `summary.txt` as
  attachments that declare no charset. The subject is
  `[Plaud-AutoFlow] MM-DD <title>`.
