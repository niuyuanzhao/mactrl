"""Protocol extraction metadata is source evidence, never an authenticated request shape."""

from copy import deepcopy

import pytest

from mpgateway_offload import claude_code_requests as requests


def _document():
    env = "Synthetic Claude Code environment bullet"
    return {
        "client": "claude-code", "fast_path": ["recap"],
        "extracted": {
            "path": "/fixture/client", "failed": {"environment_bullets": "fixture drift"},
            "features": {"recap": {"match": "exact", "text": "Summarize this synthetic session."}},
            "protocols": {
                "environment_bullets": {"match": "prefix_list", "text": env, "texts": [env]},
                "peer_wrappers": {"match": "exact_set", "text": "Peer header", "texts": ["Peer header"],
                                  "headers": ["Peer header"], "trailers": ["Peer trailer"]},
                "runtime_listings": {"match": "exact_set", "text": "Agent header", "texts": ["Agent header"],
                                     "agent_headers": ["Agent header"], "deferred_headers": ["Deferred header"],
                                     "skill_headers": ["Skill header"],
                                     "agent_guides": [{"name": "guide", "description": "Fixture guide"}]},
            },
        },
    }


def test_recorded_preserves_detached_metadata_but_never_recognizes_a_protocol_as_a_shape():
    config = _document()
    runtime = requests.recorded(config, check_install=False)
    assert runtime["stale"] == ["environment_bullets"]
    assert not runtime["features"]["environment_bullets"]["verified"]
    assert runtime["features"]["runtime_listings"]["verified"]
    for name, protocol in config["extracted"]["protocols"].items():
        for field in protocol:
            assert runtime["features"][name][field] == protocol[field]
        observed = requests.recognize({"messages": [{"role": "user", "content": protocol["text"]}]},
                                      features=runtime, headers={"x-claude-code-agent-type": "synthetic"})
        assert observed["shape"] is None
        assert not requests.fast_path_allowed(observed, accept_verified=True)[0]
    runtime["features"]["runtime_listings"]["agent_guides"][0]["description"] = "Mutated"
    assert config["extracted"]["protocols"]["runtime_listings"]["agent_guides"][0]["description"] == "Fixture guide"


@pytest.mark.parametrize("protocol, field, value", [
    ("peer_wrappers", "trailers", []),
    ("peer_wrappers", "headers", [" "]),
    ("environment_bullets", "texts", None),
    ("runtime_listings", "skill_headers", None),
    ("runtime_listings", "agent_guides", [{"name": "guide"}]),
])
def test_malformed_protocol_metadata_cannot_be_loaded(protocol, field, value):
    config = _document()
    altered = deepcopy(config)
    altered["extracted"]["protocols"][protocol][field] = value
    with pytest.raises(requests.Invalid):
        requests.recorded(altered, check_install=False)
    config["fast_path"].append(protocol)
    with pytest.raises(requests.Invalid, match="fast_path"):
        requests.validate_signatures(config)
