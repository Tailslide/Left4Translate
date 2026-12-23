"""Unit tests for TranslationService (single-call detection, rate limiting,
slang post-pass, caching). All HTTP is mocked."""

from __future__ import annotations

import importlib
import sys
from unittest import mock

import pytest


@pytest.fixture
def svc_module():
    sys.modules.pop("translator.translation_service", None)
    sys.modules.pop("translator", None)
    return importlib.import_module("translator.translation_service")


@pytest.fixture
def service(svc_module):
    return svc_module.TranslationService(api_key="test-key", target_language="en")


def _response(translated: str, detected: str | None = None, status: int = 200):
    resp = mock.Mock()
    resp.status_code = status
    body = {"translatedText": translated}
    if detected is not None:
        body["detectedSourceLanguage"] = detected
    resp.json.return_value = {"data": {"translations": [body]}}
    return resp


def test_single_api_call_with_server_side_detection(svc_module, service):
    with mock.patch.object(svc_module.requests, "post") as post:
        post.return_value = _response("hello world", detected="fr")
        translated, source = service.translate_with_detection("bonjour le monde")

    assert translated == "hello world"
    assert source == "fr"
    assert post.call_count == 1, "translation must be a single API round-trip"
    # No 'source' param: server-side auto-detection was used.
    assert "source" not in post.call_args.kwargs["json"]


def test_already_target_language_returns_original(svc_module, service):
    with mock.patch.object(svc_module.requests, "post") as post:
        post.return_value = _response("greetings friend", detected="en")
        translated, source = service.translate_with_detection("greetings friend")

    assert translated == "greetings friend"
    assert source == "en"


def test_spanish_hint_passed_as_source(svc_module, service):
    # "hola" is a local Spanish indicator: the request should pin source=es
    # rather than paying for server-side detection ambiguity.
    with mock.patch.object(svc_module.requests, "post") as post:
        post.return_value = _response("hello friend how are you")
        translated, source = service.translate_with_detection("hola amigo como estas")

    assert translated == "hello friend how are you"
    assert source == "es"
    assert post.call_args.kwargs["json"]["source"] == "es"


def test_slang_postpass_position_independent(svc_module, service):
    # Google dropped a word (word counts differ) but left "manco" unchanged;
    # the old zip()-based pass would have compared wrong indices.
    with mock.patch.object(svc_module.requests, "post") as post:
        post.return_value = _response("the manco is here", detected="es")
        translated, _ = service.translate_with_detection("el manco esta aqui ya")

    assert translated == "the noob is here"


def test_slang_postpass_leaves_translated_words_alone(service):
    # "rico" translated to "rich" → must NOT be slang-substituted.
    out = service._apply_slang_postpass("que rico dia", "what a rich day")
    assert out == "what a rich day"


def test_rate_limit_exhaustion_returns_original(svc_module, service):
    service.rate_limit_wait_seconds = 0.2
    service.rate_limiter.rate_limit = 0
    service.rate_limiter.tokens = 0
    with mock.patch.object(svc_module.requests, "post") as post:
        translated, source = service.translate_with_detection("bonjour tout le monde")

    assert translated == "bonjour tout le monde"
    assert source is None
    post.assert_not_called()


def test_result_is_cached(svc_module, service):
    with mock.patch.object(svc_module.requests, "post") as post:
        post.return_value = _response("hello world", detected="fr")
        first = service.translate_with_detection("bonjour le monde")
        second = service.translate_with_detection("bonjour le monde")

    assert first == second == ("hello world", "fr")
    assert post.call_count == 1, "second lookup must come from the cache"


def test_translate_wrapper_returns_text_only(svc_module, service):
    with mock.patch.object(svc_module.requests, "post") as post:
        post.return_value = _response("hello", detected="fr")
        assert service.translate("bonjour le monde") == "hello"


def test_requests_carry_a_timeout(svc_module, service):
    with mock.patch.object(svc_module.requests, "post") as post:
        post.return_value = _response("hi", detected="fr")
        service.translate_with_detection("bonjour le monde")
    assert post.call_args.kwargs["timeout"] == svc_module.REQUEST_TIMEOUT_SECONDS


def test_force_ipv4_pins_urllib3_to_af_inet(svc_module):
    # An IPv4-restricted API key is rejected when the call egresses over IPv6;
    # forcing IPv4 makes urllib3's address-family selector return AF_INET.
    import socket
    import urllib3.util.connection as conn

    original = conn.allowed_gai_family
    try:
        svc_module.force_ipv4_connections()
        assert conn.allowed_gai_family() == socket.AF_INET
    finally:
        conn.allowed_gai_family = original


def test_constructor_forces_ipv4_by_default(svc_module):
    with mock.patch.object(svc_module, "force_ipv4_connections") as forced:
        svc_module.TranslationService(api_key="k")
    forced.assert_called_once()


def test_constructor_can_opt_out_of_ipv4(svc_module):
    with mock.patch.object(svc_module, "force_ipv4_connections") as forced:
        svc_module.TranslationService(api_key="k", force_ipv4=False)
    forced.assert_not_called()


def _http_error_response(svc_module, url: str, body: str):
    resp = svc_module.requests.Response()
    resp.status_code = 403
    resp.reason = "Forbidden"
    resp.url = url
    resp._content = body.encode("utf-8")
    return resp


def test_api_key_is_sent_as_header_not_in_url(svc_module, service):
    with mock.patch.object(svc_module.requests, "post") as post:
        post.return_value = _response("hi", detected="fr")
        service.translate_with_detection("bonjour le monde")

    assert post.call_args.kwargs["headers"]["X-Goog-Api-Key"] == "test-key"
    assert "params" not in post.call_args.kwargs
    assert "test-key" not in post.call_args.args[0]


@pytest.mark.parametrize("method", ["translate", "detect_language"])
def test_api_errors_omit_the_key(svc_module, service, caplog, method):
    caplog.set_level("DEBUG")
    resp = _http_error_response(
        svc_module,
        f"{service.base_url}?key=test-key",
        "Consumer 'api_key:test-key' has been suspended",
    )
    service.retry_attempts = 1
    with mock.patch.object(svc_module.requests, "post", return_value=resp):
        with pytest.raises(Exception) as excinfo:
            getattr(service, method)("bonjour le monde")

    assert "403" in caplog.text
    assert "test-key" not in caplog.text
    if method == "translate":
        assert "test-key" not in str(excinfo.value)


@pytest.mark.parametrize("method", ["translate", "detect_language"])
def test_connection_errors_omit_the_key(svc_module, service, caplog, method):
    # Real requests/urllib3 failure (nothing listens on port 1), not a mock.
    caplog.set_level("DEBUG")
    service.base_url = "http://127.0.0.1:1/v2"
    service.retry_attempts = 1
    with pytest.raises(Exception) as excinfo:
        getattr(service, method)("bonjour le monde")

    assert "test-key" not in caplog.text
    assert "test-key" not in str(excinfo.value)
