"""A current OpenAI model gets parameters it accepts, so it answers instead of falling back (2026-12-01).

Both model calls in `carbon/services/ai_voice_processor.py` sent `max_tokens` and a non-default
`temperature`. Models newer than the gpt-3.5/gpt-4 families refuse both with a 400, and both calls
catch every exception and fall back. MEASURED 2026-12-01 with OPENAI_MODEL=gpt-6-luna on the crew
message audit: 10 of 10 calls refused with "Unsupported parameter: 'max_tokens'", every message
answered by keyword matching, and nothing failed loudly.

The fake client below refuses the way the API did, so a regression lands on the fallback path and
`source` says so.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import SimpleTestCase, override_settings

from carbon.services.ai_voice_processor import AIVoiceProcessor, completion_limits, generate_ai_event_suggestions

ANSWER = {"event_type": "irrigation", "confidence": 90, "description": "Irrigated block 4"}


class RefusesLikeTheApi:
    """`chat.completions.create` as a model newer than gpt-4 answers it."""

    def __init__(self):
        self.kwargs = None
        self.chat = MagicMock()
        self.chat.completions.create.side_effect = self._create

    def _create(self, **kwargs):
        self.kwargs = kwargs
        if "max_tokens" in kwargs:
            raise RuntimeError("Error code: 400 - Unsupported parameter: 'max_tokens'")
        if "temperature" in kwargs and kwargs["temperature"] != 1:
            raise RuntimeError("Error code: 400 - Unsupported value: 'temperature'")
        message = MagicMock()
        message.content = json.dumps(ANSWER)
        response = MagicMock()
        response.choices = [MagicMock(message=message)]
        return response


class CompletionLimitsTests(SimpleTestCase):
    def test_the_older_families_keep_what_they_were_sent(self):
        for model in ("gpt-3.5-turbo", "gpt-4", "gpt-4o-mini", "gpt-4.1-mini"):
            self.assertEqual(completion_limits(model, 500, 0.3), {"max_tokens": 500, "temperature": 0.3}, model)

    def test_a_fine_tune_is_read_by_its_base_model(self):
        self.assertEqual(
            completion_limits("ft:gpt-4o-mini-2024-07-18:acme::abc123", 500, 0.3),
            {"max_tokens": 500, "temperature": 0.3},
        )

    @override_settings(OPENAI_MAX_COMPLETION_TOKENS=2000)
    def test_a_newer_model_gets_max_completion_tokens_and_no_temperature(self):
        for model in ("gpt-6-luna", "gpt-6.2-sol", "gpt-5.4-mini", "o4-mini"):
            self.assertEqual(completion_limits(model, 500, 0.3), {"max_completion_tokens": 2000}, model)

    @override_settings(OPENAI_MAX_COMPLETION_TOKENS=200)
    def test_the_cap_never_drops_below_the_visible_answer_cap(self):
        # The newer cap also has to hold the hidden reasoning, so a low setting cannot shrink the
        # room the caller asked for the answer itself.
        self.assertEqual(completion_limits("gpt-6-luna", 1500, 0.7), {"max_completion_tokens": 1500})


@patch("carbon.services.ai_voice_processor.OPENAI_AVAILABLE", True)
class ExtractionReachesANewerModelTests(SimpleTestCase):
    def _processor(self, model, client):
        processor = AIVoiceProcessor()
        processor.api_key = "test-key"
        processor.model = model
        processor.openai = client
        return processor

    def test_a_newer_model_answers_instead_of_falling_back(self):
        client = RefusesLikeTheApi()
        result = self._processor("gpt-6-luna", client).process_voice_input("regamos el bloque 4", "walnut", "es-419")

        self.assertEqual(result["source"], "openai_gpt", "the call was refused and fell back to keywords")
        self.assertNotIn("max_tokens", client.kwargs)
        self.assertNotIn("temperature", client.kwargs)
        self.assertIn("max_completion_tokens", client.kwargs)
        # The deadline from test_voice_extraction_cannot_hang survives the change.
        self.assertIn("timeout", client.kwargs)

    def test_an_older_model_is_sent_the_same_call_as_before(self):
        client = MagicMock()
        client.chat.completions.create.side_effect = RuntimeError("stop, only the kwargs matter")
        self._processor("gpt-4o-mini", client).process_voice_input("regamos el bloque 4", "walnut", "es-419")

        kwargs = client.chat.completions.create.call_args.kwargs
        self.assertIn("max_tokens", kwargs)
        self.assertIn("temperature", kwargs)
        self.assertNotIn("max_completion_tokens", kwargs)

    def test_the_fallback_log_names_the_model(self):
        client = MagicMock()
        client.chat.completions.create.side_effect = RuntimeError("Unsupported parameter: 'max_tokens'")
        with self.assertLogs("carbon.services.ai_voice_processor", level="ERROR") as logs:
            result = self._processor("gpt-6-luna", client).process_voice_input("regamos el bloque 4", "walnut")

        self.assertEqual(result["source"], "pattern_matching_fallback")
        self.assertTrue(any("gpt-6-luna" in line for line in logs.output), logs.output)


class SuggestionsReachANewerModelTests(SimpleTestCase):
    @override_settings(OPENAI_MODEL="gpt-6-luna")
    def test_the_suggestions_call_sends_parameters_a_newer_model_accepts(self):
        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=RuntimeError("stop, only the kwargs matter"))
        with patch("carbon.services.ai_voice_processor.async_openai_client", client):
            with self.assertLogs("carbon.services.ai_voice_processor", level="ERROR") as logs:
                asyncio.run(generate_ai_event_suggestions("walnut", season="winter"))

        kwargs = client.chat.completions.create.call_args.kwargs
        self.assertNotIn("max_tokens", kwargs)
        self.assertNotIn("temperature", kwargs)
        self.assertGreaterEqual(kwargs["max_completion_tokens"], 1500)
        # Its fallback line names the model too (review of #525).
        self.assertTrue(any("gpt-6-luna" in line for line in logs.output), logs.output)
