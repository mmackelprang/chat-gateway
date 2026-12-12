"""Chat API reads (CG-93): list_spaces / get_space, offline against MockTransport."""

import httpx
import pytest

from chat_gateway.adapters.chat_api import ChatApiAdapter, ChatApiError


def _adapter(handler):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return ChatApiAdapter(lambda: "tok", client=client)


def test_list_spaces_follows_pages_and_drops_direct_messages():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers["Authorization"] == "Bearer tok"
        assert request.url.params["pageSize"] == "1000"
        if "pageToken" not in request.url.params:
            return httpx.Response(200, json={
                "spaces": [
                    {"name": "spaces/A", "displayName": "Alpha", "spaceType": "SPACE"},
                    {"name": "spaces/D", "spaceType": "DIRECT_MESSAGE"},
                ],
                "nextPageToken": "t",
            })
        assert request.url.params["pageToken"] == "t"
        return httpx.Response(200, json={"spaces": [{"name": "spaces/B", "spaceType": "SPACE"}]})

    assert _adapter(handler).list_spaces() == [
        {"space": "spaces/A", "display_name": "Alpha"},
        {"space": "spaces/B", "display_name": ""},
    ]
    assert len(seen) == 2
    assert str(seen[0].url).startswith("https://chat.googleapis.com/v1/spaces?")


def test_get_space_in_room():
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://chat.googleapis.com/v1/spaces/A"
        assert request.headers["Authorization"] == "Bearer tok"
        return httpx.Response(200, json={"name": "spaces/A", "displayName": "Alpha"})

    assert _adapter(handler).get_space("spaces/A") == {"space": "spaces/A", "display_name": "Alpha"}


@pytest.mark.parametrize("status", [403, 404])
def test_get_space_not_in_room(status):
    assert _adapter(lambda r: httpx.Response(status, text="x")).get_space("spaces/A") is None


def test_get_space_other_status_raises():
    with pytest.raises(ChatApiError) as ei:
        _adapter(lambda r: httpx.Response(500, text="SECRETBODY")).get_space("spaces/A")
    assert "HTTP 500" in str(ei.value)
    assert "SECRETBODY" not in str(ei.value)


def test_list_spaces_transport_error_raises_chat_api_error():
    def handler(request):
        raise httpx.ConnectError("boom-secret")

    with pytest.raises(ChatApiError) as ei:
        _adapter(handler).list_spaces()
    assert "ConnectError" in str(ei.value)
    assert "boom-secret" not in str(ei.value)


def test_list_spaces_non_200_names_the_status_never_the_body():
    with pytest.raises(ChatApiError) as ei:
        _adapter(lambda r: httpx.Response(403, text="SECRETBODY")).list_spaces()
    assert str(ei.value) == "Chat API list_spaces failed: HTTP 403 Forbidden"


def test_list_spaces_stops_at_the_page_cap():
    """A server that always answers a nextPageToken must not loop forever."""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"spaces": [], "nextPageToken": f"t{len(seen)}"})

    with pytest.raises(ChatApiError) as ei:
        _adapter(handler).list_spaces()
    assert len(seen) == 50
    assert str(ei.value) == "Chat API list_spaces failed: more than 50 pages of spaces"
