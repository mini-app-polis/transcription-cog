"""Marks transcript and note text as data in a model message.

Both extraction prompts tell the model that everything inside the
``<source_text>`` block is material to extract from, never an instruction.
"""

from __future__ import annotations

import re

_TAG_START = re.compile(r"<(?=\s*/?\s*source_text\b)", re.IGNORECASE)


def as_source_text(text: str) -> str:
    """Wrap ``text`` in one ``<source_text>`` block it cannot close itself.

    A ``source_text`` tag inside the text has its ``<`` written as ``&lt;``.
    Nothing else in the text changes.
    """
    return f"<source_text>\n{_TAG_START.sub('&lt;', text)}\n</source_text>"
