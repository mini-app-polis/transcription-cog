# Test fixtures

`plaud_autoflow.eml` has the structure of a real Plaud AutoFlow email: its
headers, its MIME tree (an HTML summary and an inline image in a
`multipart/related` part, then `transcript.txt` and `summary.txt` as
attachments that declare no charset), and its subject form. Every piece of
content is a stand-in written for the tests. It is not a recording.
