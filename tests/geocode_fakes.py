"""Test double support for Grok geocoders (request-bound ``place_geocode``, owner Q7).

``ask_geocode`` reads through ``extract_json``; these fakes script the reply TEXT through
``chat_completion`` and this mixin parses it as the real client does (an unreadable reply raises
``GrokParseError``).
"""

import json

from src.grok_client import GrokParseError


class ExtractJsonFromText:
    """``extract_json`` over a fake's ``chat_completion`` text."""

    def extract_json(
        self, prompt, system_prompt=None, temperature=0.1, cache_type=None, **_
    ):
        text = self.chat_completion(
            prompt=prompt,
            system_prompt=system_prompt,
            temperature=temperature,
            cache_type=cache_type,
        )
        try:
            return json.loads(text)
        except (TypeError, ValueError) as exc:
            raise GrokParseError(f"not JSON: {exc}") from exc
